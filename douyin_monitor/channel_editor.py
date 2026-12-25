"""Tk channel form and credential fields. The owner persists validated drafts."""

from __future__ import annotations

import json
import tkinter as tk
import uuid
import webbrowser
from tkinter import messagebox, ttk
from typing import Any, Callable, Dict, Mapping, Optional

from .gui_render import show_dialog
from .push_config import CHANNEL_FIELDS, CHANNEL_TYPES
from .serverchan import MIGRATION_URL, input_config, needs_legacy_uid
from .windows_frame import window_frame_size


def configure_channel_editor(
    window: tk.Toplevel,
    channel: Optional[Mapping[str, Any]],
    *,
    px: Callable[[int], int],
    build_scrollable_form: Callable[..., tk.Canvas],
    on_save: Callable[[Mapping[str, Any]], None],
    on_close: Callable[[], None],
    warning_color: str,
) -> None:
    variables: Dict[str, tk.StringVar] = {}
    fields: Dict[str, Mapping[str, Any]] = {}
    entries: Dict[str, ttk.Entry] = {}
    type_var = tk.StringVar(master=window, value=CHANNEL_TYPES[channel["type"]] if channel else CHANNEL_TYPES["serverchan"])
    name_var = tk.StringVar(master=window, value=channel["name"] if channel else "")
    reveal_var = tk.BooleanVar(master=window, value=False)
    owner = window.master
    frame_width, frame_height = window_frame_size(owner)
    available_width = max(1, owner.winfo_width() - frame_width)
    available_height = max(1, owner.winfo_height() - frame_height)
    max_height = min(px(500), available_height) if owner.winfo_viewable() else None

    if max_height:
        window.withdraw()

    def close() -> None:
        variables.clear()
        on_close()
        window.destroy()

    def build(form: ttk.Frame) -> None:
        form.grid_columnconfigure(0, weight=1)
        inputs = ttk.Frame(form, style="Surface.TFrame")
        inputs.grid(row=0, column=0, sticky="ew")
        inputs.grid_columnconfigure(1, weight=1)

        def place_input(row, caption, widget):
            label = ttk.Label(inputs, text=caption, width=-17)
            label.grid(row=row, column=0, sticky="w", padx=(0, px(18)))
            widget.grid(row=row, column=1, sticky="ew", pady=px(6))
            if widget.winfo_class() == "TEntry":
                widget.bind("<Return>", lambda _event: save())
            return label

        type_combo = ttk.Combobox(inputs, values=tuple(CHANNEL_TYPES.values()), textvariable=type_var, state="readonly")
        place_input(0, "渠道类型", type_combo)
        place_input(1, "渠道名称", ttk.Entry(inputs, textvariable=name_var))
        inputs.grid_rowconfigure(2, minsize=px(10))
        common = inputs.winfo_children()

        def render_fields(_event: Any = None) -> None:
            for child in inputs.winfo_children():
                if child not in common:
                    child.destroy()
            variables.clear()
            fields.clear()
            entries.clear()
            reveal_var.set(False)
            provider = next(key for key, label in CHANNEL_TYPES.items() if label == type_var.get())
            config = channel["config"] if channel and channel["type"] == provider else {}

            def add_field(row, field, value):
                key = field["key"]
                if field.get("kind") == "json":
                    value = json.dumps(value, ensure_ascii=False)
                variable = tk.StringVar(master=window, value=str(value))
                variables[key] = variable
                fields[key] = field
                entry = ttk.Entry(inputs, textvariable=variable, show="●" if field["secret"] and not reveal_var.get() else "")
                entries[key] = entry
                return place_input(row, field["label"], entry)

            if provider != "serverchan":
                for row, field in enumerate(CHANNEL_FIELDS[provider], start=3):
                    add_field(row, field, config.get(field["key"], field["default"]))
                if provider in {"webhook", "bark", "ntfy"}:
                    address_key = "url" if provider == "webhook" else "server_url"
                    warning = ttk.Label(
                        inputs, foreground=warning_color, wraplength=px(475),
                        text="HTTP 明文传输可能暴露凭据和消息，建议改用 HTTPS。",
                    )

                    def update_warning(*_args):
                        if variables[address_key].get().strip().lower().startswith("http://"):
                            warning.grid(row=3 + len(fields), column=0, columnspan=2, sticky="w", pady=px(6))
                        else:
                            warning.grid_remove()

                    variables[address_key].trace_add("write", update_warning)
                    update_warning()
                return

            _, key_field, uid_field = CHANNEL_FIELDS[provider]
            initial = config.get("push_url") or config.get("sendkey", "")
            add_field(3, {**key_field, "label": "SendKey 或链接"}, initial)
            uid_label = None

            def update_uid(*_args):
                nonlocal uid_label
                value = variables["sendkey"].get()
                if needs_legacy_uid(value):
                    if uid_label is None:
                        uid_label = add_field(4, uid_field, config.get("uid", "") if value == initial else "")
                elif uid_label is not None:
                    uid_label.destroy()
                    uid_label = None
                    entries.pop("uid").destroy()
                    variables.pop("uid")
                    fields.pop("uid")

            variables["sendkey"].trace_add("write", update_uid)
            update_uid()

            def open_migration():
                try:
                    if webbrowser.open_new_tab(MIGRATION_URL):
                        return
                except (OSError, webbrowser.Error):
                    pass
                messagebox.showinfo("旧版迁移", f"请在浏览器中打开 {MIGRATION_URL}", parent=window)

            help_row = ttk.Frame(inputs, style="Surface.TFrame")
            help_row.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(px(10), px(4)))
            help_row.grid_columnconfigure(0, weight=1)
            hint = ttk.Label(
                help_row, style="Muted.TLabel", wraplength=px(350), justify=tk.LEFT,
                text="Max 密钥以 scx- 开头。\n旧版用户请先在 Max 开启接管。",
            )
            hint.grid(row=0, column=0, sticky="ew", padx=(0, px(12)))
            hint.bind("<Configure>", lambda event: hint.configure(wraplength=event.width))
            ttk.Button(help_row, text="打开官方迁移页面", style="Action.TButton", command=open_migration).grid(
                row=0, column=1, sticky="e",
            )

        def reveal() -> None:
            for key, entry in entries.items():
                entry.configure(show="●" if fields[key]["secret"] and not reveal_var.get() else "")

        def save() -> None:
            try:
                provider = next(key for key, label in CHANNEL_TYPES.items() if label == type_var.get())
                config = {key: value.get() for key, value in variables.items()}
                if provider == "serverchan":
                    config = input_config(config["sendkey"], config.get("uid", ""))
                for key, field in fields.items():
                    if field.get("kind") == "json":
                        try:
                            config[key] = json.loads(config[key])
                        except (ValueError, TypeError):
                            raise ValueError("自定义请求头必须是 JSON 对象") from None
                on_save({
                    "id": channel["id"] if channel else uuid.uuid4().hex,
                    "name": name_var.get(), "type": provider, "config": config,
                })
            except ValueError as exc:
                messagebox.showerror("无法保存渠道", str(exc), parent=window)
                return
            close()

        type_combo.bind("<<ComboboxSelected>>", render_fields)
        render_fields()
        ttk.Separator(form).grid(row=1, column=0, sticky="ew", pady=(px(14), px(16)))
        footer = ttk.Frame(form, style="Surface.TFrame")
        footer.grid(row=2, column=0, sticky="ew")
        footer.grid_columnconfigure(0, weight=1)
        footer.grid_columnconfigure((1, 2), weight=0, uniform="action")
        ttk.Checkbutton(footer, text="显示凭据", variable=reveal_var, command=reveal).grid(row=0, column=0, sticky="w")
        ttk.Button(footer, text="取消", style="Action.TButton", width=7, command=close).grid(
            row=0, column=1, sticky="nsew", padx=(0, px(5)),
        )
        ttk.Button(footer, text="确定", style="Primary.TButton", width=7, command=save).grid(
            row=0, column=2, sticky="nsew", padx=(px(5), 0),
        )
        if max_height:
            # Let Tk size the dialog to each form until the user resizes it.
            form.bind("<Configure>", lambda e: form.master.configure(height=min(e.height, max_height)), add="+")
        type_combo.focus_set()

    canvas = build_scrollable_form(window, build, padding=px(22))
    if max_height:
        window.geometry("")
        canvas.configure(width=min(px(550), max(1, available_width - px(24))))
        window.minsize(min(px(440), available_width), min(px(200), max_height))
        window.update_idletasks()
        x = owner.winfo_rootx() + max(0, (available_width - window.winfo_reqwidth()) // 2)
        offset = (available_height - window.winfo_reqheight()) // 2
        y = owner.winfo_rooty() + max(0, min(offset, available_height - max_height))
        window.geometry(f"+{x}+{y}")
        show_dialog(window)
    window.protocol("WM_DELETE_WINDOW", close)
    window.bind("<Escape>", lambda _event: close())
    window.grab_set()
