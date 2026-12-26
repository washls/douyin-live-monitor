"""Tkinter desktop interface for the Douyin live monitor."""

from __future__ import annotations

import ctypes
import json
import logging
import queue
import sys
import threading
import tkinter as tk
import webbrowser
from copy import deepcopy
from ctypes import wintypes
from pathlib import Path
from tkinter import font as tkfont, messagebox, ttk
from tkinter.scrolledtext import ScrolledText
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Union

from . import gui_session, runtime
from .config_loader import load_config
from .app_icon import load_app_icon, window_icon_png
from .gui_overview import METHOD_LABELS, Overview
from .gui_render import paint_widgets, present_page
from .gui_theme import AutoScrollbar, COLORS, configure_theme, status_lights
from .application import (
    create_monitor_service,
    create_notifier,
    load_streamer_entries,
)
from .monitor_service import MonitorService
from .gui_settings import settings_snapshot, validate_gui_settings as validate_gui_settings
from .platform_clients import infer_platform, platform_name, validate_platform_url
from .project_info import PROJECT_REPOSITORY_URL, PROJECT_SOURCE_NOTICE
from .channel_editor import configure_channel_editor
from .push_config import (
    CHANNEL_TYPES,
    channel_issues,
    has_push_targets,
    normalize_channel,
    normalize_push_config,
    selected_channels,
)
from .streamer_config import (
    add_streamer,
    enabled_streamers,
    remove_streamer,
    save_config_atomic,
    update_streamer,
)
from .streamer_logging import StreamerLogHandler, StreamerLogStore
from .tray_controller import TrayController
from .windows_frame import window_frame_size
from .windows_integration import (
    IS_WINDOWS,
    WindowsInstanceGuard,
    get_autostart_snapshot,
    autostart_owner,
    build_autostart_command,
    restore_autostart_value,
    set_autostart_enabled,
)


MAX_STREAMER_LOG_LINES = 500
MAX_PENDING_LOG_EVENTS = 2000
MAX_LOG_EVENTS_PER_TICK = 200

STATUS_TEXT = {
    "pending": "待启动",
    "monitoring": "监控中",
    "stopping": "停止中",
    "retrying": "等待重试",
    "unknown": "待检测",
    "starting": "启动中",
    "live": "直播中",
    "offline": "未开播",
    "confirming": "下播待确认",
    "error": "异常",
    "restricted": "访问受限",
    "suspended": "已暂停",
    "stopped": "已停止",
}

CLOSE_ACTION_LABELS = {
    "exit": "退出主程序",
    "hide_to_tray": "隐藏到任务栏托盘",
}
CLOSE_ACTION_VALUES = {label: value for value, label in CLOSE_ACTION_LABELS.items()}
SHARE_MODE_LABELS = {"off": "关闭", "observe": "仅对照", "recover": "补查地址"}
SHARE_MODE_VALUES = {label: value for value, label in SHARE_MODE_LABELS.items()}

BASE_DPI = 96
BASE_WINDOW_SIZE = (1080, 700)
BASE_MIN_WINDOW_SIZE = (900, 600)
TRAY_READY_TIMEOUT_MS = 5000

PLATFORM_LINK_EXAMPLES = (
    "抖音：www.douyin.com/user/主播ID 或 v.douyin.com/分享码\n"
    "抖音分类链接（选填）：https://live.douyin.com/category/1_2\n"
    "B站：live.bilibili.com/房间号\n"
    "虎牙：www.huya.com/房间号或别名\n"
    "斗鱼：www.douyu.com/房间号或别名\n"
    "快手：live.kuaishou.com/u/主播ID（实验支持）\n"
    "视频号：当前不支持免登录监控"
)


class _MonitorInfo(ctypes.Structure):
    _fields_ = (
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    )


def calculate_window_metrics(
    work_width: int,
    work_height: int,
    scale: float,
    requested_width: int = 0,
    requested_height: int = 0,
) -> Dict[str, int | bool]:
    """Return bounded DPI-scaled dimensions for the current monitor."""
    safe_scale = min(max(float(scale), 0.75), 4.0)
    work_width = max(1, int(work_width))
    work_height = max(1, int(work_height))
    desired_width = max(round(BASE_WINDOW_SIZE[0] * safe_scale), requested_width)
    desired_height = max(round(BASE_WINDOW_SIZE[1] * safe_scale), requested_height)
    width = min(desired_width, work_width)
    height = min(desired_height, work_height)
    min_width = min(round(BASE_MIN_WINDOW_SIZE[0] * safe_scale), width)
    min_height = min(round(BASE_MIN_WINDOW_SIZE[1] * safe_scale), height)
    effective_width = work_width / safe_scale
    effective_height = work_height / safe_scale
    return {
        "width": width,
        "height": height,
        "min_width": min_width,
        "min_height": min_height,
        "compact": effective_width < 1000 or effective_height < 650,
    }


def select_ui_font_family(families: Iterable[str], fallback: str) -> str:
    """Prefer installed Chinese UI fonts, then retain the system default."""
    available = set(families)
    return next((family for family in ("Microsoft YaHei UI", "Microsoft YaHei") if family in available), fallback)


def enable_windows_high_dpi() -> bool:
    """Enable sharp per-monitor rendering before the first Tk window exists."""
    if sys.platform != "win32":
        return False

    try:
        user32 = ctypes.windll.user32
        get_context = user32.GetThreadDpiAwarenessContext
        get_context.restype = ctypes.c_void_p
        get_awareness = user32.GetAwarenessFromDpiAwarenessContext
        get_awareness.argtypes = [ctypes.c_void_p]
        get_awareness.restype = ctypes.c_int
        current_context = get_context()
        if get_awareness(current_context) == 2:
            return True
    except (AttributeError, OSError, TypeError, ValueError):
        pass

    try:
        set_context = ctypes.windll.user32.SetProcessDpiAwarenessContext
        set_context.argtypes = [ctypes.c_void_p]
        set_context.restype = ctypes.c_bool
        if set_context(ctypes.c_void_p(-4)):
            return True
    except (AttributeError, OSError, TypeError, ValueError):
        pass

    try:
        if ctypes.windll.shcore.SetProcessDpiAwareness(2) == 0:
            return True
    except (AttributeError, OSError, TypeError, ValueError):
        pass

    try:
        return bool(ctypes.windll.user32.SetProcessDPIAware())
    except (AttributeError, OSError, TypeError, ValueError):
        return False


def get_display_scale(root: tk.Misc) -> float:
    """Read the DPI scale for the monitor that currently owns the root window."""
    if sys.platform == "win32":
        try:
            get_dpi_for_window = ctypes.windll.user32.GetDpiForWindow
            get_dpi_for_window.argtypes = [wintypes.HWND]
            get_dpi_for_window.restype = wintypes.UINT
            dpi = get_dpi_for_window(root.winfo_id())
            if dpi:
                return min(max(dpi / BASE_DPI, 0.75), 4.0)
        except (AttributeError, OSError, TypeError, ValueError):
            pass
    try:
        return min(max(float(root.winfo_fpixels("1i")) / BASE_DPI, 0.75), 4.0)
    except (tk.TclError, TypeError, ValueError):
        return 1.0


def get_work_area(root: tk.Misc) -> tuple[int, int, int, int]:
    """Return the current monitor's usable work area in physical pixels."""
    if sys.platform == "win32":
        try:
            user32 = ctypes.windll.user32
            monitor_from_window = user32.MonitorFromWindow
            monitor_from_window.argtypes = [wintypes.HWND, wintypes.DWORD]
            monitor_from_window.restype = wintypes.HANDLE
            get_monitor_info = user32.GetMonitorInfoW
            get_monitor_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MonitorInfo)]
            get_monitor_info.restype = wintypes.BOOL
            monitor = monitor_from_window(root.winfo_id(), 2)
            info = _MonitorInfo(cbSize=ctypes.sizeof(_MonitorInfo))
            if monitor and get_monitor_info(monitor, ctypes.byref(info)):
                work = info.rcWork
                return (
                    work.left,
                    work.top,
                    work.right - work.left,
                    work.bottom - work.top,
                )
        except (AttributeError, OSError, TypeError, ValueError):
            pass
    return 0, 0, root.winfo_screenwidth(), root.winfo_screenheight()


def status_text(status: str) -> str:
    """Return concise Chinese status copy for the UI."""
    return STATUS_TEXT.get(str(status or "unknown"), "未知")


def gui_platform_name(platform: str) -> str:
    """Include the experimental support level wherever a platform is shown."""
    name = platform_name(platform)
    return f"{name}（实验）" if platform == "kuaishou" else name


def compact_ui_text(value: Any, limit: int) -> str:
    """Collapse untrusted remote text into one bounded table-cell value."""
    return " ".join(str(value or "").split())[:limit].rstrip()


def open_project_repository() -> bool:
    """Open the fixed public project address in the user's browser."""
    try:
        return bool(webbrowser.open_new_tab(PROJECT_REPOSITORY_URL))
    except (OSError, webbrowser.Error):
        return False


class MonitorGui:
    """Windows-oriented light desktop interface."""

    def __init__(
        self,
        root: tk.Tk,
        config_path: Path,
        debug: bool = False,
        autostart: bool = False,
        instance_guard: Optional[WindowsInstanceGuard] = None,
        tray_factory: Any = TrayController,
    ):
        self.root = root
        self.config_path = Path(config_path)
        self.debug = debug
        self.autostart_requested = bool(autostart)
        self.instance_guard = instance_guard
        self.tray_factory = tray_factory
        self.config = load_config(self.config_path)
        self.entries = load_streamer_entries(
            self.config_path, self.config, {}
        )
        self.service: Optional[MonitorService] = None
        self._session_token = object()
        self._last_report_sequence = 0
        self.service_thread: Optional[threading.Thread] = None
        self.event_queue: queue.Queue[Dict[str, Any]] = queue.Queue()
        self.pending_close = False
        self.exiting = False
        self.runtime_closed = False
        self.testing_push = False
        self.push_test_thread: Optional[threading.Thread] = None
        self.push_test_notifier: Any = None
        self.push_test_cancel = threading.Event()
        self.channel_editor: Optional[tk.Toplevel] = None
        self.push_channels = deepcopy(self.config.get("channels", []))
        self.push_selected_ids = list(self.config.get("selected_channel_ids", []))
        self.push_results: Dict[str, str] = {}
        self.monitoring_ui_active = False
        self.stopping = False
        self.selected_streamer_id = ""
        self.runtime_by_id: Dict[str, Dict[str, Any]] = {}
        self._retired_log_ids: set[str] = set()
        self.streamer_logs = StreamerLogStore(max_lines=MAX_STREAMER_LOG_LINES)
        self.streamer_log_queue: queue.Queue[Dict[str, Any]] = queue.Queue(
            maxsize=MAX_PENDING_LOG_EVENTS
        )
        self.streamer_log_handler: Optional[StreamerLogHandler] = None
        self._activity_job = None
        self.streamer_log_windows: Dict[str, Dict[str, Any]] = {}
        self.tray_controller: Optional[TrayController] = None
        self.tray_available = False
        self.tray_error = ""
        self.tray_failure_reported = False
        self.tray_disabled_for_session = False
        self._window_paint_job: Optional[str] = None
        self._window_paint_alpha: Optional[float] = None

        self._configure_window()
        self._configure_styles()
        self._create_variables()
        self._build_layout()
        self._refresh_streamer_views()
        self._load_settings_into_form()
        self._set_global_status("stopped", "监控未启动")
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._start_tray()
        self.root.after(200, self._drain_events)

    def _configure_window(self) -> None:
        self.root.title(f"直播监听器  v{runtime.APP_VERSION}")
        self.display_scale = get_display_scale(self.root)
        self.work_area = get_work_area(self.root)
        initial = calculate_window_metrics(
            self.work_area[2], self.work_area[3], self.display_scale
        )
        self.compact_layout = bool(initial["compact"])
        self.layout_density = 0.82 if self.compact_layout else 1.0
        self.root.geometry(f"{initial['width']}x{initial['height']}")
        self.root.minsize(initial["min_width"], initial["min_height"])
        self.root.configure(background=COLORS["canvas"])
        try:
            self._app_icon = self._create_app_icon()
            self.root.iconphoto(True, self._app_icon)
        except (OSError, tk.TclError):
            self._app_icon = None
            logging.getLogger(__name__).warning("窗口图标加载失败，使用系统默认图标")
        if IS_WINDOWS:
            if not self.root.winfo_viewable():
                self._window_paint_alpha = self.root.attributes("-alpha")
                self.root.attributes("-alpha", 0.0)
            self.root.bind("<Unmap>", self._on_window_unmap, add="+")
            self.root.bind("<Map>", self._on_window_map, add="+")

    def _on_window_unmap(self, event: Any) -> None:
        """Prepare the next frame while the main window is already hidden."""
        if event.widget is not self.root or self.exiting or self._window_paint_alpha is not None:
            return
        try:
            if self.root.state() in {"iconic", "withdrawn"}:
                self._window_paint_alpha = self.root.attributes("-alpha")
                self.root.attributes("-alpha", 0.0)
        except tk.TclError:
            pass

    def _on_window_map(self, event: Any) -> None:
        """Present a complete frame when Windows maps the main window."""
        if event.widget is not self.root or self.exiting or self._window_paint_job is not None:
            return
        self._window_paint_job = self.root.after_idle(self._paint_window)

    def _paint_window(self) -> None:
        try:
            if self.exiting or self.root.state() not in {"normal", "zoomed"}:
                return
            paint_widgets(self.root)
        except tk.TclError:
            logging.debug("Window closed during frame preparation", exc_info=True)
        finally:
            try:
                if (
                    self._window_paint_alpha is not None
                    and self.root.winfo_exists()
                    and self.root.state() in {"normal", "zoomed"}
                ):
                    self.root.attributes("-alpha", self._window_paint_alpha)
                    self._window_paint_alpha = None
            except tk.TclError:
                pass
            self._window_paint_job = None

    def _px(self, value: Union[int, float]) -> int:
        """Scale fixed visual dimensions while preserving compact density."""
        return max(1, round(float(value) * self.display_scale * self.layout_density))

    def show_window(self) -> None:
        """Fit the completed layout inside the current monitor's work area."""
        self.root.update_idletasks()
        work_x, work_y, work_width, work_height = self.work_area
        frame_width, frame_height = window_frame_size(self.root)
        work_width = max(1, work_width - frame_width)
        work_height = max(1, work_height - frame_height)
        metrics = calculate_window_metrics(
            work_width,
            work_height,
            self.display_scale,
            self.root.winfo_reqwidth(),
            self.root.winfo_reqheight(),
        )
        width = int(metrics["width"])
        height = int(metrics["height"])
        x = work_x + max(0, (work_width - width) // 2)
        y = work_y + max(0, (work_height - height) // 2)
        self.root.minsize(metrics["min_width"], metrics["min_height"])
        self.root.geometry(f"{width}x{height}+{x}+{y}")

    def _restore_window(self) -> None:
        """Restore and focus the existing Tk window from the tray or mutex event."""
        self.show_window()
        self.root.deiconify()
        self.root.state("normal")
        self.root.lift()
        self.root.focus_force()

    def _start_tray(self) -> None:
        if not IS_WINDOWS:
            self.tray_error = "任务栏托盘仅支持 Windows"
            return
        try:
            self.tray_controller = self.tray_factory(self.event_queue.put)
            if not self.tray_controller.start():
                self.tray_error = "无法启动任务栏托盘"
                self.event_queue.put(
                    {"type": "tray_failed", "error": self.tray_error}
                )
            else:
                self.root.after(
                    TRAY_READY_TIMEOUT_MS, self._check_tray_ready
                )
        except Exception as exc:
            self.tray_error = str(exc)
            self.event_queue.put({"type": "tray_failed", "error": str(exc)})

    def _sync_tray_state(self) -> None:
        if self.tray_controller is None or self.tray_disabled_for_session:
            return
        live_count = 0
        if self.monitoring_ui_active:
            live_count = sum(
                item.get("status") == "live" for item in self.runtime_by_id.values()
            )
        self.tray_controller.update_state(self.monitoring_ui_active, live_count)

    def _check_tray_ready(self) -> None:
        if (
            self.tray_available
            or self.tray_disabled_for_session
            or self.exiting
            or self.runtime_closed
        ):
            return
        self.tray_disabled_for_session = True
        if self.tray_controller is not None:
            self.tray_controller.stop(wait=False)
        self.event_queue.put(
            {
                "type": "tray_failed",
                "error": "任务栏托盘初始化超时",
            }
        )

    def _create_app_icon(self) -> tk.PhotoImage:
        """Load the shared application artwork for Tk windows and taskbar."""
        return tk.PhotoImage(master=self.root, data=window_icon_png(), format="png")

    def _configure_fonts(self) -> None:
        default_font = tkfont.Font(root=self.root, name="TkDefaultFont", exists=True)
        self.font_family = select_ui_font_family(tkfont.families(self.root), default_font.actual("family"))
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont"):
            tkfont.Font(root=self.root, name=name, exists=True).configure(family=self.font_family, size=10)
        self.fonts = {
            "body": tkfont.Font(root=self.root, family=self.font_family, size=10),
            "heading": tkfont.Font(root=self.root, family=self.font_family, size=11, weight="bold"),
            "title": tkfont.Font(root=self.root, family=self.font_family, size=16 if self.compact_layout else 18, weight="bold"),
            "link": tkfont.Font(root=self.root, family=self.font_family, size=10, underline=True),
            "symbol": tkfont.Font(root=self.root, family=self.font_family, size=12),
        }

    def _configure_styles(self) -> None:
        self._configure_fonts()
        self._theme_images = configure_theme(self.root, self._px, self.fonts, self.compact_layout)
        self.status_lights = status_lights(self.root, self._px)

    def _create_variables(self) -> None:
        self.global_status_var = tk.StringVar(master=self.root)
        self.global_detail_var = tk.StringVar(master=self.root)
        self.streamer_id_var = tk.StringVar(master=self.root)
        self.streamer_label_var = tk.StringVar(master=self.root)
        self.streamer_url_var = tk.StringVar(master=self.root)
        self.streamer_share_mode_var = tk.StringVar(master=self.root, value=SHARE_MODE_LABELS["off"])
        self.streamer_category_var = tk.StringVar(master=self.root)
        self.streamer_platform_var = tk.StringVar(master=self.root, value="输入链接后自动识别")
        self.streamer_enabled_var = tk.BooleanVar(master=self.root, value=True)
        self.push_mode_var = tk.StringVar(master=self.root, value=self.config.get("push_mode", "all"))
        self.push_count_var = tk.StringVar(master=self.root)
        self.push_test_result_var = tk.StringVar(master=self.root)
        self.check_interval_var = tk.StringVar(master=self.root)
        self.repeat_interval_var = tk.StringVar(master=self.root)
        self.max_repeat_var = tk.StringVar(master=self.root)
        self.max_concurrent_var = tk.StringVar(master=self.root)
        self.notify_end_var = tk.BooleanVar(master=self.root)
        self.startup_notify_var = tk.BooleanVar(master=self.root)
        self.daily_reminder_var = tk.BooleanVar(master=self.root)
        self.close_action_var = tk.StringVar(master=self.root)
        self.autostart_var = tk.BooleanVar(master=self.root, value=False)

    def _build_layout(self) -> None:
        self.root.grid_rowconfigure(1, weight=1)
        self.root.grid_columnconfigure(0, weight=1)

        px = self._px
        gap = px(12 if self.compact_layout else 24)
        header = ttk.Frame(self.root, padding=(gap, px(9 if self.compact_layout else 16), gap, px(5)))
        header.grid(row=0, column=0, sticky="ew")
        header.grid_columnconfigure(3, weight=1)
        if self._app_icon is not None:
            from PIL import ImageTk

            self._brand = ImageTk.PhotoImage(load_app_icon(size=px(44)), master=self.root)
            ttk.Label(header, image=self._brand).grid(row=0, column=0, padx=(0, px(9)))
        ttk.Label(header, text="直播监听器", style="Title.TLabel").grid(row=0, column=1)
        ttk.Label(header, text=f"v{runtime.APP_VERSION}", style="Muted.TLabel").grid(
            row=0, column=2, padx=px(10), pady=(px(5), 0)
        )
        status_box = ttk.Frame(header)
        status_box.grid(row=0, column=3, sticky="e", padx=px(18))
        self.status_dot = tk.Label(
            status_box, text="●", fg=COLORS["muted"], bg=COLORS["surface"],
            borderwidth=0, font=self.fonts["body"],
        )
        self.status_dot.grid(row=0, column=0, padx=(0, px(5)))
        ttk.Label(status_box, textvariable=self.global_status_var).grid(row=0, column=1)
        self.status_detail = ttk.Label(
            status_box, textvariable=self.global_detail_var, style="Muted.TLabel",
            wraplength=px(204 if self.compact_layout else 300),
        )
        if self.work_area[2] < self.display_scale * 760:
            self.status_detail.grid(row=1, column=0, columnspan=2, sticky="e")
        else:
            self.status_detail.grid(row=0, column=2, padx=(px(12), 0))
        self.start_button = ttk.Button(
            header, text="开始监控", style="Primary.TButton",
            command=self._start_monitoring, width=9,
        )
        self.start_button.grid(row=0, column=4)
        self._build_content(self.root)

        footer = ttk.Frame(
            self.root,
            style="App.TFrame",
            padding=(0, px(6 if self.compact_layout else 10)),
        )
        footer.grid(row=2, column=0, sticky="ew")
        footer.grid_columnconfigure(0, weight=1)
        source_notice = ttk.Frame(footer, style="App.TFrame")
        source_notice.grid(
            row=0,
            column=0,
        )
        ttk.Label(
            source_notice,
            text=f"{PROJECT_SOURCE_NOTICE}    ",
            style="Subtitle.TLabel",
        ).grid(row=0, column=0, sticky="e")
        self.project_link = tk.Label(
            source_notice,
            text=PROJECT_REPOSITORY_URL,
            fg=COLORS["accent"],
            bg=COLORS["canvas"],
            activeforeground=COLORS["accent"],
            activebackground=COLORS["canvas"],
            cursor="hand2",
            font=self.fonts["link"],
            borderwidth=0,
            highlightthickness=0,
            takefocus=True,
        )
        if self.work_area[2] < self.display_scale * 610:
            self.project_link.grid(row=1, column=0)
        else:
            self.project_link.grid(row=0, column=1, sticky="w")
        self.project_link.bind("<Button-1>", self._open_project_repository)
        self.project_link.bind("<Return>", self._open_project_repository)
        self.project_link.bind("<space>", self._open_project_repository)

    def _open_project_repository(self, _event: Any = None) -> None:
        if not open_project_repository():
            messagebox.showerror(
                "无法打开项目地址",
                f"请在浏览器中访问：\n{PROJECT_REPOSITORY_URL}",
                parent=self.root,
            )

    def _build_sidebar(self, parent: ttk.Frame) -> None:
        parent.grid_rowconfigure(1, weight=1)
        parent.grid_columnconfigure(0, weight=1)
        title_row = ttk.Frame(parent, style="Surface.TFrame")
        title_row.grid(row=0, column=0, sticky="ew", pady=(0, self._px(10)))
        title_row.grid_columnconfigure(0, weight=1)
        ttk.Label(
            title_row,
            text="主播列表",
            background=COLORS["surface"],
            font=self.fonts["heading"],
        ).grid(row=0, column=0, sticky="w")
        self.streamer_count_label = ttk.Label(
            title_row, text="0 个", style="Muted.TLabel"
        )
        self.streamer_count_label.grid(row=0, column=1, sticky="e")

        self.streamer_tree = ttk.Treeview(
            parent,
            columns=("status", "platform", "name"),
            show="headings",
            selectmode="browse",
            height=6,
        )
        self.streamer_tree.heading("status", text="状态", anchor=tk.CENTER)
        self.streamer_tree.heading("platform", text="平台", anchor=tk.CENTER)
        self.streamer_tree.heading("name", text="主播", anchor=tk.CENTER)
        self.streamer_tree.column(
            "status",
            width=self._px(76),
            minwidth=self._px(70),
            stretch=False,
            anchor=tk.CENTER,
        )
        self.streamer_tree.column(
            "platform",
            width=self._px(94),
            minwidth=self._px(80),
            stretch=False,
            anchor=tk.CENTER,
        )
        self.streamer_tree.column(
            "name",
            width=self._px(160),
            minwidth=self._px(86),
            stretch=True,
            anchor=tk.CENTER,
        )
        self.streamer_tree.grid(row=1, column=0, sticky="nsew")
        self.streamer_tree.bind("<<TreeviewSelect>>", self._on_streamer_selected)
        self.streamer_tree.bind("<Configure>", self._fit_streamer_columns)
        sidebar_scroll = AutoScrollbar(
            parent, orient=tk.VERTICAL, command=self.streamer_tree.yview
        )
        sidebar_scroll.mount(row=1, column=1)
        sidebar_horizontal_scroll = AutoScrollbar(
            parent, orient=tk.HORIZONTAL, command=self.streamer_tree.xview
        )
        sidebar_horizontal_scroll.mount(row=2, column=0)
        self.streamer_tree.configure(
            yscrollcommand=sidebar_scroll.set,
            xscrollcommand=sidebar_horizontal_scroll.set,
        )

        actions = ttk.Frame(parent, style="Surface.TFrame")
        actions.grid(
            row=3,
            column=0,
            columnspan=2,
            sticky="ew",
            pady=(self._px(12), 0),
        )
        actions.grid_columnconfigure((0, 1), weight=1)
        self.new_button = ttk.Button(
            actions, text="新增主播", style="Action.TButton", command=self._new_streamer
        )
        self.new_button.grid(
            row=0, column=0, sticky="ew", padx=(0, self._px(5))
        )
        self.remove_button = ttk.Button(
            actions,
            text="删除",
            style="Action.TButton",
            command=self._remove_selected_streamer,
        )
        self.remove_button.grid(
            row=0, column=1, sticky="ew", padx=(self._px(5), 0)
        )

    def _fit_streamer_columns(self, event: Any) -> None:
        """Keep all three identities visible as the sidebar narrows."""
        available = max(3, int(event.width) - 4)
        preferred = tuple(self._px(width) for width in (76, 94, 160))
        body = self.fonts["body"]
        heading = self.fonts["heading"]
        padding = self._px(12)
        status_width = max(preferred[0], max(body.measure(value) for value in STATUS_TEXT.values()) + padding, heading.measure("状态") + padding)
        platforms = (gui_platform_name(value) for value in ("douyin", "bilibili", "huya", "douyu", "kuaishou"))
        platform_width = max(preferred[1], max(body.measure(value) for value in platforms) + padding, heading.measure("平台") + padding)
        name_width = max(heading.measure("主播") + padding, available - status_width - platform_width)
        for column, width in zip(
            ("status", "platform", "name"),
            (status_width, platform_width, name_width),
        ):
            self.streamer_tree.column(column, width=width, minwidth=1)

    def _build_content(self, parent: tk.Misc) -> None:
        px = self._px
        gap = px(12 if self.compact_layout else 24)
        self.notebook = ttk.Notebook(parent)
        self.notebook.grid(row=1, column=0, sticky="nsew", padx=0)
        self.notebook.enable_traversal()
        self.notebook.bind("<ButtonPress-1>", self._focus_clicked_tab, add="+")
        pages = []
        for label in ("运行状态", "主播详情", "监控设置", "推送设置"):
            page = ttk.Frame(self.notebook)
            if IS_WINDOWS:
                page.bind("<Map>", self._on_page_map, add="+")
            self.notebook.add(page, text=label)
            ttk.Separator(page).pack(fill=tk.X)
            body = ttk.Frame(page)
            body.pack(fill=tk.BOTH, expand=True)
            pages.append(body)
        status, detail, settings, push = pages
        status.configure(padding=(gap, px(8 if self.compact_layout else 16)))
        self._build_status_tab(status)
        detail.configure(padding=(gap, px(10 if self.compact_layout else 16)))
        detail.grid_rowconfigure(0, weight=1)
        detail.grid_columnconfigure(2, weight=1)
        sidebar = ttk.Frame(detail)
        sidebar.grid(row=0, column=0, sticky="ns")
        self._build_sidebar(sidebar)
        ttk.Separator(detail, orient=tk.VERTICAL).grid(row=0, column=1, sticky="ns", padx=gap)
        form = ttk.Frame(detail)
        form.grid(row=0, column=2, sticky="nsew")
        self.detail_canvas = self._build_scrollable_form(form, self._build_detail_tab, padding=0)
        self.settings_canvas = self._build_scrollable_form(settings, self._build_settings_tab, padding=gap)
        self.push_canvas = self._build_scrollable_form(push, self._build_push_tab, padding=gap)
        self._refresh_push_channels()

    def _on_page_map(self, event: tk.Event) -> None:
        # The main window paints the selected page itself on startup and restore.
        if self._window_paint_alpha is None and not self.exiting and event.widget.winfo_viewable():
            present_page(self.notebook)

    def _focus_clicked_tab(self, event: tk.Event) -> None:
        # Before Tk's class binding selects the page, keep focus in the tab
        # strip so it won't traverse into the page and scroll its first field.
        if self.notebook.identify(event.x, event.y):
            self.notebook.focus_set()

    def _build_status_tab(self, parent: ttk.Frame) -> None:
        px = self._px
        body = self.fonts["body"]
        self.overview = Overview(
            parent, px=px, compact=self.compact_layout, lights=self.status_lights,
            status_width=max(px(104), body.measure("下播待确认") + px(16)),
            scroll_form=self._build_scrollable_form,
            on_new=self._new_streamer, on_log=self._show_streamer_log, on_stop=self._stop_selected_streamer,
        )
        self.status_tree = self.overview.tree
        self.stop_selected_button = self.overview.stop
        self.status_tree.bind("<Double-1>", self._on_status_tree_double_click)
        self.status_tree.bind("<<TreeviewSelect>>", self._on_status_selection_changed)
        self.root.bind("<Control-f>", self._focus_search, add="+")

    def _focus_search(self, _event=None) -> str:
        self.notebook.select(0)
        if not self.entries:
            self.overview.empty_action.focus_set()
            return "break"
        self.overview.search.focus_set()
        self.overview.search.selection_range(0, tk.END)
        return "break"

    def _build_detail_tab(self, parent: ttk.Frame) -> None:
        parent.grid_columnconfigure(0, weight=1)
        px = self._px
        row_gap = px(3 if self.compact_layout else 5)
        self.editor_title = ttk.Label(parent, text="新增主播", style="Section.TLabel")
        self.editor_title.grid(row=0, column=0, sticky="w", pady=(0, 2 * row_gap))
        self.editor_hint = ttk.Label(parent, text="停止监控后可编辑", style="Muted.TLabel")
        self.editor_hint.grid(row=0, column=0, sticky="e", padx=px(6), pady=(0, 2 * row_gap))
        self.editor_hint.grid_remove()

        form = ttk.Frame(parent, padding=(0, 0, px(8), 0))
        form.grid(row=1, column=0, sticky="ew")
        form.grid_columnconfigure(1, weight=1)
        for row, label in ((0, "主播链接"), (1, "平台"), (2, "显示名称"), (7, "本地 ID")):
            ttk.Label(form, text=label).grid(
                row=row, column=0, sticky="w", padx=(0, px(16)), pady=row_gap
            )
        self.url_entry = ttk.Entry(form, textvariable=self.streamer_url_var)
        self.url_entry.grid(row=0, column=1, sticky="ew", pady=row_gap)
        self.streamer_platform_label = ttk.Label(
            form, textvariable=self.streamer_platform_var, style="Muted.TLabel",
        )
        self.streamer_platform_label.grid(row=1, column=1, sticky="ew")
        self.label_entry = ttk.Entry(form, textvariable=self.streamer_label_var)
        self.label_entry.grid(row=2, column=1, sticky="ew", pady=row_gap)
        self.share_mode_label = ttk.Label(form, text="第三路")
        self.share_mode_label.grid(row=3, column=0, sticky="w", padx=(0, px(16)), pady=row_gap)
        self.share_mode_combo = ttk.Combobox(
            form, textvariable=self.streamer_share_mode_var, values=tuple(SHARE_MODE_LABELS.values()),
            state="readonly", width=14,
        )
        self.share_mode_combo.grid(row=3, column=1, sticky="w", pady=row_gap)
        # Scrolling through a compact form must not enable a source by accident.
        self.share_mode_combo.bind("<MouseWheel>", lambda event: self._scroll_form(event, self.detail_canvas) or "break")
        self.share_mode_hint = ttk.Label(
            form, text="仅对照不改变监控结果。补查地址会尝试找回直播间。",
            style="Muted.TLabel", wraplength=px(280),
        )
        self.share_mode_hint.grid(row=4, column=1, sticky="ew", pady=(0, row_gap))
        self.category_label = ttk.Label(form, text="分类链接")
        self.category_label.grid(row=5, column=0, sticky="w", padx=(0, px(16)), pady=row_gap)
        self.category_entry = ttk.Entry(form, textvariable=self.streamer_category_var)
        self.category_entry.grid(row=5, column=1, sticky="ew", pady=row_gap)
        self.category_hint = ttk.Label(
            form, text="选填抖音直播分类页链接，仅开启第三路时使用。",
            style="Muted.TLabel", wraplength=px(280),
        )
        self.category_hint.grid(row=6, column=1, sticky="ew", pady=(0, row_gap))
        self.streamer_url_var.trace_add("write", self._update_streamer_platform)
        self._update_streamer_platform()
        ttk.Entry(form, textvariable=self.streamer_id_var, state="readonly").grid(
            row=7, column=1, sticky="ew", pady=row_gap
        )
        self.enabled_check = ttk.Checkbutton(form, text="启用此主播", variable=self.streamer_enabled_var)
        self.enabled_check.grid(row=8, column=1, sticky="w", pady=2 * row_gap)
        self.save_streamer_button = ttk.Button(
            form, text="保存主播", style="Primary.TButton", command=self._save_streamer,
        )
        self.save_streamer_button.grid(row=9, column=1, sticky="e", pady=(px(4), px(18)))
        ttk.Separator(form).grid(row=10, column=0, columnspan=2, sticky="ew")
        self.platform_support_label = ttk.Label(
            form, text=PLATFORM_LINK_EXAMPLES, style="Muted.TLabel", justify=tk.LEFT,
        )
        self.platform_support_label.grid(row=12, column=0, columnspan=2, sticky="ew")
        self.examples_button = ttk.Button(
            form, text="查看链接示例", command=self._toggle_link_examples,
        )
        self.examples_button.grid(row=11, column=0, columnspan=2, sticky="w", pady=px(12))
        self.platform_support_label.grid_remove()

        def fit_labels(event):
            self.platform_support_label.configure(wraplength=max(1, event.width - px(12)))
            for hint in (self.streamer_platform_label, self.share_mode_hint, self.category_hint):
                hint.configure(wraplength=max(1, event.width - px(104)))

        form.bind("<Configure>", fit_labels, add="+")

    def _toggle_link_examples(self) -> None:
        if self.platform_support_label.winfo_manager():
            self.platform_support_label.grid_remove()
            self.examples_button.configure(text="查看链接示例")
        else:
            self.platform_support_label.grid()
            self.examples_button.configure(text="收起链接示例")
            self.root.after_idle(self.detail_canvas.yview_moveto, 1.0)

    def _build_scrollable_form(
        self,
        parent: ttk.Frame,
        build_content: Callable[[ttk.Frame], None],
        padding: int,
    ) -> tk.Canvas:
        """Share the existing form scroll behavior across details and settings."""
        parent.grid_rowconfigure(0, weight=1)
        parent.grid_columnconfigure(0, weight=1)
        canvas = tk.Canvas(
            parent,
            background=COLORS["surface"],
            highlightthickness=0,
            borderwidth=0,
        )
        scrollbar = AutoScrollbar(
            parent, orient=tk.VERTICAL, command=canvas.yview
        )
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar.mount(row=0, column=1)

        inner = ttk.Frame(
            canvas,
            style="Surface.TFrame",
            padding=(padding, padding, max(0, padding - scrollbar.winfo_reqwidth()), padding),
        )
        inner_window = canvas.create_window(
            (0, 0), window=inner, anchor="nw"
        )
        inner.bind(
            "<Configure>",
            lambda _event: canvas.configure(
                scrollregion=canvas.bbox("all")
            ),
        )
        canvas.bind(
            "<Configure>",
            lambda event: canvas.itemconfigure(
                inner_window, width=event.width
            ),
        )
        build_content(inner)

        def reveal_focused_control(event: tk.Event) -> None:
            bounds = canvas.bbox("all")
            if event.widget is inner or not bounds or bounds[3] <= canvas.winfo_height():
                return
            y = event.widget.winfo_rooty() - inner.winfo_rooty()
            bottom = y + event.widget.winfo_height()
            visible_top = canvas.canvasy(0)
            if y < visible_top:
                canvas.yview_moveto(y / bounds[3])
            elif bottom > visible_top + canvas.winfo_height():
                canvas.yview_moveto((bottom - canvas.winfo_height()) / bounds[3])

        def bind_scroll_controls(widget: tk.Misc) -> None:
            widget.bind(
                "<MouseWheel>",
                lambda event: self._scroll_form(event, canvas),
                add="+",
            )
            widget.bind("<FocusIn>", reveal_focused_control, add="+")
            for child in widget.winfo_children():
                bind_scroll_controls(child)

        bind_scroll_controls(inner)
        canvas.bind("<MouseWheel>", lambda event: self._scroll_form(event, canvas))
        return canvas

    def _scroll_settings(self, event: tk.Event) -> Optional[str]:
        return self._scroll_form(event, self.settings_canvas)

    def _scroll_form(self, event: tk.Event, canvas: tk.Canvas) -> Optional[str]:
        if isinstance(event.widget, (ttk.Treeview, ttk.Scrollbar)) or event.state & 0x0001 or not event.delta:
            return None
        bounds = canvas.bbox("all")
        if bounds and bounds[3] > canvas.winfo_height():
            direction = -1 if event.delta > 0 else 1
            top, bottom = canvas.yview()
            if (direction < 0 and top > 0) or (direction > 0 and bottom < 1):
                canvas.yview_scroll(direction, "units")
                return "break"
        return None

    def _build_settings_tab(self, parent: ttk.Frame) -> None:
        # Keep the two pairs of fields together on narrow, high-DPI screens.
        stack_titles = self.work_area[2] < 640 * self.display_scale
        gap = self._px(12)
        section_gap = self._px(24)
        if not stack_titles:
            parent.grid_columnconfigure(0, weight=1)
        parent.grid_columnconfigure(3, weight=2)
        parent.grid_columnconfigure(7, weight=2)
        for row, title in ((1, "直播检测"), (5, "通知提醒"), (9, "窗口与系统")):
            heading = ttk.Label(parent, text=title, style="Section.TLabel")
            if stack_titles:
                heading.grid(row=row - 1, column=0, columnspan=8, sticky="w", pady=(0, gap))
            else:
                heading.grid(row=row, column=0, sticky="w", padx=(0, self._px(48)))
            ttk.Separator(parent).grid(
                row=row + 2, column=0, columnspan=8, sticky="ew", pady=section_gap
            )

        # Both groups share the same label, value and unit columns.
        self.setting_inputs = []
        for row, column, label, variable, unit in (
            (1, 1, "检测间隔", self.check_interval_var, "秒"),
            (1, 4, "并发检测数", self.max_concurrent_var, "个"),
            (5, 1, "重复提醒间隔", self.repeat_interval_var, "秒"),
            (5, 4, "每场重复上限", self.max_repeat_var, "次"),
        ):
            ttk.Label(parent, text=label).grid(
                row=row, column=column, sticky="w", padx=(0, gap)
            )
            entry = ttk.Entry(
                parent, textvariable=variable, width=7 if stack_titles else 9, justify=tk.RIGHT
            )
            entry.grid(row=row, column=column + 1, sticky="w")
            ttk.Label(parent, text=unit, style="Muted.TLabel").grid(
                row=row, column=column + 2, sticky="w",
                padx=(self._px(8), self._px(48) if column == 1 else 0),
            )
            self.setting_inputs.append(entry)

        ttk.Label(
            parent,
            text="同平台依次检测。B 站、虎牙和斗鱼至少间隔 30 秒，快手至少 60 秒。",
            style="Muted.TLabel",
        ).grid(row=2, column=1, columnspan=7, sticky="w", pady=(gap, 0))

        options = ttk.Frame(parent, style="Surface.TFrame")
        options.grid(row=6, column=1, columnspan=7, sticky="w", pady=(gap, 0))
        self.notify_end_check = ttk.Checkbutton(
            options, text="下播时通知", variable=self.notify_end_var
        )
        self.notify_end_check.grid(row=0, column=0, padx=(0, section_gap))
        self.startup_check = ttk.Checkbutton(
            options, text="启动监控时发送汇总", variable=self.startup_notify_var
        )
        self.startup_check.grid(row=0, column=1, padx=(0, section_gap))
        self.daily_check = ttk.Checkbutton(
            options, text="抖音每日亲密度提醒", variable=self.daily_reminder_var
        )
        self.daily_check.grid(row=0, column=2)

        ttk.Label(parent, text="关闭窗口时").grid(row=9, column=1, sticky="w")
        self.close_action_combo = ttk.Combobox(
            parent,
            textvariable=self.close_action_var,
            values=tuple(CLOSE_ACTION_LABELS.values()),
            state="readonly" if IS_WINDOWS else tk.DISABLED,
            width=16,
        )
        self.close_action_combo.grid(
            row=9, column=2, columnspan=2, sticky="w", padx=(0, section_gap)
        )
        self.autostart_check = ttk.Checkbutton(
            parent,
            text="Windows 开机自启",
            variable=self.autostart_var,
            state=tk.NORMAL if IS_WINDOWS else tk.DISABLED,
        )
        self.autostart_check.grid(row=9, column=4, columnspan=4, sticky="w")
        self.autostart_hint = ttk.Label(
            parent,
            text="开机自启后，程序在托盘运行并监控所有已启用的主播。",
            style="Muted.TLabel",
        )
        self.autostart_hint.grid(row=10, column=1, columnspan=7, sticky="w", pady=(gap, 0))

        actions = ttk.Frame(parent, style="Surface.TFrame")
        actions.grid(row=12, column=0, columnspan=8, sticky="ew")
        actions.grid_columnconfigure(0, weight=1)
        ttk.Label(
            actions,
            text="系统设置保存后立即生效，检测和通知设置下次启动监控时生效。",
            style="Muted.TLabel",
            wraplength=self._px(350 if stack_titles else 520),
        ).grid(row=0, column=0, sticky="w")
        self.save_settings_button = ttk.Button(
            actions,
            text="保存设置",
            style="Primary.TButton",
            command=self._save_settings,
        )
        self.save_settings_button.grid(row=0, column=1, padx=(gap, 0))

    def _build_push_tab(self, parent: ttk.Frame) -> None:
        px = self._px
        gap = px(8)
        parent.grid_columnconfigure(0, weight=1)
        modes = ttk.Frame(parent)
        modes.grid(row=0, column=0, sticky="ew", pady=(0, px(14)))
        modes.grid_columnconfigure(3, weight=1)
        ttk.Label(modes, text="发送范围", style="Section.TLabel").grid(
            row=0, column=0, sticky="w"
        )
        self.push_mode_buttons = []
        for column, (value, label) in enumerate(
            (("all", "全部渠道"), ("selected", "自选渠道")), start=1
        ):
            button = ttk.Radiobutton(
                modes, text=label, variable=self.push_mode_var, value=value,
                style="Filter.TRadiobutton", command=self._refresh_push_channels,
            )
            button.grid(row=0, column=column, padx=(px(16) if column == 1 else gap, 0))
            self.push_mode_buttons.append(button)
        ttk.Label(
            modes, textvariable=self.push_count_var, style="Muted.TLabel",
        ).grid(row=0, column=3, sticky="e")

        table = ttk.Frame(parent)
        table.grid(row=1, column=0, sticky="ew")
        table.grid_columnconfigure(0, weight=1)
        self.push_selection_images = self._create_push_selection_images()
        ttk.Style(self.root).configure("Push.Treeview.Item", padding=(px(22), 0, 0, 0))
        self.push_tree = ttk.Treeview(
            table, columns=("name", "type", "result"),
            show=("tree", "headings"), selectmode="browse", height=6, style="Push.Treeview",
        )
        for column, label, width, minimum in (
            ("#0", "发送", 60, 60), ("name", "渠道名称", 288, 160),
            ("type", "渠道类型", 244, 136), ("result", "最近结果", 240, 180),
        ):
            self.push_tree.heading(column, text=label, anchor=tk.CENTER)
            self.push_tree.column(
                column, width=px(width), minwidth=px(minimum),
                stretch=column != "#0", anchor=tk.CENTER,
            )
        self.push_tree.grid(row=0, column=0, sticky="nsew")
        vertical = AutoScrollbar(table, orient=tk.VERTICAL, command=self.push_tree.yview)
        vertical.mount(row=0, column=1)
        horizontal = AutoScrollbar(table, orient=tk.HORIZONTAL, command=self.push_tree.xview)
        horizontal.mount(row=1, column=0)
        self.push_tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.push_tree.bind("<Button-1>", self._on_push_click)
        self.push_tree.bind("<space>", self._toggle_push_selection)
        self.push_tree.bind("<<TreeviewSelect>>", self._refresh_push_controls)
        self.push_tree.bind("<Double-1>", self._on_push_double_click)
        self.push_tree.bind("<Return>", lambda _event: self._edit_push_channel())
        self.push_empty = ttk.Label(
            self.push_tree, text="点击“新增渠道”，添加接收通知的账号或服务。", style="Muted.TLabel"
        )

        feedback = ttk.Frame(parent)
        feedback.grid(row=2, column=0, sticky="ew", pady=(px(10), px(18)))
        feedback.grid_columnconfigure(1, weight=1)
        self.push_hint = ttk.Label(feedback, style="Muted.TLabel", wraplength=px(340))
        self.push_hint.grid(row=0, column=0, sticky="w")
        result = ttk.Label(
            feedback, textvariable=self.push_test_result_var, style="Muted.TLabel",
            wraplength=px(430), justify=tk.RIGHT, anchor="e",
        )
        result.grid(row=0, column=1, sticky="ew", padx=(gap, 0))
        result.bind(
            "<Configure>",
            lambda event: result.configure(wraplength=max(1, event.width - px(4))),
        )

        actions = ttk.Frame(parent)
        actions.grid(row=3, column=0, sticky="ew")
        actions.grid_columnconfigure(3, weight=1)
        self.add_push_button = ttk.Button(actions, text="新增渠道", command=self._new_push_channel)
        self.edit_push_button = ttk.Button(actions, text="编辑", command=self._edit_push_channel)
        self.delete_push_button = ttk.Button(actions, text="删除", command=self._delete_push_channel)
        for column, button in enumerate(
            (self.add_push_button, self.edit_push_button, self.delete_push_button)
        ):
            button.grid(row=0, column=column, padx=(0, gap))
        self.test_selected_push_button = ttk.Button(
            actions, text="测试当前行", command=lambda: self._test_push(single=True)
        )
        self.test_push_button = ttk.Button(
            actions, text="测试发送范围", command=self._test_push,
        )
        self.test_selected_push_button.grid(row=0, column=4, padx=(0, gap))
        self.test_push_button.grid(row=0, column=5, padx=(0, px(16)))
        self.save_push_button = ttk.Button(
            actions, text="保存设置", style="Primary.TButton",
            command=self._save_push_settings,
        )
        self.save_push_button.grid(row=0, column=6)

    def _create_push_selection_images(self) -> Dict[bool, tk.PhotoImage]:
        """Keep checkbox outlines independent of system font glyph fallback."""
        size = self._px(16)
        border = self._px(1)
        images = {}
        for selected in (False, True):
            image = tk.PhotoImage(master=self.root, width=size, height=size)
            image.put(COLORS["accent"] if selected else COLORS["muted"], to=(0, 0, size, size))
            if selected:
                stroke = self._px(2)
                points = [(3 + i, 7 + i) for i in range(4)] + [(6 + i, 10 - i) for i in range(7)]
                for x, y in points:
                    left, top = round(x * size / 16), round(y * size / 16)
                    image.put(COLORS["surface"], to=(left, top, left + stroke, top + stroke))
            else:
                image.put(COLORS["surface"], to=(border, border, size - border, size - border))
            images[selected] = image
        return images

    def _push_values(self) -> Dict[str, Any]:
        return {
            "channels": deepcopy(self.push_channels),
            "push_mode": self.push_mode_var.get(),
            "selected_channel_ids": list(self.push_selected_ids),
        }

    def _push_busy(self) -> bool:
        return bool(
            self.monitoring_ui_active or self.testing_push
            or self.exiting or self.runtime_closed
        )

    def _highlighted_channel_id(self) -> str:
        selection = self.push_tree.selection()
        return str(selection[0]) if selection else ""

    def _refresh_push_controls(self, _event: Any = None) -> None:
        busy = self._push_busy()
        selected = bool(self._highlighted_channel_id())
        for button in (*self.push_mode_buttons, self.add_push_button, self.save_push_button):
            button.configure(state=tk.DISABLED if busy else tk.NORMAL)
        for button in (self.edit_push_button, self.delete_push_button, self.test_selected_push_button):
            button.configure(state=tk.NORMAL if selected and not busy else tk.DISABLED)
        use_all = self.push_mode_var.get() == "all"
        count = len(self.push_channels) if use_all else sum(
            channel["id"] in self.push_selected_ids for channel in self.push_channels
        )
        self.test_push_button.configure(state=tk.NORMAL if count and not busy else tk.DISABLED)
        summary = f"{count} / {len(self.push_channels)} 个渠道"
        if not count:
            summary = f"{summary}，当前不发送通知" if self.push_channels else "当前不发送通知"
        self.push_count_var.set(summary)
        if self.monitoring_ui_active:
            hint = "停止监控后可修改渠道。"
        elif not self.push_channels or self.testing_push:
            hint = ""
        elif use_all:
            hint = "下次启动监控时向全部渠道发送通知。"
        else:
            hint = "点“发送”列或按空格勾选，启动监控时生效。"
        self.push_hint.configure(text=hint)

    def _refresh_push_channels(self, *, reveal_id: str = "") -> None:
        tree = self.push_tree
        current_id = reveal_id or self._highlighted_channel_id()
        removed = set(tree.get_children()) - {item["id"] for item in self.push_channels}
        if removed:
            tree.delete(*removed)
        use_all = self.push_mode_var.get() == "all"
        for channel in self.push_channels:
            channel_id = channel["id"]
            included = use_all or channel_id in self.push_selected_ids
            if not tree.exists(channel_id):
                tree.insert("", tk.END, iid=channel_id)
            tree.item(
                channel_id, image=self.push_selection_images[included],
                values=(channel["name"], CHANNEL_TYPES[channel["type"]],
                        self.push_results.get(channel_id, "尚未测试")),
            )
        if current_id and tree.exists(current_id):
            tree.selection_set(current_id)
            tree.focus(current_id)
            if tree.winfo_ismapped():
                tree.see(current_id)
        empty = not self.push_channels
        if empty != bool(self.push_empty.winfo_manager()):
            self._set_push_empty(empty)
        # A saved/test summary belongs to the previous draft. Row results remain historical.
        self.push_test_result_var.set("")
        self._refresh_push_controls()

    def _set_push_empty(self, empty: bool) -> None:
        self.push_tree.configure(height=2 if empty else 6)
        self.add_push_button.configure(style="Primary.TButton" if empty else "TButton")
        self.save_push_button.configure(style="TButton" if empty else "Primary.TButton")
        for button in (self.edit_push_button, self.delete_push_button,
                       self.test_selected_push_button, self.test_push_button):
            if empty:
                button.grid_remove()
            else:
                button.grid()
        if empty:
            self.push_empty.place(relx=0.5, rely=0.65, anchor=tk.CENTER)
        else:
            self.push_empty.place_forget()

    def _on_push_double_click(self, event: tk.Event) -> str:
        tree = self.push_tree
        if not self._push_busy() and tree.identify_region(event.x, event.y) == "cell":
            channel_id = tree.identify_row(event.y)
            if channel_id:
                tree.selection_set(channel_id)
                tree.focus(channel_id)
                self._edit_push_channel()
        return "break"

    def _on_push_click(self, event: tk.Event) -> Optional[str]:
        channel_id = self.push_tree.identify_row(event.y)
        if channel_id and self.push_tree.identify_column(event.x) == "#0":
            self.push_tree.selection_set(channel_id)
            self.push_tree.focus(channel_id)
            self.push_tree.focus_set()
            self._toggle_push_selection()
            return "break"
        return None

    def _toggle_push_selection(self, _event: Any = None) -> str:
        channel_id = self._highlighted_channel_id()
        if channel_id and not self._push_busy() and self.push_mode_var.get() == "selected":
            if channel_id in self.push_selected_ids:
                self.push_selected_ids.remove(channel_id)
            else:
                self.push_selected_ids.append(channel_id)
            self._refresh_push_channels()
        return "break"

    def _new_push_channel(self) -> None:
        self._open_channel_editor()

    def _edit_push_channel(self) -> None:
        channel_id = self._highlighted_channel_id()
        channel = next((item for item in self.push_channels if item["id"] == channel_id), None)
        if channel:
            self._open_channel_editor(channel)

    def _open_channel_editor(self, channel: Optional[Mapping[str, Any]] = None) -> None:
        if self._push_busy():
            return
        if self.channel_editor is not None:
            self.channel_editor.lift()
            return
        window = tk.Toplevel(self.root)
        self.channel_editor = window
        window.title("编辑渠道" if channel else "新增渠道")
        window.transient(self.root)
        window.configure(background=COLORS["surface"])
        window.geometry(f"{self._px(600)}x{min(self._px(520), get_work_area(self.root)[3])}")

        def on_close() -> None:
            self.channel_editor = None

        configure_channel_editor(
            window, channel, px=self._px, build_scrollable_form=self._build_scrollable_form,
            on_save=self._upsert_push_channel, on_close=on_close, warning_color=COLORS["warning"],
        )

    def _upsert_push_channel(self, values: Mapping[str, Any]) -> None:
        if self._push_busy():
            return
        channel = normalize_channel(values)
        channels = deepcopy(self.push_channels)
        for index, existing in enumerate(channels):
            if existing["id"] == channel["id"]:
                channels[index] = channel
                break
        else:
            channels.append(channel)
        candidate = self._push_values()
        candidate["channels"] = channels
        self.push_channels = normalize_push_config(candidate)["channels"]
        self.push_results.pop(channel["id"], None)
        self._refresh_push_channels(reveal_id=channel["id"])

    def _delete_push_channel(self) -> None:
        if self._push_busy():
            return
        channel_id = self._highlighted_channel_id()
        channel = next((item for item in self.push_channels if item["id"] == channel_id), None)
        if not channel or not messagebox.askyesno(
            "删除渠道", f"确定删除“{channel['name']}”吗？", parent=self.root
        ):
            return
        self.push_channels = [item for item in self.push_channels if item["id"] != channel_id]
        self.push_selected_ids = [item for item in self.push_selected_ids if item != channel_id]
        self.push_results.pop(channel_id, None)
        self._refresh_push_channels()

    def _save_push_settings(self) -> bool:
        if self._push_busy():
            return False
        try:
            candidate = settings_snapshot(self.config, push=self._push_values())
            save_config_atomic(self.config_path, candidate)
        except (OSError, ValueError) as exc:
            messagebox.showerror("无法保存推送设置", str(exc), parent=self.root)
            return False
        self.config = candidate
        self.push_test_result_var.set("推送设置已保存。")
        return True

    def _startup_candidate(self) -> Dict[str, Any]:
        return settings_snapshot(self.config, settings=self._settings_values(), push=self._push_values())

    def _save_startup_drafts(self, candidate: Optional[Dict[str, Any]] = None) -> bool:
        try:
            if candidate is None:
                candidate = self._startup_candidate()
            save_config_atomic(self.config_path, candidate)
        except (OSError, ValueError) as exc:
            messagebox.showerror("无法开始监控", str(exc), parent=self.root)
            return False
        self.config = candidate
        return True

    def _load_settings_into_form(self) -> None:
        self.check_interval_var.set(str(self.config.get("check_interval", 30)))
        self.repeat_interval_var.set(
            str(self.config.get("repeat_notify_interval", 600))
        )
        self.max_repeat_var.set(
            str(self.config.get("max_repeat_notifications", 3))
        )
        self.max_concurrent_var.set(
            str(self.config.get("max_concurrent_checks", 2))
        )
        self.notify_end_var.set(self.config.get("notify_on_stream_end", True))
        self.startup_notify_var.set(self.config.get("startup_notify", False))
        self.daily_reminder_var.set(
            self.config.get("enable_daily_intimacy_reminder", True)
        )
        close_action = self.config.get("close_action", "exit")
        self.close_action_var.set(CLOSE_ACTION_LABELS.get(close_action, "退出主程序"))
        if IS_WINDOWS:
            self._load_autostart()

    def _load_autostart(self) -> None:
        self._autostart_readable = False
        self._autostart_enabled = False
        self._autostart_snapshot = None
        try:
            snapshot = get_autostart_snapshot()
            command = build_autostart_command(self.config_path)
            self._autostart_snapshot = snapshot
            self._autostart_enabled = bool(snapshot and snapshot[0] == command)
            self._autostart_readable = True
            self.autostart_check.configure(state=tk.NORMAL)
            hint = ("已有其他配置开启自启，勾选并保存可确认切换。"
                    if snapshot and not self._autostart_enabled else
                    "开机自启后，程序在托盘运行并监控所有已启用的主播。")
        except (OSError, ValueError):
            self.autostart_check.configure(state=tk.DISABLED)
            hint = "无法读取或设置开机自启，保存其他设置不会更改自启项。"
        self.autostart_var.set(self._autostart_enabled)
        self.autostart_hint.configure(text=hint)

    def _settings_values(self) -> Dict[str, Any]:
        return {
            "check_interval": self.check_interval_var.get(),
            "repeat_notify_interval": self.repeat_interval_var.get(),
            "max_repeat_notifications": self.max_repeat_var.get(),
            "max_concurrent_checks": self.max_concurrent_var.get(),
            "notify_on_stream_end": self.notify_end_var.get(),
            "startup_notify": self.startup_notify_var.get(),
            "enable_daily_intimacy_reminder": self.daily_reminder_var.get(),
            "close_action": CLOSE_ACTION_VALUES.get(
                self.close_action_var.get(), ""
            ),
        }

    def _save_settings(
        self, show_success: bool = True, include_system: bool = True
    ) -> bool:
        if getattr(self, "testing_push", False):
            return False
        previous_autostart = None
        registry_touched = False
        try:
            apply_system_settings = include_system and IS_WINDOWS
            candidate = settings_snapshot(
                self.config, settings=self._settings_values(), include_window=apply_system_settings,
            )
            if (
                apply_system_settings
                and candidate["close_action"] == "hide_to_tray"
                and not self.tray_available
            ):
                raise ValueError("任务栏托盘当前不可用，无法启用隐藏到托盘")
            if (apply_system_settings and getattr(self, "_autostart_readable", False)
                    and self.autostart_var.get() != self._autostart_enabled):
                enable = self.autostart_var.get()
                if enable and not self.tray_available:
                    raise ValueError("任务栏托盘当前不可用，无法启用静默开机自启")
                previous_autostart = self._autostart_snapshot
                if enable and previous_autostart and not messagebox.askyesno(
                    "切换开机自启配置",
                    f"现有自启配置为 {autostart_owner(previous_autostart)}\n"
                    f"改为当前配置 {self.config_path} 吗？",
                    parent=self.root,
                ):
                    return False
                written = set_autostart_enabled(enable, self.config_path, expected=previous_autostart)
                registry_touched = True
            save_config_atomic(self.config_path, candidate)
        except (OSError, ValueError) as exc:
            rollback_error = ""
            if IS_WINDOWS and registry_touched:
                try:
                    if get_autostart_snapshot() != written:
                        raise OSError("自启登记再次变化，已保留外部设置")
                    restore_autostart_value(previous_autostart)
                except OSError as rollback_exc:
                    rollback_error = f"\n恢复 Windows 自启设置也失败: {rollback_exc}"
            messagebox.showerror("无法保存设置", str(exc), parent=self.root)
            if rollback_error:
                messagebox.showerror(
                    "无法恢复自启设置", rollback_error.strip(), parent=self.root
                )
            return False
        self.config = candidate
        if registry_touched:
            self._load_autostart()
        if show_success:
            if self.monitoring_ui_active:
                messagebox.showinfo(
                    "设置已保存",
                    "窗口与系统设置已生效，监控参数将在下次启动时生效。",
                    parent=self.root,
                )
            else:
                self._set_global_status("stopped", "设置已保存")
        return True

    def _refresh_streamer_views(self) -> None:
        current_id = self.selected_streamer_id
        self.streamer_tree.delete(*self.streamer_tree.get_children())
        self.overview.reset()
        for entry in self.entries:
            key = entry["id"]
            self.streamer_tree.insert("", tk.END, iid=key)
            self._write_streamer_row(entry)
        self.streamer_count_label.configure(text=f"{len(self.entries)} 个")
        self.overview.apply_filter()
        if current_id and current_id in self.status_tree.get_children():
            self.status_tree.selection_set(current_id)
            self.status_tree.focus(current_id)
            self.status_tree.see(current_id)
        if self.status_tree.selection():
            self._on_status_selection_changed()
        elif not self.entries:
            self.remove_button.configure(state=tk.DISABLED)
            self.streamer_id_var.set("新增后自动生成")

    def _streamer_row_values(self, entry: Mapping[str, Any]):
        streamer_id = str(entry["id"])
        runtime = self.runtime_by_id.get(streamer_id, {})
        state = runtime.get("status", "pending")
        if runtime.get("error_kind") == "restricted" and state in {
            "error", "retrying", "unknown",
        }:
            state = "restricted"
        if runtime.get("suspended") and not runtime.get("stopped_by_user"):
            state = "suspended"
        if not entry.get("enabled", True):
            state = "stopped"
        name = compact_ui_text(
            runtime.get("nickname") or entry.get("label") or "未命名主播",
            80,
        )
        detail = compact_ui_text(
            runtime.get("last_error")
            or METHOD_LABELS.get(runtime.get("method"), runtime.get("method"))
            or ("已停用" if not entry.get("enabled", True) else "等待首次检测"),
            160,
        )
        if runtime.get("next_retry"):
            detail += f"  ·  下次重试 {runtime['next_retry']}"
        if runtime.get("notification_status"):
            detail += "  ·  " + compact_ui_text(runtime["notification_status"], 160)
        platform = gui_platform_name(
            str(runtime.get("platform") or entry.get("platform") or "douyin")
        )
        return state, name, platform, runtime.get("last_check", ""), detail

    def _refresh_runtime_row(self, streamer_id: str) -> None:
        entry = next(
            (item for item in self.entries if item["id"] == streamer_id), None
        )
        if entry is None:
            return
        self._write_streamer_row(entry)
        self.overview.apply_filter()
        if self.status_tree.selection() == (streamer_id,):
            self._show_selection_summary(streamer_id)

    def _write_streamer_row(self, entry: Mapping[str, Any]) -> None:
        state, name, platform, last_check, detail = self._streamer_row_values(entry)
        values = (status_text(state), platform, name)
        self.streamer_tree.item(entry["id"], values=values)
        self.overview.put(entry["id"], state, (*values, last_check, detail))

    def _show_selection_summary(self, key: str) -> None:
        title = compact_ui_text(self.runtime_by_id.get(key, {}).get("title"), 160)
        notification = compact_ui_text(self.runtime_by_id.get(key, {}).get("notification_status"), 160)
        health = self.runtime_by_id.get(key, {}).get("source_health", ())
        self.overview.show_selection(key, title, notification, self.streamer_logs.get(key), health)

    def _on_status_tree_double_click(self, event) -> None:
        streamer_id = self.status_tree.identify_row(event.y)
        if not streamer_id:
            return
        self.status_tree.selection_set(streamer_id)
        self.status_tree.focus(streamer_id)
        self._show_streamer_log(streamer_id)

    def _on_status_selection_changed(self, _event=None) -> None:
        selection = self.status_tree.selection()
        if selection:
            streamer_id = selection[0]
            self._show_selection_summary(streamer_id)
            if self.streamer_tree.exists(streamer_id) and self.streamer_tree.selection() != selection:
                self.streamer_tree.selection_set(streamer_id)
                self.streamer_tree.focus(streamer_id)
                self.streamer_tree.see(streamer_id)
                self._on_streamer_selected()
        else:
            self._show_selection_summary("")
        self._update_stop_selected_button()

    def _update_stop_selected_button(self) -> None:
        running = bool(
            self.monitoring_ui_active
            and self.service is not None
            and self.service_thread is not None
            and self.service_thread.is_alive()
        )
        selection = self.status_tree.selection()
        runtime = self.runtime_by_id.get(selection[0], {}) if selection else {}
        can_stop = bool(
            running
            and not self.stopping
            and runtime
            and not runtime.get("suspended", False)
            and runtime.get("status") != "stopped"
        )
        self.stop_selected_button.configure(
            state=tk.NORMAL if can_stop else tk.DISABLED
        )

    def _stop_selected_streamer(self) -> None:
        selection = self.status_tree.selection()
        if not selection or self.service is None:
            messagebox.showinfo(
                "停止主播", "请先在任务状态中选择一个正在监控的主播。", parent=self.root
            )
            return
        streamer_id = selection[0]
        entry = next(
            (item for item in self.entries if item["id"] == streamer_id), None
        )
        runtime = self.runtime_by_id.get(streamer_id, {})
        name = compact_ui_text(
            runtime.get("nickname")
            or (entry or {}).get("label")
            or "所选主播",
            80,
        )
        if not messagebox.askyesno(
            "停止所选主播",
            f"确定停止“{name}”的本次监控吗？\n\n其他主播会继续运行。",
            parent=self.root,
        ):
            return
        self.stop_selected_button.configure(state=tk.DISABLED)

        emit = gui_session.session_events(self.event_queue.put, self._session_token)
        gui_session.stop_selected(self.service, streamer_id, emit)

    def _show_streamer_log(self, streamer_id: str) -> None:
        existing = self.streamer_log_windows.get(streamer_id)
        if existing and existing["window"].winfo_exists():
            existing["window"].deiconify()
            existing["window"].lift()
            existing["window"].focus_force()
            return

        entry = next(
            (item for item in self.entries if item["id"] == streamer_id), None
        )
        if entry is None:
            return
        runtime = self.runtime_by_id.get(streamer_id, {})
        name = compact_ui_text(
            runtime.get("nickname") or entry.get("label") or "未命名主播",
            80,
        )

        window = tk.Toplevel(self.root)
        platform = gui_platform_name(str(entry.get("platform") or "douyin"))
        window.title(f"{platform} · {name} · 实时运行日志")
        window.configure(background=COLORS["surface"])
        frame_width, frame_height = window_frame_size(self.root)
        available_width = max(1, self.work_area[2] - frame_width)
        available_height = max(1, self.work_area[3] - frame_height)
        width = min(self._px(780), max(self._px(520), self.root.winfo_width()), available_width)
        height = min(self._px(520), max(self._px(360), self.root.winfo_height()), available_height)
        x = self.root.winfo_rootx() + (self.root.winfo_width() - width - frame_width) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - height - frame_height) // 2
        x = self.work_area[0] + min(available_width - width, max(0, x - self.work_area[0]))
        y = self.work_area[1] + min(available_height - height, max(0, y - self.work_area[1]))
        window.geometry(f"{width}x{height}+{x}+{y}")
        window.minsize(min(width, self._px(520)), min(height, self._px(340)))

        content = ttk.Frame(
            window, style="Surface.TFrame", padding=self._px(16)
        )
        content.pack(fill=tk.BOTH, expand=True)
        heading = ttk.Label(content, text=name, style="Section.TLabel")
        heading.pack(anchor="w")
        ttk.Label(
            content,
            text=f"{platform} · 本次监控日志",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(self._px(3), self._px(10)))

        text = ScrolledText(
            content,
            wrap=tk.WORD,
            font=self.fonts["body"],
            background=COLORS["canvas"],
            foreground=COLORS["text"],
            borderwidth=0,
            padx=self._px(10),
            pady=self._px(8),
        )
        text.pack(fill=tk.BOTH, expand=True)
        self.streamer_log_windows[streamer_id] = {
            "window": window,
            "heading": heading,
            "text": text,
            "has_logs": False,
        }

        def close_window() -> None:
            self.streamer_log_windows.pop(streamer_id, None)
            window.destroy()

        window.protocol("WM_DELETE_WINDOW", close_window)
        self._render_streamer_log_window(streamer_id)

    def _render_streamer_log_window(self, streamer_id: str) -> None:
        log_window = self.streamer_log_windows.get(streamer_id)
        if not log_window:
            return
        lines = self.streamer_logs.get(streamer_id)
        text = log_window["text"]
        text.configure(state=tk.NORMAL)
        text.delete("1.0", tk.END)
        if lines:
            text.insert(tk.END, "\n".join(lines) + "\n")
        else:
            text.insert(tk.END, "当前会话暂无日志。监控开始后将在这里实时显示。\n")
        text.configure(state=tk.DISABLED)
        text.see(tk.END)
        log_window["has_logs"] = bool(lines)

    def _refresh_activity(self) -> None:
        self._activity_job = None
        self.overview.show_activity(self.streamer_logs.get(self.overview.current))

    def _append_streamer_log(self, streamer_id: str, message: Any) -> None:
        was_full = (
            self.streamer_logs.count(streamer_id) >= self.streamer_logs.max_lines
        )
        line = self.streamer_logs.append(streamer_id, message)
        if self.overview.current == streamer_id and self._activity_job is None:
            self._activity_job = self.root.after_idle(self._refresh_activity)
        log_window = self.streamer_log_windows.get(streamer_id)
        if not log_window:
            return
        text = log_window["text"]
        text.configure(state=tk.NORMAL)
        if not log_window["has_logs"]:
            text.delete("1.0", tk.END)
            log_window["has_logs"] = True
        elif was_full:
            text.delete("1.0", "2.0")
        text.insert(tk.END, line + "\n")
        text.configure(state=tk.DISABLED)
        text.see(tk.END)

    def _attach_streamer_log_handler(self) -> None:
        self._detach_streamer_log_handler()
        self.streamer_log_handler = StreamerLogHandler(
            gui_session.session_events(self._enqueue_streamer_log_event, self._session_token)
        )
        logging.getLogger().addHandler(self.streamer_log_handler)

    def _enqueue_streamer_log_event(self, event: Dict[str, Any]) -> None:
        try:
            self.streamer_log_queue.put_nowait(event)
            return
        except queue.Full:
            pass
        try:
            self.streamer_log_queue.get_nowait()
        except queue.Empty:
            pass
        try:
            self.streamer_log_queue.put_nowait(event)
        except queue.Full:
            pass

    def _detach_streamer_log_handler(self) -> None:
        if self.streamer_log_handler is None:
            return
        logging.getLogger().removeHandler(self.streamer_log_handler)
        self.streamer_log_handler.close()
        self.streamer_log_handler = None

    def _new_streamer(self) -> None:
        if self.monitoring_ui_active or self.testing_push:
            return
        self.selected_streamer_id = ""
        self.editor_title.configure(text="新增主播")
        for tree in (self.status_tree, self.streamer_tree):
            tree.selection_remove(*tree.selection())
            tree.focus("")
        self.remove_button.configure(state=tk.DISABLED)
        self._update_stop_selected_button()
        self.streamer_id_var.set("新增后自动生成")
        self.streamer_label_var.set("")
        self.streamer_url_var.set("")
        self.streamer_share_mode_var.set(SHARE_MODE_LABELS["off"])
        self.streamer_category_var.set("")
        self.streamer_enabled_var.set(True)
        self.notebook.select(1)
        self.detail_canvas.yview_moveto(0)
        self.url_entry.focus_set()

    def _on_streamer_selected(self, _event=None) -> None:
        selection = self.streamer_tree.selection()
        if not selection:
            return
        streamer_id = selection[0]
        entry = next((item for item in self.entries if item["id"] == streamer_id), None)
        if entry is None:
            return
        self.selected_streamer_id = streamer_id
        self.editor_title.configure(text="编辑主播")
        self.streamer_id_var.set(streamer_id)
        self.streamer_label_var.set(entry.get("label", ""))
        self.streamer_url_var.set(entry["url"])
        self.streamer_share_mode_var.set(SHARE_MODE_LABELS[entry.get("douyin_share_mode", "off")])
        self.streamer_category_var.set(entry.get("douyin_live_category", ""))
        self.category_entry.xview_moveto(0)
        self.streamer_enabled_var.set(entry.get("enabled", True))
        if not self.monitoring_ui_active and not self.testing_push:
            self.remove_button.configure(state=tk.NORMAL)
        if self.status_tree.exists(streamer_id):
            if streamer_id not in self.status_tree.get_children():
                self.overview.clear_filter()
            if self.status_tree.selection() != (streamer_id,):
                self.status_tree.selection_set(streamer_id)
            self.status_tree.focus(streamer_id)
            self.status_tree.see(streamer_id)
        self._update_stop_selected_button()

    def _update_streamer_platform(self, *_args: Any) -> None:
        """Recognize public links locally as the user edits the form."""
        url = self.streamer_url_var.get().strip()
        color = COLORS["muted"]
        label = "输入链接后自动识别"
        platform = ""
        if url:
            try:
                validate_platform_url(url)
                platform = infer_platform(url)
                label = gui_platform_name(platform)
            except ValueError as exc:
                label = compact_ui_text(str(exc), 80)
                color = COLORS["warning"]
        self.streamer_platform_var.set(label)
        self.streamer_platform_label.configure(foreground=color)
        if platform and platform != "douyin":
            self.streamer_share_mode_var.set(SHARE_MODE_LABELS["off"])
            self.streamer_category_var.set("")
        for widget in (self.share_mode_label, self.share_mode_combo, self.share_mode_hint,
                       self.category_label, self.category_entry, self.category_hint):
            if platform == "douyin":
                widget.grid()
            else:
                widget.grid_remove()

    def _retire_streamer_data(self, streamer_id: str) -> None:
        self._retired_log_ids.add(streamer_id)
        self.streamer_logs.discard(streamer_id)
        self.runtime_by_id.pop(streamer_id, None)
        previous = self.streamer_log_windows.pop(streamer_id, None)
        if previous and previous["window"].winfo_exists():
            previous["window"].destroy()

    def _save_streamer(self) -> None:
        try:
            previous = next((item for item in self.entries if item["id"] == self.selected_streamer_id), None)
            candidate = deepcopy(self.config)
            url = validate_platform_url(self.streamer_url_var.get())
            douyin = infer_platform(url) == "douyin"
            mode = SHARE_MODE_VALUES[self.streamer_share_mode_var.get()] if douyin else None
            category = self.streamer_category_var.get().strip() if douyin else ""
            if self.selected_streamer_id:
                entry = update_streamer(
                    candidate,
                    self.selected_streamer_id,
                    url,
                    label=self.streamer_label_var.get(),
                    enabled=self.streamer_enabled_var.get(),
                    douyin_share_mode=mode,
                    douyin_live_category=category,
                )
            else:
                entry = add_streamer(
                    candidate,
                    url,
                    label=self.streamer_label_var.get(),
                    douyin_share_mode=mode,
                    douyin_live_category=category or None,
                )
                entry["enabled"] = self.streamer_enabled_var.get()
            replaced = bool(previous and previous["url"] != entry["url"])
            if replaced and not messagebox.askyesno(
                "更换监听目标", "保存新链接后将清除这位主播的运行记录，确定更换吗？", parent=self.root
            ):
                return
            save_config_atomic(self.config_path, candidate)
        except (OSError, ValueError) as exc:
            messagebox.showerror("无法保存主播", str(exc), parent=self.root)
            return
        self.config = candidate
        self.entries = list(self.config["streamers"])
        self.selected_streamer_id = entry["id"]
        if replaced:
            self._retire_streamer_data(entry["id"])
        elif previous and previous["label"] != entry["label"]:
            log = self.streamer_log_windows.get(entry["id"])
            if log and log["window"].winfo_exists():
                name = compact_ui_text(entry["label"] or "未命名主播", 80)
                platform = gui_platform_name(entry["platform"])
                log["window"].title(f"{platform} · {name} · 实时运行日志")
                log["heading"].configure(text=name)
        self.streamer_id_var.set(entry["id"])
        self.overview.clear_filter()
        self._refresh_streamer_views()
        self._set_global_status("stopped", "主播配置已保存")

    def _remove_selected_streamer(self) -> None:
        if not self.selected_streamer_id:
            messagebox.showinfo("删除主播", "请先选择一个主播。", parent=self.root)
            return
        entry = next(
            (item for item in self.entries if item["id"] == self.selected_streamer_id),
            None,
        )
        if entry is None:
            return
        name = entry.get("label") or entry["url"]
        if not messagebox.askyesno(
            "确认删除",
            f"确定删除主播“{name}”吗？\n\n此操作只删除本地配置。",
            parent=self.root,
        ):
            return
        try:
            candidate = deepcopy(self.config)
            remove_streamer(candidate, entry["id"])
            save_config_atomic(self.config_path, candidate)
        except (OSError, ValueError) as exc:
            messagebox.showerror("无法删除主播", str(exc), parent=self.root)
            return
        self.config = candidate
        self.entries = list(self.config["streamers"])
        self._retire_streamer_data(entry["id"])
        self.selected_streamer_id = ""
        self._new_streamer()
        self._refresh_streamer_views()
        self._set_global_status("stopped", "主播已删除")

    def _start_monitoring(self, silent: bool = False) -> bool:
        if getattr(self, "testing_push", False):
            return False
        if getattr(self, "channel_editor", None) is not None:
            self.channel_editor.lift()
            return False
        if getattr(self, "monitoring_ui_active", False) or (self.service_thread and self.service_thread.is_alive()):
            return False
        active_entries = enabled_streamers(self.config.get("streamers", []))
        if not active_entries:
            if silent:
                self._set_global_status("stopped", "没有已启用的主播")
            else:
                self._restore_window()
                messagebox.showwarning(
                    "无法开始监控", "请至少添加并启用一个主播。", parent=self.root
                )
            return False
        if getattr(self, "_confirming_start", False) or getattr(self, "exiting", False):
            return False
        try:
            candidate = self._startup_candidate()
        except (ValueError, OSError) as exc:
            messagebox.showerror("无法开始监控", str(exc), parent=self.root)
            return False
        if not has_push_targets(candidate) and not silent:
            self._restore_window()
            issue = ("请补齐旧版 Server酱 UID 或填写完整推送地址。"
                     if "missing_uid" in channel_issues(selected_channels(candidate)) else
                     "当前推送范围没有接收渠道。")
            self._confirming_start = True
            try:
                proceed = messagebox.askyesno(
                    "尚未配置推送", f"{issue}\n可以继续检测，但不会收到手机通知。\n\n仍然开始监控吗？",
                    parent=self.root,
                )
            finally:
                self._confirming_start = False
            if self.exiting:
                return False
            if not proceed:
                self.notebook.select(3)
                self.add_push_button.focus_set()
                return False
        if not self._save_startup_drafts(candidate):
            return False
        self.entries = list(self.config["streamers"])
        active_entries = enabled_streamers(self.entries)
        token = object()
        emit = gui_session.session_events(self.event_queue.put, token)
        try:
            self.service = create_monitor_service(
                self.config,
                active_entries,
                config_path=self.config_path,
                debug=self.debug,
                on_event=emit,
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            if silent:
                self._restore_window()
            messagebox.showerror("无法开始监控", f"设置已保存，但监控服务初始化失败。{exc}", parent=self.root)
            return False
        self._session_token = token
        self._last_report_sequence = 0
        self.push_results.clear()
        self._refresh_push_channels()
        self._retired_log_ids.clear()
        self.streamer_logs.clear()
        self._refresh_activity()
        self.streamer_log_queue = queue.Queue(maxsize=MAX_PENDING_LOG_EVENTS)
        for streamer_id in list(self.streamer_log_windows):
            self._render_streamer_log_window(streamer_id)
        self._attach_streamer_log_handler()
        self._set_running_ui(True)
        self.runtime_by_id = {}
        self.overview.clear_filter()
        self._refresh_streamer_views()
        self._set_global_status("starting", f"正在初始化 {len(active_entries)} 个主播")

        self.service_thread = gui_session.service_thread(self.service, emit)
        self.service_thread.start()
        return True

    def _stop_monitoring(self) -> None:
        if self.service is not None and not self.stopping:
            self.stopping = True
            self.stop_selected_button.configure(state=tk.DISABLED)
            self._set_global_status("stopping", "正在停止监控")
            self.start_button.configure(state=tk.DISABLED)
            self.service.stop()

    def _set_running_ui(self, running: bool) -> None:
        self.monitoring_ui_active = bool(running)
        self.stopping = False
        self.start_button.configure(
            text="停止全部" if running else "开始监控",
            style="Stop.TButton" if running else "Primary.TButton",
            command=self._stop_monitoring if running else self._start_monitoring,
            state=tk.DISABLED if self.testing_push else tk.NORMAL,
        )
        edit_state = tk.DISABLED if running or self.testing_push else tk.NORMAL
        self.share_mode_combo.configure(state=tk.DISABLED if edit_state == tk.DISABLED else "readonly")
        for widget in (
            self.new_button,
            self.overview.new,
            self.label_entry,
            self.url_entry,
            self.category_entry,
            self.enabled_check,
            self.save_streamer_button,
            self.notify_end_check,
            self.startup_check,
            self.daily_check,
            *self.setting_inputs,
        ):
            widget.configure(state=edit_state)
        if running:
            self.editor_hint.grid()
            self.overview.new.grid_remove()
        else:
            self.editor_hint.grid_remove()
            self.overview.new.grid()
        if not self.entries:
            self.overview.empty_action.configure(state=edit_state)
        self.remove_button.configure(state=edit_state if self.selected_streamer_id else tk.DISABLED)
        self._update_stop_selected_button()
        self._refresh_push_controls()
        self._sync_tray_state()

    def _set_global_status(self, state: str, detail: str) -> None:
        self.global_status_var.set(status_text(state))
        self.global_detail_var.set(detail)
        if not detail or detail in {"监控未启动", "监控已停止", "正在停止监控"}:
            self.status_detail.grid_remove()
        else:
            self.status_detail.grid()
        color = {
            "monitoring": COLORS["success"],
            "stopping": COLORS["warning"],
            "live": COLORS["success"],
            "starting": COLORS["accent"],
            "error": COLORS["danger"],
            "suspended": COLORS["warning"],
        }.get(state, COLORS["muted"])
        self.status_dot.configure(fg=color)

    def _test_push(self, single: bool = False) -> None:
        if self._push_busy() or self.channel_editor is not None:
            return
        try:
            candidate = normalize_push_config(self._push_values())
            if single:
                channel_id = self._highlighted_channel_id()
                candidate["push_mode"] = "selected"
                candidate["selected_channel_ids"] = [channel_id] if channel_id else []
            if not selected_channels(candidate):
                messagebox.showwarning(
                    "无法测试推送", "请选择至少一个接收渠道。", parent=self.root
                )
                return
            self.push_test_cancel = threading.Event()
            notifier = create_notifier(candidate, cancelled=self.push_test_cancel.is_set)
        except (ValueError, TypeError) as exc:
            messagebox.showerror("无法测试推送", str(exc), parent=self.root)
            return
        self.push_test_notifier = notifier
        self.testing_push = True
        self._set_running_ui(False)
        self.save_settings_button.configure(state=tk.DISABLED)
        self.push_test_result_var.set("正在测试所选渠道…" if single else "正在测试当前范围…")

        def verify() -> None:
            result: Dict[str, Any] = {"type": "push_test", "success": False}
            try:
                result["success"] = notifier.verify_connection()
                result["report"] = notifier.last_report
            except Exception:
                result["error"] = "推送测试未完成，请检查渠道配置和网络连接。"
            finally:
                try:
                    notifier.close()
                except Exception:
                    result["error"] = "推送连接关闭时发生异常。"
                finally:
                    self.event_queue.put(result)

        self.push_test_thread = threading.Thread(
            target=verify, name="monitor-push-test", daemon=True
        )
        self.push_test_thread.start()

    def _display_push_report(self, report: Any) -> str:
        if isinstance(report, Mapping):
            summary = str(report.get("summary", ""))
            results = report.get("results", [])
        else:
            summary = str(getattr(report, "summary", ""))
            results = getattr(report, "results", [])
        labels = {"accepted": "服务已接收", "rejected": "发送失败", "unknown": "结果未知", "cancelled": "已取消"}
        for result in results:
            channel_id = result.get("channel_id") if isinstance(result, Mapping) else getattr(result, "channel_id", "")
            status = result.get("status") if isinstance(result, Mapping) else getattr(result, "status", "")
            status = getattr(status, "value", status)
            if channel_id:
                code = result.get("error_code") if isinstance(result, Mapping) else getattr(result, "error_code", "")
                issues = {
                    "missing_uid": "请补齐 UID", "duplicate_destination": "重复地址，未提交",
                    "queue_full": "队满，未提交", "expired": "过期，未提交",
                    "stopped": "已取消", "check_failed": "复核失败，未提交",
                }
                text = issues.get(code, labels.get(str(status), "发送失败"))
                self.push_results[str(channel_id)] = text
                if self.push_tree.exists(str(channel_id)):
                    self.push_tree.set(str(channel_id), "result", text)
        self.push_test_result_var.set(summary)
        return summary

    def _cancel_push_test(self) -> None:
        cancel = getattr(self, "push_test_cancel", None)
        if cancel is not None:
            cancel.set()
        notifier = getattr(self, "push_test_notifier", None)
        dispatcher = getattr(notifier, "dispatcher", None)
        if dispatcher is not None:
            dispatcher.stop()

    def _join_push_test(self) -> None:
        self._cancel_push_test()
        thread = getattr(self, "push_test_thread", None)
        if thread is not None and thread is not threading.current_thread():
            thread.join()
        self.push_test_thread = None
        self.push_test_notifier = None

    def _drain_events(self) -> None:
        if self.runtime_closed:
            return
        if self.instance_guard is not None:
            try:
                if self.instance_guard.activation_requested():
                    self._restore_window()
            except OSError as exc:
                self.instance_guard = None
                messagebox.showerror(
                    "无法响应重复启动", str(exc), parent=self.root
                )
        try:
            while True:
                event = self.event_queue.get_nowait()
                self._handle_event(event)
                # A tray exit can destroy Tk synchronously when no work is in flight.
                if self.runtime_closed:
                    return
        except queue.Empty:
            pass
        for _ in range(MAX_LOG_EVENTS_PER_TICK):
            try:
                event = self.streamer_log_queue.get_nowait()
            except queue.Empty:
                break
            self._handle_event(event)
        if self.pending_close:
            service_alive = bool(self.service_thread and self.service_thread.is_alive())
            test_thread = getattr(self, "push_test_thread", None)
            if not service_alive and not (test_thread and test_thread.is_alive()):
                self._finish_exit()
                return
        delay = 200 if (
            self.testing_push
            or self.pending_close
            or (self.service_thread and self.service_thread.is_alive())
        ) else 750
        self.root.after(delay, self._drain_events)

    def _handle_event(self, event: Mapping[str, Any]) -> None:
        if event.get("_session_token") is not None and event.get("_session_token") is not self._session_token:
            return
        event_type = event.get("type")
        if event_type == "tray_ready":
            if self.tray_disabled_for_session:
                if self.tray_controller is not None:
                    self.tray_controller.stop(wait=False)
                return
            self.tray_available = True
            self.tray_error = ""
            self._sync_tray_state()
            if self.autostart_requested:
                self.autostart_requested = False
                self._start_monitoring(silent=True)
        elif event_type == "tray_failed":
            self.tray_available = False
            self.tray_disabled_for_session = True
            self.tray_error = str(event.get("error") or "未知错误")
            if self.tray_controller is not None:
                self.tray_controller.stop(wait=False)
            if not self.exiting:
                self._restore_window()
            if not self.tray_failure_reported and not self.exiting:
                self.tray_failure_reported = True
                messagebox.showerror(
                    "任务栏托盘不可用",
                    "程序已恢复主窗口，本次运行关闭窗口时将直接退出。\n\n"
                    f"详细信息: {self.tray_error}",
                    parent=self.root,
                )
        elif event_type == "tray_open":
            self._restore_window()
        elif event_type == "tray_start":
            self._start_monitoring()
        elif event_type == "tray_stop":
            self._stop_monitoring()
        elif event_type == "tray_exit":
            self._request_exit(restore_before_prompt=True)
        elif event_type == "log":
            streamer_id = str(event.get("streamer_id") or "")
            if streamer_id and streamer_id not in getattr(self, "_retired_log_ids", ()):
                self._append_streamer_log(streamer_id, event.get("message", ""))
        elif event_type in {
            "prepared",
            "prepare_error",
            "retrying",
            "notification",
            "status",
            "error",
            "suspended",
            "streamer_stopped",
        }:
            if not self.monitoring_ui_active or self.stopping:
                return
            if event_type == "notification" and event.get("delivery_report"):
                report = event["delivery_report"]
                sequence = report.get("sequence", 0)
                if sequence >= self._last_report_sequence:
                    self._last_report_sequence = sequence
                    self._display_push_report(report)
            if self.service is not None:
                self.runtime_by_id = {
                    item["id"]: item for item in self.service.snapshot()
                }
                streamer_id = str(event.get("streamer_id") or "")
                if streamer_id:
                    self._refresh_runtime_row(streamer_id)
            runnable = sum(
                not item.get("suspended", False) and not item.get("stopped_by_user", False)
                for item in self.runtime_by_id.values()
            )
            live = sum(
                item.get("status") == "live" for item in self.runtime_by_id.values()
            )
            self._set_global_status(
                "monitoring",
                f"{runnable} 个任务运行，{live} 个直播中",
            )
            self._update_stop_selected_button()
            self._sync_tray_state()
        elif event_type == "service_finished":
            self._detach_streamer_log_handler()
            self._set_running_ui(False)
            if event.get("success"):
                self.runtime_by_id = {}
                self._refresh_streamer_views()
                self._set_global_status("stopped", "监控已停止")
                self._sync_tray_state()
            else:
                self._set_global_status("error", "没有可继续运行的主播任务")
            self.service = None
            self.service_thread = None
        elif event_type == "fatal_error":
            self._detach_streamer_log_handler()
            self._set_running_ui(False)
            self._set_global_status("error", "监控服务异常结束")
            messagebox.showerror(
                "监控服务异常", str(event.get("error", "未知异常")), parent=self.root
            )
            self.service = None
            self.service_thread = None
        elif event_type == "push_test":
            self._join_push_test()
            self.testing_push = False
            if self.exiting:
                return
            self._set_running_ui(False)
            self.save_settings_button.configure(state=tk.NORMAL)
            summary = self._display_push_report(event["report"]) if event.get("report") is not None else ""
            if event.get("success"):
                messagebox.showinfo("测试推送", summary or "测试消息已被服务接收。", parent=self.root)
            else:
                detail = summary or event.get("error") or "请检查渠道配置和网络连接。"
                self.push_test_result_var.set(str(detail))
                messagebox.showwarning("测试推送结果", str(detail), parent=self.root)
        elif event_type == "streamer_stop_failed":
            self._update_stop_selected_button()
            messagebox.showinfo(
                "停止主播", "该主播尚未开始或已经停止。", parent=self.root
            )

    def _request_exit(self, restore_before_prompt: bool = False) -> None:
        if self.pending_close or self.runtime_closed:
            return
        service_running = bool(
            self.service_thread and self.service_thread.is_alive()
        )
        if service_running:
            if restore_before_prompt:
                self._restore_window()
            if not messagebox.askyesno(
                "退出程序",
                "监控仍在运行。确定停止全部任务并退出吗？",
                parent=self.root,
            ):
                return
        self.exiting = True
        self._cancel_push_test()
        test_thread = getattr(self, "push_test_thread", None)
        test_running = bool(test_thread and test_thread.is_alive())
        if service_running:
            self.pending_close = True
            self._stop_monitoring()
            return
        if test_running:
            self.pending_close = True
            return
        self._finish_exit()

    def _finish_exit(self) -> None:
        if self.runtime_closed:
            return
        self.runtime_closed = True
        self._join_push_test()
        self._detach_streamer_log_handler()
        if self.tray_controller is not None:
            self.tray_controller.stop()
        if self._window_paint_job is not None:
            self.root.after_cancel(self._window_paint_job)
            self._window_paint_job = None
        self.root.destroy()

    def shutdown_after_mainloop(self) -> None:
        """Release background integrations if Tk exits unexpectedly."""
        if self.runtime_closed:
            return
        self.runtime_closed = True
        self._join_push_test()
        self._detach_streamer_log_handler()
        if self.service is not None:
            self.service.stop()
        if (
            self.service_thread is not None
            and self.service_thread is not threading.current_thread()
        ):
            self.service_thread.join()
        if self.tray_controller is not None:
            self.tray_controller.stop()

    def _on_close(self) -> None:
        if (
            self.config.get("close_action", "exit") == "hide_to_tray"
            and self.tray_available
            and not self.exiting
        ):
            self.root.withdraw()
            return
        self._request_exit()


def run_gui(
    config_path: Optional[Path] = None,
    debug: bool = False,
    autostart: bool = False,
    instance_guard: Optional[WindowsInstanceGuard] = None,
) -> None:
    """Create and run the desktop application."""
    runtime.setup_logging(verbose=debug)
    enable_windows_high_dpi()
    root = tk.Tk()
    root.withdraw()
    try:
        app = MonitorGui(
            root,
            config_path or runtime.DEFAULT_CONFIG,
            debug=debug,
            autostart=autostart,
            instance_guard=instance_guard,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        messagebox.showerror("无法启动程序", str(exc), parent=root)
        root.destroy()
        return
    if runtime.log_file_unavailable():
        messagebox.showwarning("无法写入日志文件", "监控可以继续运行，日志仅在本次运行中可见。", parent=root)
    app.show_window()
    if not autostart:
        root.deiconify()
    try:
        root.mainloop()
    finally:
        app.shutdown_after_mainloop()


if __name__ == "__main__":
    from gui_entry import main

    main(force_gui=True)
