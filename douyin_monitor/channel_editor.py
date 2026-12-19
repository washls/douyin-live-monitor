"""Tk channel form and credential fields. The owner persists validated drafts."""

from __future__ import annotations

import json
import tkinter as tk
import uuid
import webbrowser
from tkinter import messagebox, ttk
from typing import Any, Callable, Dict, Mapping, Optional

from .push_config import CHANNEL_FIELDS, CHANNEL_TYPES
from .serverchan import MIGRATION_URL, input_config, needs_legacy_uid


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

    def close() -> None:
        variables.clear()
        on_close()
        window.destroy()

    def build(form: ttk.Frame) -> None:
        form.grid_columnconfigure(1, weight=1)
        ttk.Label(form, text="渠道类型").grid(row=0, column=0, sticky="w", pady=px(7))
        type_combo = ttk.Combobox(form, values=tuple(CHANNEL_TYPES.values()), textvariable=type_var, state="readonly")
        type_combo.grid(row=0, column=1, sticky="ew", padx=px(10))
        ttk.Label(form, text="渠道名称").grid(row=1, column=0, sticky="w", pady=px(7))
        ttk.Entry(form, textvariable=name_var).grid(row=1, column=1, sticky="ew", padx=px(10))
        dynamic = ttk.Frame(form, style="Surface.TFrame")
        dynamic.grid(row=2, column=0, columnspan=2, sticky="ew")
        dynamic.grid_columnconfigure(1, weight=1)

        def render_fields(_event: Any = None) -> None:
            for child in dynamic.winfo_children():
                child.destroy()
            variables.clear()
            fields.clear()
            entries.clear()
            provider = next(key for key, label in CHANNEL_TYPES.items() if label == type_var.get())
            config = channel["config"] if channel and channel["type"] == provider else {}

            def add_field(row, field, value):
                key = field["key"]
                if field.get("kind") == "json":
                    value = json.dumps(value, ensure_ascii=False)
                variable = tk.StringVar(master=window, value=str(value))
                variables[key] = variable
                fields[key] = field
                label = ttk.Label(dynamic, text=field["label"])
                label.grid(row=row, column=0, sticky="w", pady=px(7))
                entry = ttk.Entry(dynamic, textvariable=variable, show="●" if field["secret"] and not reveal_var.get() else "")
                entry.grid(row=row, column=1, sticky="ew", padx=px(10), pady=px(7))
                entries[key] = entry
                return label

            if provider != "serverchan":
                for row, field in enumerate(CHANNEL_FIELDS[provider]):
                    add_field(row, field, config.get(field["key"], field["default"]))
                if provider in {"webhook", "bark", "ntfy"}:
                    address_key = "url" if provider == "webhook" else "server_url"
                    warning = ttk.Label(
                        dynamic, foreground=warning_color, wraplength=px(475),
                        text="HTTP 明文传输可能暴露凭据和消息内容，建议使用 HTTPS。",
                    )

                    def update_warning(*_args):
                        if variables[address_key].get().strip().lower().startswith("http://"):
                            warning.grid(row=len(fields), column=0, columnspan=2, sticky="w")
                        else:
                            warning.grid_remove()

                    variables[address_key].trace_add("write", update_warning)
                    update_warning()
                return

            _, key_field, uid_field = CHANNEL_FIELDS[provider]
            initial = config.get("push_url") or config.get("sendkey", "")
            add_field(0, {**key_field, "label": "SendKey 或链接"}, initial)
            uid_label = None

            def update_uid(*_args):
                nonlocal uid_label
                value = variables["sendkey"].get()
                if needs_legacy_uid(value):
                    if uid_label is None:
                        uid_label = add_field(1, uid_field, config.get("uid", "") if value == initial else "")
                elif uid_label is not None:
                    uid_label.destroy()
                    uid_label = None
                    entries.pop("uid").destroy()
                    variables.pop("uid")
                    fields.pop("uid")

            variables["sendkey"].trace_add("write", update_uid)
            update_uid()
            ttk.Label(
                dynamic, style="Muted.TLabel", wraplength=px(475), justify=tk.LEFT,
                text="Max 用户粘贴 scx- 开头的 SendKey 即可。\n旧版用户在 Max 开启接管后，可继续使用原密钥或完整推送链接。",
            ).grid(row=2, column=0, columnspan=2, sticky="w", pady=px(6))

            def open_migration():
                try:
                    if webbrowser.open_new_tab(MIGRATION_URL):
                        return
                except (OSError, webbrowser.Error):
                    pass
                messagebox.showinfo("旧版迁移", f"请在浏览器中打开 {MIGRATION_URL}", parent=window)

            ttk.Button(dynamic, text="打开官方迁移页面", command=open_migration).grid(
                row=3, column=0, columnspan=2, sticky="w", pady=px(4),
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
        ttk.Checkbutton(form, text="显示凭据", variable=reveal_var, command=reveal).grid(row=3, column=1, sticky="w", pady=px(8))
        buttons = ttk.Frame(form, style="Surface.TFrame")
        buttons.grid(row=4, column=0, columnspan=2, sticky="e", pady=px(10))
        ttk.Button(buttons, text="取消", style="Primary.TButton", width=10, command=close).grid(row=0, column=0, padx=px(8))
        ttk.Button(buttons, text="确定", style="Primary.TButton", width=10, command=save).grid(row=0, column=1)

    build_scrollable_form(window, build, padding=px(16))
    window.protocol("WM_DELETE_WINDOW", close)
    window.bind("<Escape>", lambda _event: close())
    window.grab_set()
    window.focus_set()
