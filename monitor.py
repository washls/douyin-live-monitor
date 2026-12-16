#!/usr/bin/env python3
"""
Live Monitor with multi-channel notifications including ServerChan Max and SC3.

Usage:
    python monitor.py                  # Run with config.json
    python monitor.py --once           # Single check
    python monitor.py --config my.json # Custom config
"""

import argparse
import json
import logging
from logging.handlers import RotatingFileHandler
import signal
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, Callable, Optional

from douyin_monitor.douyin_client import DouyinClient
from douyin_monitor.platform_clients import create_platform_client, infer_platform, platform_name
from douyin_monitor.monitor_service import (
    LiveStatusUnknownError,
    MonitorCheckCancelled,
    MonitorService,
)
from douyin_monitor.monitor_types import StreamerStatus, WorkerPreparation
from douyin_monitor.monitor_errors import ProfileLinkError, retry_delay
from douyin_monitor.notifier import MultiChannelNotifier, ServerChanNotifier
from douyin_monitor.push_config import CHANNEL_TYPES, has_push_targets, normalize_push_config
from douyin_monitor.serverchan import input_config, needs_legacy_uid
from douyin_monitor.streamer_config import (
    add_streamer,
    enabled_streamers,
    ensure_private_config_permissions,
    remove_streamer,
    save_config_atomic,
    set_streamer_enabled,
    validate_streamer_url,
    normalize_app_config,
)
from douyin_monitor.streamer_logging import RedactingFormatter

# ===== Path Helpers (supports PyInstaller frozen exe) =====

def _get_runtime_dir() -> Path:
    """Get the directory where the executable/config lives.

    When frozen by PyInstaller, sys.executable is the .exe path.
    When running as script, __file__ is the .py path.
    """
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).parent
    return Path(__file__).parent


# ===== Constants =====
APP_VERSION = "1.9.3"
BASE_DIR = _get_runtime_dir()
DEFAULT_CONFIG = BASE_DIR / "config.json"
LOG_FILE = BASE_DIR / "monitor.log"
STATE_FILE = BASE_DIR / ".monitor_state.json"

# ===== Logging Setup =====


def _configure_console_output(stream) -> None:
    """Use UTF-8 on Windows without replacing or closing the stdio stream."""
    if sys.platform != "win32" or not hasattr(stream, "reconfigure"):
        return
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError, ValueError):
        pass


def setup_logging(verbose: bool = False) -> logging.Logger:
    """Configure dual-output logging.

    - Console: WARNING level by default (only errors / warnings are shown).
      Use --verbose to raise the console level to DEBUG.
    - File: always DEBUG — every check, every method detail is saved.

    Idempotent: if handlers are already configured, returns immediately.
    """
    root = logging.getLogger()
    if root.handlers:
        return logging.getLogger("douyin_monitor")

    root.setLevel(logging.DEBUG)

    # --- console handler ------------------------------------------------
    console = None
    if sys.stdout is not None:
        _configure_console_output(sys.stdout)
        console = logging.StreamHandler(sys.stdout)
        console.setLevel(logging.DEBUG if verbose else logging.WARNING)
        console.setFormatter(
            RedactingFormatter(
                "%(asctime)s  %(message)s",
                datefmt="%H:%M:%S",
            )
        )

    # --- file handler --------------------------------------------------
    # Keep verbose diagnostics available without allowing monitor.log to grow
    # indefinitely during long-running monitoring.
    file_handler = RotatingFileHandler(
        str(LOG_FILE),
        maxBytes=2 * 1024 * 1024,
        backupCount=2,
        encoding="utf-8",
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(
        RedactingFormatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )

    if console is not None:
        root.addHandler(console)
    root.addHandler(file_handler)

    # urllib3 DEBUG output includes full request URLs. Push URLs contain the
    # SendKey, so third-party connection logs must never be written verbatim.
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    return logging.getLogger("douyin_monitor")


logger = logging.getLogger("douyin_monitor")


# ── Tiny helper: print to terminal AND write to log in one call ──
def _echo(level: int, msg: str) -> None:
    """Log at *level* (→ file always, → console only if WARNING+)."""
    logger.log(level, msg)

# ===== State Management =====


class MonitorState:
    """Tracks the monitoring state to avoid duplicate notifications.

    Notification behavior:
      - First detection of going live → push immediately.
      - While still live → push every N seconds (repeat_notify_interval),
        up to max_repeat_notifications times.
      - New stream (different room_id) → reset and treat as new "went_live".
    """

    UNKNOWN = "unknown"
    OFFLINE = "offline"
    LIVE = "live"

    def __init__(self, clock: Optional[Callable[[], float]] = None):
        self._clock = clock or (lambda: time.time())
        self.status = self.UNKNOWN
        self.last_live_start: Optional[float] = None
        self.last_status_change: float = self._clock()
        self.streamer_nickname: str = ""
        self.stream_room_id: str = ""
        self.stream_session_id: str = ""
        self.stream_live_url: str = ""
        self.stream_title: str = ""
        self.notification_sent: bool = False
        # Repeat notification tracking (while still live)
        self.repeat_notify_count: int = 0
        self.last_repeat_notify_time: float = 0.0
        self.max_repeat_notifications: int = 3
        self.repeat_notify_interval: int = 600  # 10 minutes in seconds
        # Daily intimacy reminder tracking
        self._daily_reminder_minutes_sent: set = set()  # e.g. {57, 58, 59}
        self._daily_reminder_date: str = ""  # track date to reset on new day

    def transition(self, is_live: bool, info: Dict[str, Any]) -> str:
        """
        Update state based on current live status.
        Returns 'went_live', 'went_offline', 'still_live', or 'no_change'.
        """
        nickname = info.get("nickname", self.streamer_nickname)
        room_id = info.get("room_id", "")
        title = info.get("title", "")
        session_id = str(info.get("session_id") or "")
        platform = info.get("platform", "douyin")

        if is_live:
            # Snapshot old room_id BEFORE updating, so we can detect new streams
            old_room_id = self.stream_room_id
            old_session_id = self.stream_session_id

            if nickname:
                self.streamer_nickname = nickname
            if room_id:
                self.stream_room_id = room_id
            if title:
                self.stream_title = title
            if session_id:
                self.stream_session_id = session_id
            if info.get("live_url"):
                self.stream_live_url = info["live_url"]

            if self.status == self.LIVE:
                # Still live — but reset if stream changed (new room = new stream)
                new_session = bool(session_id and old_session_id and session_id != old_session_id)
                new_room = bool(platform == "douyin" and room_id and old_room_id and room_id != old_room_id)
                if new_session or new_room:
                    logger.info("检测到新直播间 (可能是新一轮直播)")
                    self.notification_sent = False
                    self.repeat_notify_count = 0
                    self.last_repeat_notify_time = 0.0
                    self.last_live_start = self._clock()
                    self.last_status_change = self._clock()
                    return "went_live"

                # Still live, same room — check for repeat notification
                return "still_live"

            # Transition: OFFLINE/UNKNOWN -> LIVE
            logger.info(f"状态变更: {self.status} -> LIVE")
            self.status = self.LIVE
            self.last_live_start = self._clock()
            self.last_status_change = self._clock()
            self.notification_sent = False
            self.repeat_notify_count = 0
            self.last_repeat_notify_time = 0.0
            self.stream_session_id = session_id
            return "went_live"

        else:
            if self.status != self.LIVE:
                # Still offline
                if self.status == self.UNKNOWN:
                    self.status = self.OFFLINE
                # Update nickname cache
                if nickname:
                    self.streamer_nickname = nickname
                return "no_change"

            # Transition: LIVE -> OFFLINE
            duration = self._format_duration()
            logger.info(
                f"状态变更: LIVE -> OFFLINE (直播时长: {duration})"
            )
            self.status = self.OFFLINE
            self.stream_session_id = ""
            self.last_status_change = self._clock()
            return "went_offline"

    def _format_duration(self) -> str:
        """Format the current live duration as a human-readable string."""
        if not self.last_live_start:
            return ""
        secs = int(self._clock() - self.last_live_start)
        hours, remainder = divmod(secs, 3600)
        mins, secs = divmod(remainder, 60)
        parts = []
        if hours:
            parts.append(f"{hours}小时")
        if mins:
            parts.append(f"{mins}分钟")
        parts.append(f"{secs}秒")
        return "".join(parts)

    def should_notify_first_live(self) -> bool:
        """Check if we should send the FIRST live notification.

        Always sends on first detection; no cooldown.
        """
        return not self.notification_sent

    def mark_first_notification_sent(self) -> None:
        """Commit the first-live attempt so the event is never replayed."""
        self.notification_sent = True
        self.last_repeat_notify_time = self._clock()

    def should_notify_repeat(self) -> bool:
        """Check if we should send a REPEAT notification while still live.

        Returns True every `repeat_notify_interval` seconds,
        up to `max_repeat_notifications` times.
        """
        if self.status != self.LIVE or not self.notification_sent:
            return False
        if self.repeat_notify_count >= self.max_repeat_notifications:
            return False
        if self._clock() - self.last_repeat_notify_time < self.repeat_notify_interval:
            return False
        self.repeat_notify_count += 1
        self.last_repeat_notify_time = self._clock()
        logger.info(
            f"重复推送 ({self.repeat_notify_count}/"
            f"{self.max_repeat_notifications})"
        )
        return True

    def get_summary(self) -> str:
        """Get a human-readable status summary."""
        status_icons = {
            self.UNKNOWN: "[?]",
            self.OFFLINE: "[O]",
            self.LIVE: "[LIVE]",
        }
        icon = status_icons.get(self.status, "[?]")
        nickname = self.streamer_nickname or "未知博主"
        return f"{icon} [{self.status.upper()}] {nickname}"


# ===== Configuration =====


def load_config(config_path: Path, *, persist_migration: bool = True) -> Dict[str, Any]:
    """Load configuration from JSON file. Create default if not exists."""
    if not config_path.exists():
        logger.info(f"配置文件不存在，将创建默认配置: {config_path}")
        config = _default_config()
        if persist_migration:
            try:
                save_config_atomic(config_path, config)
            except OSError as e:
                logger.warning(f"创建配置文件失败: {e}")
        return config

    with open(config_path, "r", encoding="utf-8") as f:
        config = json.load(f)

    normalized = normalize_app_config(config)
    if not persist_migration:
        return normalized
    if normalized != config:
        save_config_atomic(config_path, normalized)
    else:
        ensure_private_config_permissions(config_path)
    return normalized


def _default_config() -> Dict[str, Any]:
    """Return default configuration values."""
    return {
        "channels": [],
        "push_mode": "all",
        "selected_channel_ids": [],
        "check_interval": 30,
        "notify_on_stream_end": True,
        "repeat_notify_interval": 600,
        "max_repeat_notifications": 3,
        "startup_notify": False,
        "enable_daily_intimacy_reminder": True,
        "max_concurrent_checks": 2,
        "close_action": "exit",
        "streamers": [],
    }


def _pause_if_frozen() -> None:
    """Pause before exit when running as a frozen PyInstaller exe.

    This keeps the console window open so the user can read any error
    messages before the window disappears.
    """
    if getattr(sys, 'frozen', False):
        try:
            input("按 Enter 键退出...")
        except (EOFError, KeyboardInterrupt):
            pass


def _create_notifier(config: Dict[str, Any]) -> ServerChanNotifier:
    """Compatibility wrapper for the public application assembly helper."""
    from douyin_monitor.application import create_notifier

    return create_notifier(config)


def is_serverchan_configured(config: Dict[str, Any]) -> bool:
    """Check if Server酱 is properly configured."""
    try:
        return any(item["type"] == "serverchan" for item in normalize_push_config(config)["channels"])
    except ValueError:
        return False


def prompt_serverchan_config(config_path: Path, config: Dict[str, Any]) -> Dict[str, Any]:
    """Compatibility prompt for callers configuring a single ServerChan destination."""
    from getpass import getpass

    print("Server酱 Max 推送配置（兼容旧版）")
    print("在 https://max.ft07.com 复制 SendKey，旧版可到 https://max.ft07.com/mo3 开启接管。")

    while True:
        try:
            value = getpass("请粘贴 SendKey 或完整推送链接，直接回车跳过：").strip()
            if not value:
                break
            uid = input("请输入旧版 UID：") if needs_legacy_uid(value) else ""
            settings = input_config(value, uid)
        except (EOFError, KeyboardInterrupt):
            print("\n已取消，跳过推送配置")
            break
        except ValueError as exc:
            print(exc)
        else:
            if "channels" in config:
                config["channels"].append({
                    "id": "legacy_serverchan", "type": "serverchan", "name": "Server酱",
                    "config": settings,
                })
            else:
                config.update(push_url=settings["push_url"], sendkey=settings["sendkey"], push_uid=settings["uid"])
            try:
                save_config_atomic(config_path, config)
                print("Server酱配置已保存")
            except OSError as e:
                logger.warning(f"保存配置失败: {e}")
            break

    return config


# ===== Monitor State Persistence =====


def load_monitor_state() -> Dict[str, Any]:
    """Load the previously monitored streamer info from state file."""
    if STATE_FILE.exists():
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                state = json.load(f)
            return state
        except (json.JSONDecodeError, KeyError):
            logger.warning("状态文件损坏，将重新创建")
    return {}


def save_monitor_state(target_url: str, nickname: str = "") -> None:
    """Save the current monitored streamer info to state file."""
    state = {
        "target_url": target_url,
        "nickname": nickname,
        "last_monitored_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        logger.debug(f"监控状态已保存: {STATE_FILE}")
    except OSError as e:
        logger.warning(f"保存状态文件失败: {e}")


# ===== Interactive Target URL Prompt =====


def prompt_target_url() -> str:
    """
    Prompt the user to choose which streamer to monitor.

    On first run: asks for the streamer's profile link.
    On subsequent runs: shows the previous streamer and asks
    whether to continue or switch to a new one.

    Returns:
        The target URL to monitor.
    """
    prev_state = load_monitor_state()
    prev_url = prev_state.get("target_url", "")
    prev_nick = prev_state.get("nickname", "")
    prev_time = prev_state.get("last_monitored_at", "")

    print()
    print("=" * 50)
    print(f"         Douyin Live Monitor  v{APP_VERSION}")
    print("=" * 50)
    print()

    if prev_url:
        # Previous streamer exists — ask to continue or switch
        print("📌 上次监控的主播:")
        if prev_nick:
            print(f"   昵称: {prev_nick}")
        print(f"   链接: {prev_url}")
        if prev_time:
            print(f"   上次监控时间: {prev_time}")
        print()
        print("是否继续监控该主播？")
        print("  [Y] 是，继续监控")
        print("  [N] 否，切换新主播")
        print("  [Q] 退出")
        print()

        while True:
            try:
                choice = input("请输入选择 (Y/N/Q): ").strip().upper()
            except (EOFError, KeyboardInterrupt):
                print("\n已取消")
                sys.exit(0)

            if choice in ("Y", "YES"):
                print(f"\n✅ 继续监控: {prev_nick or prev_url}")
                print()
                return prev_url
            elif choice in ("N", "NO"):
                print("\n🔄 准备切换新主播...")
                print()
                break  # Fall through to new URL prompt
            elif choice in ("Q", "QUIT", "EXIT"):
                print("\n👋 已退出")
                sys.exit(0)
            else:
                print("❌ 无效输入，请输入 Y (继续) / N (切换) / Q (退出)")

    # Prompt for new target URL
    print("请粘贴要监控的主播主页链接:")
    print("示例: https://v.douyin.com/xxxxx/")
    print("       https://www.douyin.com/user/xxxxx")
    print()

    while True:
        try:
            url = input("链接: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n已取消")
            sys.exit(0)

        if not url:
            print("❌ 链接不能为空，请重新输入")
            continue

        # Clean the input: extract just the URL portion
        # Users often paste raw share text like:
        #   "https://v.douyin.com/xxxxx/ 3@1.com :4pm"
        # where the trailing text is a Douyin copy-paste artifact.
        # Split on whitespace and find the first http(s) token.
        tokens = url.split()
        url = ""
        for token in tokens:
            if token.startswith("http://") or token.startswith("https://"):
                url = token
                break
        if not url:
            # Fallback: take the first token if none starts with http
            url = tokens[0] if tokens else ""

        try:
            url = validate_streamer_url(url)
        except ValueError as exc:
            print(f"⚠️  {exc}，请确认后重新输入")
            continue

        print(f"\n✅ 已设置监控目标: {url}")
        print()
        return url


# ===== Main Monitor =====


class MonitorConfigurationError(ValueError):
    """The supplied configuration cannot create a monitor worker."""


class DouyinLiveMonitor:
    """Main monitor that orchestrates detection and notification."""

    def __init__(
        self,
        config: Dict[str, Any],
        target_url: str = "",
        debug: bool = False,
        daily_reminder_managed_externally: bool = False,
        client: Optional[DouyinClient] = None,
        notifier: Optional[ServerChanNotifier] = None,
        clock: Optional[Callable[[], float]] = None,
        platform: str = "",
    ):
        self.config = config
        self.target_url = target_url or config.get("target_url", "")
        self.check_interval = config.get("check_interval", 30)
        self.notify_on_end = config.get("notify_on_stream_end", True)
        self.daily_reminder_managed_externally = bool(
            daily_reminder_managed_externally
        )

        if not self.target_url:
            raise MonitorConfigurationError("未设置目标主播链接")
        try:
            self.platform = platform or infer_platform(str(self.target_url))
            self.target_url = validate_streamer_url(str(self.target_url), self.platform)
        except ValueError as exc:
            raise MonitorConfigurationError(str(exc)) from exc

        # Initialize components
        self.client = client or create_platform_client(self.platform, debug=debug)
        self._uses_platform_adapter = client is None or callable(getattr(type(client), "resolve", None))
        self.notifier = notifier or _create_notifier(config)

        self.state = MonitorState(clock=clock)
        self._pending_offline = False
        self.state.repeat_notify_interval = config.get(
            "repeat_notify_interval", 600
        )
        self.state.max_repeat_notifications = config.get(
            "max_repeat_notifications", 3
        )
        self.running = True
        self._stop_event = threading.Event()
        self._check_lock = threading.Lock()
        if isinstance(self.notifier, MultiChannelNotifier):
            previous_cancelled = self.notifier.cancelled
            self.notifier.cancelled = lambda: self._stop_event.is_set() or (
                previous_cancelled is not None and previous_cancelled()
            )

    def _resolve_sec_uid(self) -> Optional[str]:
        """Resolve the target user's sec_uid."""
        try:
            logger.info("正在解析目标用户")
            final_url = self.client.resolve_short_link(self.target_url)
            sec_uid = self.client.extract_sec_uid(final_url)

            if sec_uid:
                logger.debug("已确认主播标识")
                return sec_uid
            else:
                raise ProfileLinkError("无法从主播链接中提取账号，请使用主播主页链接")

        except Exception as e:
            logger.error("解析用户失败 (%s)", type(e).__name__)
            raise

    def prepare(self) -> WorkerPreparation:
        """Resolve the target before scheduled checks begin."""
        with self._check_lock:
            self._raise_if_stopped()
            if getattr(self, "_uses_platform_adapter", False):
                prepared = self.client.resolve(self.target_url)
                self._raise_if_stopped()
                self.state.streamer_nickname = str(prepared.get("nickname") or "")
                self.target_url = str(prepared.get("url") or self.target_url)
                return WorkerPreparation(
                    platform=self.platform,
                    target_id=str(prepared.get("target_id") or ""),
                    sec_uid=str(prepared.get("target_id") or "") if self.platform == "douyin" else "",
                    nickname=self.state.streamer_nickname,
                    url=self.target_url,
                    status=StreamerStatus(self.state.status),
                )
            sec_uid = self._resolve_sec_uid() or ""
            self._raise_if_stopped()
            return WorkerPreparation(
                sec_uid=sec_uid,
                nickname=self.state.streamer_nickname,
                status=StreamerStatus(self.state.status),
            )

    def _handle_live_detected(self, info: Dict[str, Any]) -> None:
        """Handle when streamer goes live (first detection)."""
        if not self.state.should_notify_first_live():
            return

        nickname = info.get("nickname") or self.state.streamer_nickname
        room_id = info.get("room_id", "")
        title = info.get("title", "")

        line = f"🔴 {nickname} 开播! 房间 {room_id}"
        if title:
            line += f"  {title[:30]}"
        print(line)
        logger.info(f"[LIVE] 检测到开播! 博主: {nickname}, 房间: {room_id}")

        success = self.notifier.send_live_notification(
            nickname=nickname,
            room_id=room_id,
            title=title,
            platform=getattr(self, "platform", "douyin"),
            live_url=info.get("live_url", ""),
        )
        self.state.mark_first_notification_sent()

        if isinstance(self.notifier, MultiChannelNotifier):
            logger.info("开播推送: %s", self.notifier.last_report.summary)
        elif success:
            logger.info("[OK] 开播通知已发送!")
        else:
            logger.error("[FAIL] 开播通知发送失败!")

    def _handle_repeat_notification(self, info: Dict[str, Any]) -> None:
        """Handle periodic repeat notification while streamer is still live."""
        nickname = info.get("nickname") or self.state.streamer_nickname
        room_id = info.get("room_id", "")
        title = info.get("title", "")
        count = self.state.repeat_notify_count
        max_count = self.state.max_repeat_notifications

        logger.info(
            f"[REPEAT] 仍在直播中 ({count}/{max_count}): "
            f"{nickname}, 房间: {room_id}"
        )

        duration_str = self.state._format_duration()

        success = self.notifier.send_repeat_live_notification(
            nickname=nickname,
            room_id=room_id,
            title=title,
            repeat_count=count,
            max_repeat=max_count,
            duration=duration_str,
            platform=getattr(self, "platform", "douyin"),
            live_url=info.get("live_url", ""),
        )

        if isinstance(self.notifier, MultiChannelNotifier):
            logger.info("持续直播推送: %s", self.notifier.last_report.summary)
        elif success:
            logger.info(f"[OK] 重复推送已发送 ({count}/{max_count})!")
        else:
            logger.error("[FAIL] 重复推送发送失败!")

    def _check_daily_intimacy_reminder(self, info: Dict[str, Any]) -> None:
        """Check and send daily intimacy reminder at 23:57, 23:58, 23:59.

        Only sends when the streamer is currently live.
        Each minute slot is sent at most once per day.
        """
        if getattr(self, "platform", "douyin") != "douyin" or not self.config.get("enable_daily_intimacy_reminder", True):
            return
        if self.daily_reminder_managed_externally:
            return

        now = datetime.now()
        hour = now.hour
        minute = now.minute
        today = now.strftime("%Y-%m-%d")

        # Only trigger at 23:57, 23:58, 23:59
        if hour != 23 or minute not in (57, 58, 59):
            return

        # Reset sent-set when date has changed
        if self.state._daily_reminder_date != today:
            self.state._daily_reminder_minutes_sent.clear()
            self.state._daily_reminder_date = today

        # Already sent for this minute slot today
        if minute in self.state._daily_reminder_minutes_sent:
            return

        # Only send when the streamer is currently live
        if self.state.status != self.state.LIVE:
            logger.debug(
                f"[亲密度提醒] 23:{minute} 但主播不在直播中，跳过"
            )
            return

        nickname = info.get("nickname") or self.state.streamer_nickname
        room_id = info.get("room_id", "")
        title = info.get("title", "")

        print(f"\n⏰ 每日亲密度提醒 (23:{minute}) - {nickname} 仍在直播!")
        logger.info(f"[亲密度提醒] 23:{minute} - {nickname} 亲密度即将刷新")

        success = self.notifier.send_daily_intimacy_reminder(
            nickname=nickname,
            minute=minute,
            room_id=room_id,
            title=title,
            live_url=info.get("live_url", ""),
        )
        self.state._daily_reminder_minutes_sent.add(minute)

        if success:
            logger.info(f"[OK] 亲密度提醒已发送 (23:{minute})!")
        else:
            logger.error(f"[FAIL] 亲密度提醒发送失败 (23:{minute})!")

    def _handle_stream_end(self) -> None:
        """Handle when streamer goes offline."""
        if not self.notify_on_end:
            return

        nickname = self.state.streamer_nickname
        duration = self.state._format_duration()

        print(f"⚫ {nickname} 已下播 (时长 {duration})")
        logger.info(f"[OFFLINE] 直播结束: {nickname}")

        self.notifier.send_stream_end_notification(
            nickname=nickname, duration=duration,
            platform=getattr(self, "platform", "douyin"),
            live_url=self.state.stream_live_url,
        )

    def check_once(self) -> Dict[str, Any]:
        """Perform a single live status check."""
        check_lock = getattr(self, "_check_lock", None)
        if check_lock is None:
            return self._check_once_locked()
        with check_lock:
            return self._check_once_locked()

    def _raise_if_stopped(self) -> None:
        stop_event = getattr(self, "_stop_event", None)
        if stop_event is not None and stop_event.is_set():
            raise MonitorCheckCancelled("监控任务已停止")

    def _check_once_locked(self) -> Dict[str, Any]:
        """Run one check inside the per-worker lifecycle boundary."""
        self._raise_if_stopped()
        # Reset before I/O: exceptions and unknowns break consecutive confirmations.
        was_pending = getattr(self, "_pending_offline", False)
        self._pending_offline = False
        if getattr(self, "_uses_platform_adapter", False):
            result = self.client.check(self.target_url)
        else:
            result = self.client.check_live(target_url=self.target_url)
        self._raise_if_stopped()
        if result.get("indeterminate") or not isinstance(result.get("is_live"), bool):
            reason = result.get("error") or "所有检测方法均无法确认状态"
            error = LiveStatusUnknownError(f"直播状态暂时无法确认: {reason}")
            error.error_kind = result.get("error_kind", "unknown")
            error.cooldown = result.get("cooldown", 0)
            raise error

        # Update state
        is_live = result.get("is_live", False)
        if (not is_live and self.state.status == MonitorState.LIVE
                and getattr(self, "platform", "douyin") == "douyin" and not was_pending):
            self._pending_offline = True
            logger.info("检测到疑似下播，下一轮复核")
            return {**result, "pending_offline": True, "status": "confirming", "is_live": None}
        transition = self.state.transition(is_live, result)
        self._raise_if_stopped()

        # Handle transitions
        if transition == "went_live":
            self._handle_live_detected(result)
        elif transition == "still_live":
            # Still live — check if we should send repeat notification
            if self.state.should_notify_repeat():
                self._handle_repeat_notification(result)
        elif transition == "went_offline":
            self._handle_stream_end()

        # Always check daily intimacy reminder (23:57/58/59)
        self._check_daily_intimacy_reminder(result)

        return result

    def run(self) -> None:
        """Delegate the legacy single-worker API to ``MonitorService``."""
        service = MonitorService(
            [{
                "id": "legacy-single",
                "url": self.target_url,
                "label": self.state.streamer_nickname,
                "enabled": True,
                "platform": getattr(self, "platform", "douyin"),
            }],
            worker_factory=lambda _entry: self,
            check_interval=self.check_interval,
            max_concurrent_checks=1,
            startup_notify=self.config.get("startup_notify", False),
            enable_daily_intimacy_reminder=self.config.get(
                "enable_daily_intimacy_reminder", True
            ),
            service_notifier=self.notifier.clone(),
            enable_console_stop=True,
        )
        service.run()

    def stop(self) -> None:
        """Signal the monitor to stop."""
        self.running = False
        stop_event = getattr(self, "_stop_event", None)
        if stop_event is not None:
            stop_event.set()

    def stop_and_wait(self) -> None:
        """Stop this worker and wait for its current check to leave side effects."""
        self.stop()
        check_lock = getattr(self, "_check_lock", None)
        if check_lock is not None:
            with check_lock:
                pass
        self.close()

    def close(self) -> None:
        """Release this worker's HTTP resources after in-flight work ends."""
        close = getattr(self.client, "close", None)
        if callable(close):
            close()
        if isinstance(self.notifier, MultiChannelNotifier):
            self.notifier.close()

# ===== CLI Entry Point =====


def _load_streamer_entries(
    config_path: Path, config: Dict[str, Any]
) -> list[Dict[str, Any]]:
    """Compatibility wrapper for the public application assembly helper."""
    from douyin_monitor.application import load_streamer_entries

    return load_streamer_entries(config_path, config, load_monitor_state())


def _print_streamers(entries: list[Dict[str, Any]]) -> None:
    """Print the configured streamer list without exposing push secrets."""
    if not entries:
        print("尚未配置主播。")
        return
    print(f"已配置 {len(entries)} 个主播:")
    for entry in entries:
        status = "启用" if entry.get("enabled", True) else "停用"
        label = entry.get("label") or "未命名"
        print(f"  [{status}] [{platform_name(entry.get('platform', 'douyin'))}] {entry['id']}  {label}  {entry['url']}")


def _confirm_remove(entry: Dict[str, Any], assume_yes: bool) -> bool:
    """Require confirmation before deleting a configured streamer."""
    if assume_yes:
        return True
    stdin = getattr(sys, "stdin", None)
    if stdin is None or not hasattr(stdin, "isatty") or not stdin.isatty():
        raise ValueError("非交互环境删除主播时必须同时使用 --yes")
    label = entry.get("label") or entry["url"]
    try:
        answer = input(
            f"确认删除主播 {label} ({entry['id']})？[y/N]: "
        ).strip().lower()
    except (EOFError, KeyboardInterrupt) as exc:
        raise ValueError("无法读取确认输入，请同时使用 --yes") from exc
    return answer in {"y", "yes"}


def _handle_streamer_command(
    args: argparse.Namespace,
    config_path: Path,
    config: Dict[str, Any],
    entries: list[Dict[str, Any]],
) -> bool:
    """Handle one configuration-only CLI command and report completion."""
    if args.list_streamers:
        _print_streamers(entries)
        return True

    if args.add_streamer:
        entry = add_streamer(config, args.add_streamer, label=args.label or "")
        save_config_atomic(config_path, config)
        print(f"已添加主播: {entry['id']}  {entry['url']}")
        return True

    if args.remove_streamer:
        entry = next(
            (
                item
                for item in entries
                if item["id"] == args.remove_streamer.strip()
            ),
            None,
        )
        if entry is None:
            raise ValueError(f"未找到主播 ID: {args.remove_streamer}")
        if not _confirm_remove(entry, args.yes):
            print("已取消删除。")
            return True
        removed = remove_streamer(config, args.remove_streamer)
        save_config_atomic(config_path, config)
        print(f"已删除主播: {removed['id']}  {removed['url']}")
        return True

    if args.enable_streamer:
        entry = set_streamer_enabled(config, args.enable_streamer, True)
        save_config_atomic(config_path, config)
        print(f"已启用主播: {entry['id']}  {entry['url']}")
        return True

    if args.disable_streamer:
        entry = set_streamer_enabled(config, args.disable_streamer, False)
        save_config_atomic(config_path, config)
        print(f"已停用主播: {entry['id']}  {entry['url']}")
        return True

    return False


def _safe_print(value: str) -> None:
    """Print safely on legacy Windows consoles."""
    try:
        print(value)
    except UnicodeEncodeError:
        print(value.encode("ascii", errors="replace").decode("ascii"))


def _print_once_results(
    entries: list[Dict[str, Any]], results: Dict[str, Dict[str, Any]]
) -> None:
    """Print one detailed result block per successfully checked streamer."""
    by_id = {entry["id"]: entry for entry in entries}
    for streamer_id, result in results.items():
        entry = by_id.get(streamer_id, {})
        _safe_print("\n" + "=" * 48)
        _safe_print(f"主播 ID: {streamer_id}")
        _safe_print(f"  平台: {platform_name(entry.get('platform', 'douyin'))}")
        _safe_print(
            f"  博主: {result.get('nickname') or entry.get('label') or '未知'}"
        )
        _safe_print(
            f"  直播中: {'是 [LIVE]' if result.get('is_live') else '否 [OFFLINE]'}"
        )
        _safe_print(f"  房间 ID: {result.get('room_id', 'N/A')}")
        _safe_print(f"  标题: {result.get('title', 'N/A')}")
        _safe_print(f"  检测方法: {result.get('method', 'N/A')}")
        _safe_print(f"  观看链接: {result.get('live_url', '')}")
        _safe_print(f"  尝试方法: {result.get('methods_tried', 'N/A')}")
    if results:
        _safe_print("=" * 48)


def _diagnose_douyin(url: str, observe_minutes: int = 0) -> None:
    """Read-only diagnostics. Never load monitoring settings, disk cache or notifiers."""
    adapter = create_platform_client("douyin", debug=False)
    try:
        target = adapter.resolve(url)
        started = time.monotonic()
        deadline = started + observe_minutes * 60
        failures = 0
        while True:
            sample = time.monotonic()
            result = adapter.client.check_live(sec_uid=target["target_id"], diagnose=not observe_minutes)
            status = ("unknown" if result.get("indeterminate") or result.get("error")
                      else "live" if result["is_live"] else "offline")
            output = {"status": status, "sources": result["source_diagnostics"]}
            if observe_minutes:
                output.update(elapsed=round(sample - started, 2),
                              ms=round((time.monotonic() - sample) * 1000),
                              conflict=result.get("conflict", False))
            _safe_print(json.dumps(output))
            if not observe_minutes:
                break
            if sys.stdout:
                sys.stdout.flush()
            failures = failures + 1 if status == "unknown" else 0
            delay = retry_delay("douyin", result.get("error_kind", ""), failures, 10) if failures else 10
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(remaining, max(delay, result.get("cooldown", 0))))
            if time.monotonic() >= deadline:
                break
    except Exception as exc:
        _safe_print(json.dumps({"status": "unknown", "error": type(exc).__name__}))
        raise SystemExit(2) from None
    finally:
        adapter.close()


def main():
    setup_logging()
    from douyin_monitor.application import (
        create_monitor_service,
        create_notifier,
        load_streamer_entries,
    )
    from douyin_monitor.windows_integration import WindowsInstanceGuard

    parser = argparse.ArgumentParser(
        description="直播监听器 - 多平台开播监控与多渠道推送通知",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python monitor.py                    # 持续监控 (使用 config.json)
  python monitor.py --once             # 单次检测
  python monitor.py --config my.json   # 使用自定义配置
  python monitor.py --test             # 测试当前推送范围
  python monitor.py --test-channel ID  # 测试指定推送渠道
  python monitor.py --list-channels    # 查看推送渠道
  python monitor.py --list-streamers   # 查看主播列表
  python monitor.py --add-streamer URL # 添加主播
        """,
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"douyin-live-monitor v{APP_VERSION}",
    )
    parser.add_argument(
        "--config",
        type=str,
        default=str(DEFAULT_CONFIG),
        help=f"配置文件路径 (默认: {DEFAULT_CONFIG})",
    )
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument(
        "--once",
        action="store_true",
        help="对全部已启用主播执行一次检测后退出",
    )
    operation.add_argument(
        "--test",
        action="store_true",
        help="测试当前推送范围后退出",
    )
    operation.add_argument("--diagnose-douyin", metavar="URL", help="只读诊断抖音七路状态，不加载配置或推送")
    operation.add_argument("--test-channel", metavar="ID", help="测试指定推送渠道后退出")
    operation.add_argument("--list-channels", action="store_true", help="列出推送渠道和选用状态后退出")
    operation.add_argument(
        "--list-streamers",
        action="store_true",
        help="列出全部主播后退出",
    )
    operation.add_argument(
        "--add-streamer",
        metavar="URL",
        help="添加一个主播后退出",
    )
    operation.add_argument(
        "--remove-streamer",
        metavar="ID",
        help="按完整 ID 删除一个主播后退出",
    )
    operation.add_argument(
        "--enable-streamer",
        metavar="ID",
        help="按完整 ID 启用一个主播后退出",
    )
    operation.add_argument(
        "--disable-streamer",
        metavar="ID",
        help="按完整 ID 停用一个主播后退出",
    )
    parser.add_argument("--observe-minutes", type=int, metavar="N",
                        help="配合 --diagnose-douyin 限时观察日常双路检测（1 至 30 分钟）")
    parser.add_argument(
        "--label",
        help="配合 --add-streamer 保存显示名称",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="确认非交互式删除操作",
    )
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="详细日志输出",
    )
    parser.add_argument(
        "--debug", "-d",
        action="store_true",
        help="调试模式 - 保存原始API响应到 debug_dumps/ 目录",
    )
    parser.add_argument(
        "--quiet", "-q",
        action="store_true",
        help="静默模式 (仅错误输出)",
    )

    args = parser.parse_args()
    if args.label and not args.add_streamer:
        parser.error("--label 只能与 --add-streamer 一起使用")
    if args.yes and not args.remove_streamer:
        parser.error("--yes 只能与 --remove-streamer 一起使用")

    if args.observe_minutes is not None and (not args.diagnose_douyin or not 1 <= args.observe_minutes <= 30):
        parser.error("--observe-minutes 需配合 --diagnose-douyin，范围为 1 至 30 分钟")
    if args.diagnose_douyin is not None:
        return _diagnose_douyin(args.diagnose_douyin, args.observe_minutes or 0)

    # Reconfigure console level for --verbose / --quiet
    if args.verbose:
        for h in logging.getLogger().handlers:
            if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler):
                h.setLevel(logging.DEBUG)
    elif args.quiet:
        for h in logging.getLogger().handlers:
            if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler):
                h.setLevel(logging.ERROR)

    config_path = Path(args.config)
    non_monitor_operation = bool(
        args.test
        or args.test_channel
        or args.list_channels
        or args.list_streamers
        or args.add_streamer
        or args.remove_streamer
        or args.enable_streamer
        or args.disable_streamer
    )
    instance_guard = None
    if not non_monitor_operation:
        try:
            instance_guard = WindowsInstanceGuard.acquire_monitor()
        except OSError as exc:
            logger.error(f"无法创建单实例锁: {exc}")
            sys.exit(3)
        if instance_guard is None:
            logger.error("已有监控实例正在运行，请先停止现有实例")
            sys.exit(3)

    try:
        if args.test or args.test_channel or args.list_channels:
            try:
                config = load_config(config_path, persist_migration=False)
                push = normalize_push_config(config)
                if args.list_channels:
                    selected = set(push["selected_channel_ids"])
                    for channel in push["channels"]:
                        active = push["push_mode"] == "all" or channel["id"] in selected
                        print(f"{channel['id']}  {channel['name']}  {CHANNEL_TYPES[channel['type']]}  {'选用' if active else '未选用'}")
                    return
                if args.test_channel:
                    if not any(item["id"] == args.test_channel for item in push["channels"]):
                        raise ValueError("推送渠道 ID 不存在")
                    push.update(push_mode="selected", selected_channel_ids=[args.test_channel])
                notifier = create_notifier(push)
                try:
                    success = notifier.verify_connection()
                    logger.info("%s", notifier.last_report.summary)
                finally:
                    notifier.close()
                if not success:
                    sys.exit(1)
                return
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                logger.error("推送配置处理失败: %s", exc)
                sys.exit(2)
        try:
            config = load_config(config_path)
            entries = load_streamer_entries(
                config_path, config, load_monitor_state()
            )
            if _handle_streamer_command(args, config_path, config, entries):
                return
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            logger.error(f"配置处理失败: {exc}")
            _pause_if_frozen()
            sys.exit(2)

        if not has_push_targets(config):
            logger.warning("当前不发送推送；可在 GUI 的推送设置页或配置文件中设置接收渠道")

        if not entries:
            target_url = prompt_target_url()
            entry = add_streamer(config, target_url)
            save_config_atomic(config_path, config)
            entries = list(config["streamers"])
            print(f"已保存主播: {entry['id']}  {entry['url']}")

        active_entries = enabled_streamers(entries)
        if not active_entries:
            logger.error(
                "没有已启用的主播，请使用 --enable-streamer ID 启用任务"
            )
            _pause_if_frozen()
            sys.exit(1)

        try:
            service = create_monitor_service(
                config,
                active_entries,
                config_path=config_path,
                debug=args.debug,
                enable_console_stop=True,
            )
        except (TypeError, ValueError) as exc:
            logger.error(f"监控参数无效: {exc}")
            _pause_if_frozen()
            sys.exit(2)

        def signal_handler(sig, frame):
            logger.info("\n收到退出信号...")
            service.stop()

        signal.signal(signal.SIGINT, signal_handler)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, signal_handler)

        try:
            if args.once:
                logger.info("对全部已启用主播执行单次检测...")
                results = service.check_all_once()
                _print_once_results(active_entries, results)
                if len(results) != len(active_entries):
                    sys.exit(1)
            else:
                if not service.run():
                    sys.exit(1)
        except KeyboardInterrupt:
            service.stop()
            logger.info("用户中断")
        except Exception as e:
            service.stop()
            logger.error(f"程序异常: {e}", exc_info=True)
            _pause_if_frozen()
            sys.exit(1)
        finally:
            service.close()

        # Normal exit - pause for frozen exe so user can see output
        _pause_if_frozen()
    finally:
        if instance_guard is not None:
            instance_guard.close()


if __name__ == "__main__":
    main()
