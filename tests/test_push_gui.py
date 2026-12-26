"""Exercise push drafts, selection, and background lifecycle without network."""

from copy import deepcopy
import json
import threading
import tkinter as tk
from tkinter import font as tkfont
from unittest.mock import Mock

import pytest
import requests

import monitor
from douyin_monitor import gui_app, gui_render, windows_frame
from douyin_monitor.gui_app import MonitorGui
from douyin_monitor.push_channels import ChannelResult, DeliveryReport
from douyin_monitor.streamer_config import save_config_atomic


def channel(channel_id, token=None):
    return {
        "id": channel_id, "type": "pushplus", "name": f"测试 {channel_id}",
        "config": {"token": token or f"EXAMPLE_TOKEN_{channel_id}", "topic": ""},
    }


def test_icon_uses_the_supplied_tk_interpreter(tk_runtime, monkeypatch):
    other = Mock()
    other.tk.call.side_effect = AssertionError("global interpreter must not be used")
    monkeypatch.setattr(tk, "_default_root", other)
    instance = MonitorGui.__new__(MonitorGui)
    instance.root = tk_runtime
    image = instance._create_app_icon()
    assert image.tk is tk_runtime.tk
    other.tk.call.assert_not_called()


def test_form_variables_use_the_supplied_tk_interpreter(tk_runtime, monkeypatch):
    other = Mock()
    monkeypatch.setattr(tk, "_default_root", other)
    instance = MonitorGui.__new__(MonitorGui)
    instance.root = tk_runtime
    instance.config = {}
    instance._create_variables()
    variables = [value for value in vars(instance).values() if isinstance(value, tk.Variable)]
    assert len(variables) >= 19
    assert all(value._tk is tk_runtime.tk for value in variables)


@pytest.fixture
def app(tmp_path, monkeypatch, tk_window, request):
    root = tk_window
    work_size, scale = getattr(request, "param", ((1920, 1040), 1.0))
    root.tk.call("tk", "scaling", 96 / 72 * scale)
    monkeypatch.setattr(gui_app, "get_display_scale", lambda _root: scale)
    monkeypatch.setattr(gui_app, "get_work_area", lambda _root: (0, 0, *work_size))
    config = monitor._default_config()
    config.update(channels=[channel("a"), channel("b")], push_mode="selected", selected_channel_ids=["a"])
    path = tmp_path / "config.json"
    save_config_atomic(path, config)
    monkeypatch.setattr(monitor, "load_monitor_state", lambda: {})
    monkeypatch.setattr(gui_app, "load_streamer_entries", lambda _path, loaded, _legacy: list(loaded["streamers"]))
    monkeypatch.setattr(gui_app, "get_autostart_snapshot", lambda: None)
    monkeypatch.setattr(MonitorGui, "_start_tray", lambda _self: None)
    for name in ("showinfo", "showerror", "showwarning"):
        monkeypatch.setattr(gui_app.messagebox, name, Mock())
    monkeypatch.setattr(gui_app.messagebox, "askyesno", lambda *_args, **_kwargs: True)
    monkeypatch.setattr("requests.Session.request", Mock(side_effect=AssertionError("network forbidden")))
    instance = MonitorGui(root, path)
    try:
        yield instance
    finally:
        instance.shutdown_after_mainloop()


def test_channel_range_is_separate_from_highlight_and_all_preserves_selection(app):
    assert [app.notebook.tab(tab, "text") for tab in app.notebook.tabs()] == [
        "运行状态", "主播详情", "监控设置", "推送设置",
    ]
    app.push_tree.selection_set("b")
    assert app.push_tree.item("b", "image") == (str(app.push_selection_images[False]),)
    app.push_mode_var.set("all")
    app._refresh_push_channels()
    assert all(app.push_tree.item(item, "image") == (str(app.push_selection_images[True]),) for item in ("a", "b"))
    app._toggle_push_selection()
    assert app.push_selected_ids == ["a"]
    app.push_mode_var.set("selected")
    app._refresh_push_channels()
    assert app.push_tree.item("b", "image") == (str(app.push_selection_images[False]),)
    app._toggle_push_selection()
    assert app.push_selected_ids == ["a", "b"]
    assert "2 / 2" in app.push_count_var.get()


def test_channel_crud_retains_ids_and_new_channel_is_not_selected(app):
    app._upsert_push_channel(channel("c"))
    assert app.push_selected_ids == ["a"]
    assert app.push_tree.item("c", "image") == (str(app.push_selection_images[False]),)
    edited = channel("c")
    edited["name"] = "手机通知"
    app._upsert_push_channel(edited)
    assert [item["id"] for item in app.push_channels] == ["a", "b", "c"]
    assert app.push_tree.set("c", "name") == "手机通知"
    with pytest.raises(ValueError, match="目的地重复"):
        app._upsert_push_channel(channel("d", token="EXAMPLE_TOKEN_a"))
    assert len(app.push_channels) == 3
    app.push_tree.selection_set("a")
    app._delete_push_channel()
    assert app.push_selected_ids == []
    assert "0 / 2" in app.push_count_var.get()
    assert "当前不发送通知" in app.push_count_var.get()
    assert app._save_push_settings() is True
    assert json.loads(app.config_path.read_text(encoding="utf-8"))["selected_channel_ids"] == []


def test_mouse_checkbox_selects_the_clicked_row_and_toggles_only_self(app, monkeypatch):
    monkeypatch.setattr(app.push_tree, "identify_row", lambda _y: "b")
    monkeypatch.setattr(app.push_tree, "identify_column", lambda _x: "#0")
    event = Mock(x=1, y=1)
    assert app._on_push_click(event) == "break"
    assert app._highlighted_channel_id() == "b"
    assert app.push_selected_ids == ["a", "b"]
    app._set_running_ui(True)
    app._on_push_click(event)
    assert app.push_selected_ids == ["a", "b"]
    assert app.push_tree.bind("<space>")


def test_two_save_buttons_commit_only_their_own_draft(app, monkeypatch):
    original_channels = deepcopy(app.config["channels"])
    app._upsert_push_channel(channel("c"))
    app.check_interval_var.set("45")
    monkeypatch.setattr(gui_app, "get_autostart_snapshot", Mock(side_effect=AssertionError("registry forbidden")))
    monkeypatch.setattr(gui_app, "set_autostart_enabled", Mock(side_effect=AssertionError("registry forbidden")))
    assert app._save_settings(show_success=False, include_system=False) is True
    assert app.config["channels"] == original_channels
    assert app.config["check_interval"] == 45
    assert len(app.push_channels) == 3
    app.check_interval_var.set("invalid")
    assert app._save_push_settings() is True
    assert app.config["check_interval"] == 45
    assert len(app.config["channels"]) == 3
    assert app.check_interval_var.get() == "invalid"


def test_startup_validates_both_drafts_before_one_atomic_save(app, monkeypatch):
    original_config = deepcopy(app.config)
    original_bytes = app.config_path.read_bytes()
    save = Mock(wraps=save_config_atomic)
    monkeypatch.setattr(gui_app, "save_config_atomic", save)
    monkeypatch.setattr(gui_app, "get_autostart_snapshot", Mock(side_effect=AssertionError("registry forbidden")))
    monkeypatch.setattr(gui_app, "set_autostart_enabled", Mock(side_effect=AssertionError("registry forbidden")))
    app.check_interval_var.set("0")
    assert app._save_startup_drafts() is False
    app.check_interval_var.set("60")
    app.push_channels.append(channel("c", token="EXAMPLE_TOKEN_a"))
    assert app._save_startup_drafts() is False
    save.assert_not_called()
    assert app.config == original_config
    assert app.config_path.read_bytes() == original_bytes
    app.push_channels[-1] = channel("c")
    app.close_action_var.set("隐藏到任务栏托盘")
    assert app._save_startup_drafts() is True
    save.assert_called_once()
    assert app.config["check_interval"] == 60
    assert len(app.config["channels"]) == 3
    assert app.config["close_action"] == original_config["close_action"]


@pytest.mark.parametrize("single, expected", [(False, ["a"]), (True, ["b"])])
def test_push_test_uses_draft_and_queue_without_saving(app, monkeypatch, single, expected):
    before = app.config_path.read_bytes()
    app.check_interval_var.set("invalid")
    app.push_tree.selection_set("b")
    release = threading.Event()
    report = DeliveryReport("example_event", tuple(
        ChannelResult(item, f"测试 {item}", "pushplus", "accepted") for item in expected
    ))
    fake = Mock()
    fake.last_report = report
    fake.verify_connection.side_effect = lambda: release.wait(timeout=2)
    factory = Mock(return_value=fake)
    monkeypatch.setattr(gui_app, "create_notifier", factory)
    app._test_push(single=single)
    assert factory.call_args.args[0]["selected_channel_ids"] == expected
    assert app.testing_push is True
    assert app._start_monitoring() is False
    assert str(app.add_push_button.cget("state")) == tk.DISABLED
    assert str(app.start_button.cget("state")) == tk.DISABLED
    assert app.config_path.read_bytes() == before
    assert app.config["selected_channel_ids"] == ["a"]
    assert app._save_push_settings() is False
    release.set()
    app.push_test_thread.join(timeout=2)
    assert app.push_test_result_var.get().startswith("正在测试")
    event = app.event_queue.get_nowait()
    assert event["type"] == "push_test"
    app._handle_event(event)
    assert app.testing_push is False
    assert app.push_test_thread is None
    assert app.push_test_result_var.get() == report.summary
    assert app.push_tree.set(expected[0], "result") == "服务已接收"
    fake.close.assert_called_once_with()
    assert app.config_path.read_bytes() == before


def test_current_scope_zero_does_not_create_a_notifier(app, monkeypatch):
    app.push_selected_ids.clear()
    app._refresh_push_channels()
    factory = Mock(side_effect=AssertionError("empty scope must not submit"))
    monkeypatch.setattr(gui_app, "create_notifier", factory)
    app._test_push()
    factory.assert_not_called()
    assert str(app.test_push_button.cget("state")) == tk.DISABLED


def test_gui_fixture_blocks_top_level_post_and_session_get(app):
    with pytest.raises(AssertionError, match="network forbidden"):
        requests.post("https://example.invalid/push", json={"title": "example"})
    with requests.Session() as session:
        with pytest.raises(AssertionError, match="network forbidden"):
            session.get("https://example.invalid/status")


def test_notification_report_updates_table_while_editing_is_locked(app):
    app._set_running_ui(True)
    app._handle_event({
        "type": "notification", "delivery_report": {
            "summary": "已受理 1/2，结果未知 1",
            "results": [{"channel_id": "a", "status": "accepted"}, {"channel_id": "b", "status": "unknown"}],
        },
    })
    assert app.push_tree.set("a", "result") == "服务已接收"
    assert app.push_tree.set("b", "result") == "结果未知"
    assert str(app.add_push_button.cget("state")) == tk.DISABLED
    assert str(app.test_push_button.cget("state")) == tk.DISABLED
    assert app.global_detail_var.get() == "0 个任务运行，0 个直播中"


def test_exit_cancels_and_reclaims_test_worker(app, monkeypatch):
    release = threading.Event()
    report = DeliveryReport("example_event", (ChannelResult("a", "测试 a", "pushplus", "cancelled"),))
    fake = Mock()
    fake.last_report = report
    fake.verify_connection.side_effect = lambda: release.wait(timeout=2) and False
    fake.dispatcher.stop.side_effect = release.set
    monkeypatch.setattr(gui_app, "create_notifier", Mock(return_value=fake))
    app._test_push()
    thread = app.push_test_thread
    app._request_exit()
    assert app.push_test_cancel.is_set()
    thread.join(timeout=2)
    app._drain_events()
    assert not thread.is_alive()
    assert app.runtime_closed is True
    fake.close.assert_called_once_with()


def descendants(widget):
    return [child for item in widget.winfo_children() for child in [item, *descendants(item)]]


def test_serverchan_replaces_legacy_url_without_losing_selection(app, monkeypatch):
    app._upsert_push_channel({
        "id": "a", "type": "serverchan", "name": "测试手机",
        "config": {"push_url": "https://example.push.ft07.com/send/example-key.send"},
    })
    before = app.config_path.read_bytes()
    app._open_channel_editor(app.push_channels[0])
    window = app.channel_editor
    credential, = [widget for widget in descendants(window)
                   if isinstance(widget, gui_app.ttk.Entry) and widget.cget("show") == "●"]
    assert credential.get() == app.push_channels[0]["config"]["push_url"]
    buttons = {widget.cget("text"): widget for widget in descendants(window)
               if isinstance(widget, gui_app.ttk.Button)}
    opened = Mock(return_value=True)
    monkeypatch.setattr(gui_app.webbrowser, "open_new_tab", opened)
    buttons["打开官方迁移页面"].invoke()
    opened.assert_called_once_with("https://max.ft07.com/mo3")
    credential.delete(0, tk.END)
    credential.insert(0, "scx-123-bad")
    buttons["确定"].invoke()
    assert app.channel_editor is window and app.config_path.read_bytes() == before
    assert "scx-123-bad" not in gui_app.messagebox.showerror.call_args.args[1]
    key = "scx-123-" + "aB0" * 8
    credential.delete(0, tk.END)
    credential.insert(0, key)
    buttons["确定"].invoke()
    assert app.channel_editor is None
    assert app.push_channels[0] == {
        "id": "a", "type": "serverchan", "name": "测试手机",
        "config": {"sendkey": key, "push_url": "", "uid": ""},
    }
    assert app.push_selected_ids == ["a"]
    assert app.config_path.read_bytes() == before


def test_serverchan_only_opaque_legacy_keys_need_uid(app):
    app._open_channel_editor()
    window = app.channel_editor

    def entries():
        return [item for item in descendants(window) if item.winfo_class() == "TEntry"]

    _, credential = entries()
    credential.insert(0, "example-key")
    _, _, uid = entries()
    uid.insert(0, "example")
    save = next(widget for widget in descendants(window)
                if isinstance(widget, gui_app.ttk.Button) and widget.cget("text") == "确定")
    save.invoke()
    assert app.push_channels[-1]["config"] == {"push_url": "", "sendkey": "example-key", "uid": "example"}
    app._open_channel_editor(app.push_channels[-1])
    window = app.channel_editor
    _, credential, uid = entries()
    assert uid.get() == "example"
    credential.delete(0, tk.END)
    credential.insert(0, "sctp123texample")
    assert len(entries()) == 2
    next(widget for widget in descendants(window)
         if isinstance(widget, gui_app.ttk.Button) and widget.cget("text") == "取消").invoke()


def test_channel_editor_masks_credentials_and_changes_fields(app):
    app._open_channel_editor(app.push_channels[0])
    dialog = app.channel_editor
    children = descendants(dialog)
    combo = next(item for item in children if isinstance(item, gui_app.ttk.Combobox))
    masked = [item for item in children if isinstance(item, gui_app.ttk.Entry) and item.cget("show") == "●"]
    assert len(masked) == 1
    assert masked[0].get() == "EXAMPLE_TOKEN_a"
    combo.set("通用 Webhook")
    combo.event_generate("<<ComboboxSelected>>")
    children = descendants(dialog)
    labels = [item.cget("text") for item in children if isinstance(item, gui_app.ttk.Label)]
    assert "Webhook URL" in labels
    assert "请求头（JSON 对象）" in labels
    masked = [item for item in children if isinstance(item, gui_app.ttk.Entry) and item.cget("show") == "●"]
    assert len(masked) == 2
    reveal = next(item for item in children if isinstance(item, gui_app.ttk.Checkbutton))
    reveal.invoke()
    assert all(item.cget("show") == "" for item in masked)
    combo.set("PushPlus")
    combo.event_generate("<<ComboboxSelected>>")
    assert not reveal.instate(["selected"])
    token, = [item for item in descendants(dialog) if isinstance(item, gui_app.ttk.Entry) and item.cget("show") == "●"]
    assert token.get() == "EXAMPLE_TOKEN_a"
    cancel = next(item for item in children if isinstance(item, gui_app.ttk.Button) and item.cget("text") == "取消")
    cancel.invoke()
    assert app.channel_editor is None
    assert app.push_channels[0]["type"] == "pushplus"


def test_webhook_editor_rejects_bad_headers_without_persisting_draft(app):
    before = app.config_path.read_bytes()
    app._open_channel_editor()
    dialog = app.channel_editor
    combo = next(item for item in descendants(dialog) if isinstance(item, gui_app.ttk.Combobox))
    combo.set("通用 Webhook")
    combo.event_generate("<<ComboboxSelected>>")
    masked = [item for item in descendants(dialog) if isinstance(item, gui_app.ttk.Entry) and item.cget("show") == "●"]
    masked[0].insert(0, "https://example.invalid/push")
    masked[1].delete(0, tk.END)
    masked[1].insert(0, "EXAMPLE_INVALID_JSON_SECRET")
    save = next(item for item in descendants(dialog) if isinstance(item, gui_app.ttk.Button) and item.cget("text") == "确定")
    save.invoke()
    error = gui_app.messagebox.showerror.call_args.args[1]
    assert error == "自定义请求头必须是 JSON 对象"
    assert "EXAMPLE_INVALID_JSON_SECRET" not in error
    assert app.channel_editor is dialog
    assert len(app.push_channels) == 2
    assert app.config_path.read_bytes() == before
    masked[1].delete(0, tk.END)
    masked[1].insert(0, '{"Authorization":"EXAMPLE_WEBHOOK_TOKEN"}')
    save.invoke()
    assert app.channel_editor is None
    assert len(app.push_channels) == 3
    assert app.push_channels[-1]["type"] == "webhook"
    assert app.config_path.read_bytes() == before


def assert_control_in_viewport(root, canvas, control):
    control.event_generate("<FocusIn>")
    root.update()
    top = canvas.winfo_rooty()
    bottom = top + canvas.winfo_height()
    assert control.winfo_rooty() >= top
    assert control.winfo_rooty() + control.winfo_height() <= bottom
    assert canvas.cget("yscrollcommand")


@pytest.mark.parametrize("app", [
    ((1920, 1040), 1.0), ((1366, 728), 1.25),
    ((1920, 1040), 1.5), ((1366, 728), 2.0),
], indirect=True)
def test_push_page_and_each_editor_fields_stay_reachable_when_scaled(app):
    root = app.root
    app.show_window()
    root.deiconify()
    app.notebook.select(3)
    root.update()
    assert root.winfo_width() <= app.work_area[2]
    assert root.winfo_height() <= app.work_area[3]
    for control in (
        *app.push_mode_buttons, app.add_push_button,
        app.test_push_button, app.save_push_button,
    ):
        assert_control_in_viewport(root, app.push_canvas, control)
    for provider in gui_app.CHANNEL_TYPES.values():
        app._open_channel_editor()
        window = app.channel_editor
        combo = next(item for item in descendants(window) if isinstance(item, gui_app.ttk.Combobox))
        combo.set(provider)
        combo.event_generate("<<ComboboxSelected>>")
        root.update()
        canvas = next(item for item in descendants(window) if isinstance(item, tk.Canvas))
        for entry in (item for item in descendants(window) if isinstance(item, gui_app.ttk.Entry)):
            assert_control_in_viewport(root, canvas, entry)
        save = next(item for item in descendants(window) if isinstance(item, gui_app.ttk.Button) and item.cget("text") == "确定")
        assert_control_in_viewport(root, canvas, save)
        cancel = next(item for item in descendants(window) if isinstance(item, gui_app.ttk.Button) and item.cget("text") == "取消")
        cancel.invoke()


@pytest.mark.parametrize("app", [
    ((1920, 1040), 1.0), ((1366, 728), 1.25), ((1366, 728), 2.0),
], indirect=True)
@pytest.mark.parametrize("editing", [False, True], ids=["new", "edit"])
def test_channel_dialog_actions_have_equal_rendered_size(app, editing):
    app.show_window()
    app.root.deiconify()
    app.root.update()
    app._open_channel_editor(app.push_channels[0] if editing else None)
    app.root.update()
    actions = {
        item.cget("text"): item for item in descendants(app.channel_editor)
        if isinstance(item, gui_app.ttk.Button)
    }
    cancel, confirm = actions["取消"], actions["确定"]
    assert cancel.winfo_width() > 1 and cancel.winfo_height() > 1
    assert (cancel.winfo_width(), cancel.winfo_height()) == (
        confirm.winfo_width(), confirm.winfo_height()
    )


@pytest.mark.parametrize("app", [
    ((1920, 1040), 1.0), ((1366, 728), 1.25), ((1366, 728), 2.0),
], indirect=True)
def test_channel_checkbox_has_visible_square_and_clickable_column_when_scaled(app):
    app.show_window()
    app.root.deiconify()
    app.notebook.select(3)
    app.root.update()
    for selected, image in app.push_selection_images.items():
        size = image.width()
        assert size == image.height() == app._px(16)
        assert image.tk is app.root.tk
        border = image.get(0, 0)
        assert all(image.get(x, y) == border for x, y in (
            (size - 1, 0), (0, size - 1), (size - 1, size - 1),
        ))
        assert not image.transparency_get(0, 0)
        if not selected:
            assert image.get(size // 2, size // 2) != border
    x, y, width, height = app.push_tree.bbox("b", "#0")
    assert width >= app.push_selection_images[False].width()
    app.add_push_button.focus_force()
    app.root.update()
    app.push_tree.event_generate("<Button-1>", x=x + width // 2, y=y + height // 2)
    app.root.update()
    assert app.root.focus_get() is app.push_tree
    assert app._highlighted_channel_id() == "b"
    assert app.push_selected_ids == ["a", "b"]
    assert app.push_tree.item("b", "image") == (str(app.push_selection_images[True]),)
    app.push_tree.event_generate("<KeyPress-space>")
    app.root.update()
    assert app.push_selected_ids == ["a"]


def show_overflowing_push_form(app):
    for index in range(8):
        app._upsert_push_channel(channel(f"routing_{index}"))
    app.show_window()
    app.root.deiconify()
    app.notebook.select(3)
    app.root.update()
    assert app.push_canvas.bbox("all")[3] > app.push_canvas.winfo_height()
    assert app.push_tree.yview()[1] < 1
    # Compact columns fit by default. Exercise genuine overflow after a resize.
    width = app.push_tree.winfo_width()
    app.push_tree.column("name", width=width, minwidth=width)
    app.root.update()
    assert app.push_tree.xview()[1] < 1
    return app.push_canvas, app.push_tree


@pytest.mark.parametrize("app", [((1366, 728), 2.0)], indirect=True)
@pytest.mark.parametrize("delta", [-120, 120], ids=["down", "up"])
@pytest.mark.parametrize("target", ["canvas", "label", "button"])
def test_wheel_on_push_form_scrolls_only_the_form(app, delta, target):
    canvas, tree = show_overflowing_push_form(app)
    canvas.yview_moveto(0.2)
    outer_before, inner_before = canvas.yview(), tree.yview()
    inner = canvas.nametowidget(canvas.itemcget(canvas.find_all()[0], "window"))
    widget = {
        "canvas": canvas,
        "label": inner.winfo_children()[0],
        "button": app.save_push_button,
    }[target]
    widget.event_generate("<MouseWheel>", delta=delta, x=2, y=2)
    app.root.update()
    assert (canvas.yview()[0] - outer_before[0]) * delta < 0
    assert tree.yview() == inner_before


@pytest.mark.parametrize("app", [((1366, 728), 2.0)], indirect=True)
@pytest.mark.parametrize("outer_position", [0, 0.2, 1], ids=["outer-top", "outer-middle", "outer-bottom"])
@pytest.mark.parametrize("inner_position", [0, 0.2, 1], ids=["inner-top", "inner-middle", "inner-bottom"])
@pytest.mark.parametrize("delta", [-120, 120], ids=["down", "up"])
def test_wheel_over_channel_table_scrolls_only_channel_rows(app, outer_position, inner_position, delta):
    canvas, tree = show_overflowing_push_form(app)
    canvas.yview_moveto(outer_position)
    tree.yview_moveto(inner_position)
    outer_before, inner_before = canvas.yview(), tree.yview()
    tree.event_generate("<MouseWheel>", delta=delta, x=20, y=20)
    app.root.update()
    assert canvas.yview() == outer_before
    if delta < 0 and inner_before[1] < 1:
        assert tree.yview()[0] > inner_before[0]
    elif delta > 0 and inner_before[0] > 0:
        assert tree.yview()[0] < inner_before[0]
    else:
        assert tree.yview() == inner_before


@pytest.mark.parametrize("app", [((1366, 728), 2.0)], indirect=True)
@pytest.mark.parametrize("delta", [-120, 120], ids=["down", "up"])
def test_wheel_over_short_channel_table_keeps_form_still(app, delta):
    app.show_window()
    app.notebook.select(3)
    app.root.update()
    canvas, tree = app.push_canvas, app.push_tree
    assert tree.yview() == (0, 1)
    canvas.yview_moveto(0.2)
    outer_before, inner_before = canvas.yview(), tree.yview()
    tree.event_generate("<MouseWheel>", delta=delta, x=20, y=20)
    app.root.update()
    assert canvas.yview() == outer_before
    assert tree.yview() == inner_before


@pytest.mark.parametrize("app", [((1366, 728), 2.0)], indirect=True)
@pytest.mark.parametrize("orientation", ["vertical", "horizontal"])
@pytest.mark.parametrize("position", [0, 0.2, 1], ids=["start", "middle", "end"])
@pytest.mark.parametrize("delta", [-120, 120], ids=["down", "up"])
def test_wheel_over_channel_scrollbar_keeps_form_still(app, orientation, position, delta):
    canvas, tree = show_overflowing_push_form(app)
    canvas.yview_moveto(0.2)
    tree.yview_moveto(position)
    tree.xview_moveto(position)
    view = tree.yview if orientation == "vertical" else tree.xview
    outer_before, inner_before = canvas.yview(), view()
    scrollbar = next(
        child for child in tree.master.winfo_children()
        if child.winfo_class() == "TScrollbar" and str(child.cget("orient")) == orientation
    )
    scrollbar.event_generate(
        "<MouseWheel>", delta=delta, state=1 if orientation == "horizontal" else 0, x=2, y=2,
    )
    app.root.update()
    assert canvas.yview() == outer_before
    if delta < 0 and inner_before[1] < 1:
        assert view()[0] > inner_before[0]
    elif delta > 0 and inner_before[0] > 0:
        assert view()[0] < inner_before[0]
    else:
        assert view() == inner_before


@pytest.mark.parametrize("app", [((1366, 728), 2.0)], indirect=True)
def test_shift_wheel_scrolls_channel_columns_without_moving_outer_form(app):
    canvas, tree = show_overflowing_push_form(app)
    canvas.yview_moveto(0)
    tree.xview_moveto(0)
    assert tree.xview()[1] < 1
    outer_before, x_before = canvas.yview(), tree.xview()
    tree.event_generate("<MouseWheel>", delta=-120, state=1, x=20, y=20)
    app.root.update()
    assert canvas.yview() == outer_before
    assert tree.xview()[0] > x_before[0]


def widget_font(root, widget):
    try:
        description = widget.cget("font")
    except tk.TclError:
        description = ""
    if not description:
        style = widget.cget("style") or widget.winfo_class()
        description = gui_app.ttk.Style(root).lookup(style, "font")
    return tkfont.Font(root=root, font=description)


@pytest.mark.parametrize("app", [
    ((1920, 1040), 1.0), ((1366, 728), 1.25),
    ((1920, 1040), 1.5), ((1366, 728), 2.0),
], indirect=True)
def test_body_fonts_stay_ten_points_for_widgets_tables_and_system_fonts(app):
    style = gui_app.ttk.Style(app.root)
    default_font = tkfont.Font(root=app.root, name="TkDefaultFont", exists=True)
    family = default_font.actual("family")
    for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont"):
        actual = tkfont.Font(root=app.root, name=name, exists=True).actual()
        assert actual["family"] == family
        assert actual["size"] == 10
    for widget in (
        app.label_entry, app.url_entry, app.close_action_combo,
        app.start_button, app.add_push_button, app.notify_end_check,
        app.streamer_tree, app.status_tree, app.push_tree,
    ):
        actual = widget_font(app.root, widget).actual()
        assert actual["family"] == family
        assert actual["size"] == 10
    for name in ("Subtitle.TLabel", "Muted.TLabel", "TNotebook.Tab"):
        actual = tkfont.Font(root=app.root, font=style.lookup(name, "font")).actual()
        assert actual["family"] == family
        assert actual["size"] == 10
    table_font = widget_font(app.root, app.push_tree)
    rowheight = int(style.lookup("Treeview", "rowheight"))
    assert rowheight >= table_font.metrics("linespace") + app._px(12)


@pytest.mark.parametrize("app", [
    ((1920, 1040), 1.0), ((1366, 728), 1.25),
    ((1920, 1040), 1.5), ((1366, 728), 2.0),
], indirect=True)
def test_label_style_hierarchy_and_project_link_use_the_chosen_font(app):
    family = tkfont.Font(root=app.root, name="TkDefaultFont", exists=True).actual("family")
    for style, size in (
        ("Title.TLabel", 16 if app.compact_layout else 18),
        ("Section.TLabel", 11),
    ):
        labels = [item for item in descendants(app.root)
                  if isinstance(item, gui_app.ttk.Label) and item.cget("style") == style]
        assert labels
        for label in labels:
            actual = widget_font(app.root, label).actual()
            assert actual["family"] == family
            assert actual["size"] == size
            assert actual["weight"] == "bold"
    header = tkfont.Font(root=app.root, font=gui_app.ttk.Style(app.root).lookup("Treeview.Heading", "font"))
    assert header.actual("family") == family
    assert header.actual("size") == 11
    assert header.actual("weight") == "bold"
    link = widget_font(app.root, app.project_link)
    assert link.actual("family") == family
    assert link.actual("size") == 10
    assert link.actual("underline") == 1


def test_streamer_log_uses_ten_point_gui_body_font(app):
    app.entries.append({
        "id": "font_log_example", "platform": "douyin", "label": "日志字体测试",
        "url": "https://www.douyin.com/user/example-font", "enabled": False,
    })
    app._show_streamer_log("font_log_example")
    text = app.streamer_log_windows["font_log_example"]["text"]
    actual = widget_font(app.root, text).actual()
    default_font = tkfont.Font(root=app.root, name="TkDefaultFont", exists=True)
    assert actual["family"] == default_font.actual("family")
    assert actual["size"] == 10


@pytest.mark.parametrize("app", [
    ((1920, 1040), 1.0), ((1366, 728), 1.25),
    ((1920, 1040), 1.5), ((1366, 728), 2.0),
], indirect=True)
def test_ten_point_dialog_controls_keep_equal_buttons_and_scroll_access(app):
    app.show_window()
    app.root.deiconify()
    app.notebook.select(3)
    app.root.update()
    assert_control_in_viewport(app.root, app.push_canvas, app.save_push_button)
    app._open_channel_editor(app.push_channels[0])
    app.root.update()
    dialog = app.channel_editor
    children = descendants(dialog)
    canvas = next(item for item in children if isinstance(item, tk.Canvas))
    actions = {item.cget("text"): item for item in children if isinstance(item, gui_app.ttk.Button)}
    cancel, confirm = actions["取消"], actions["确定"]
    assert (cancel.winfo_width(), cancel.winfo_height()) == (confirm.winfo_width(), confirm.winfo_height())
    for entry in (item for item in children if isinstance(item, gui_app.ttk.Entry)):
        assert widget_font(app.root, entry).actual("size") == 10
        assert_control_in_viewport(app.root, canvas, entry)
    assert widget_font(app.root, confirm).actual("size") == 10
    assert_control_in_viewport(app.root, canvas, confirm)


@pytest.mark.parametrize("app", [
    ((1366, 728), 1.25), ((1366, 728), 2.0),
], indirect=True)
def test_compact_platform_column_has_room_for_the_experimental_label(app):
    app.entries.append({
        "id": "font_width_example", "platform": "kuaishou", "label": "字体宽度测试",
        "url": "https://live.kuaishou.com/u/example-width", "enabled": True,
    })
    app._refresh_streamer_views()
    app.show_window()
    app.root.deiconify()
    app.notebook.select(1)
    app.root.update()
    text = app.streamer_tree.set("font_width_example", "platform")
    assert text == "快手（实验）"
    body_font = widget_font(app.root, app.streamer_tree)
    required = body_font.measure(text) + app._px(12)
    assert int(app.streamer_tree.column("platform", "width")) >= required
    assert app.streamer_tree.cget("xscrollcommand")


@pytest.mark.parametrize("action", ["start", "push", "settings", "add"])
def test_stale_config_cannot_overwrite_external_edit(app, action):
    updated = deepcopy(app.config)
    updated["streamers"] = [{"id": "external", "url": "https://www.douyin.com/user/sample",
                              "enabled": False, "label": "sample", "platform": "douyin"}]
    save_config_atomic(app.config_path, updated)
    if action == "start":
        assert not app._save_startup_drafts()
    elif action == "push":
        assert not app._save_push_settings()
    elif action == "settings":
        assert not app._save_settings(include_system=False)
    else:
        app.streamer_url_var.set("https://www.douyin.com/user/new")
        app._save_streamer()
    gui_app.messagebox.showerror.assert_called_once()
    assert json.loads(app.config_path.read_text(encoding="utf-8")) == updated


@pytest.mark.parametrize("action", ["add", "edit", "remove"])
def test_failed_streamer_change_cannot_leak_into_next_save(app, monkeypatch, action):
    entry = gui_app.add_streamer(app.config, "https://www.douyin.com/user/old", "old")
    save_config_atomic(app.config_path, app.config)
    before = deepcopy(app.config["streamers"])
    app.entries = list(app.config["streamers"])
    app.selected_streamer_id = "" if action == "add" else entry["id"]
    app.streamer_url_var.set("https://www.douyin.com/user/new")
    with monkeypatch.context() as patcher:
        save = Mock(side_effect=PermissionError("busy"))
        patcher.setattr(gui_app, "save_config_atomic", save)
        if action == "remove":
            app._remove_selected_streamer()
        else:
            app._save_streamer()
        save.assert_called_once()
    assert app._save_push_settings()
    assert app.config["streamers"] == before == app.entries
    assert json.loads(app.config_path.read_text(encoding="utf-8"))["streamers"] == before


def test_channel_editor_warns_on_http_without_echoing_secrets(app):
    app._open_channel_editor()
    dialog = app.channel_editor
    combo = next(item for item in descendants(dialog) if isinstance(item, gui_app.ttk.Combobox))
    combo.set("通用 Webhook")
    combo.event_generate("<<ComboboxSelected>>")
    url = next(item for item in descendants(dialog)
               if isinstance(item, gui_app.ttk.Entry) and item.cget("show") == "●")

    def labels():
        return " ".join(str(item.cget("text")) for item in descendants(dialog)
                        if isinstance(item, gui_app.ttk.Label) and item.winfo_manager())

    url.insert(0, "http://example.invalid/PRIVATE")
    assert "HTTP 明文" in labels() and "PRIVATE" not in labels()
    url.insert(4, "s")
    assert "HTTP 明文" not in labels()


def test_icon_reads_png_without_tk_file_lookup(tk_runtime, monkeypatch):
    real = tk.PhotoImage

    def from_memory(**options):
        assert "file" not in options
        return real(**options)

    monkeypatch.setattr(tk, "PhotoImage", from_memory)
    instance = MonitorGui.__new__(MonitorGui)
    instance.root = tk_runtime
    icon = instance._create_app_icon()
    assert icon.tk is tk_runtime.tk and icon.width() > 1


@pytest.mark.parametrize("exc", [tk.TclError("decoder unavailable"), FileNotFoundError()])
def test_icon_failure_allows_window_setup(app, monkeypatch, exc):
    monkeypatch.setattr(app, "_create_app_icon", Mock(side_effect=exc))
    app._configure_window()
    assert app.root.winfo_exists()
    assert app._app_icon is None


def test_channel_double_click_only_edits_the_clicked_data_cell(app, monkeypatch):
    edit = Mock()
    monkeypatch.setattr(app, "_open_channel_editor", edit)
    app.show_window()
    app.root.deiconify()
    app.notebook.select(3)
    app.root.update()
    tree = app.push_tree
    tree.selection_set("a")
    x, y, width, height = tree.bbox("b", "name")
    x += width // 2
    y += height // 2
    for point in ((x, 2), (x, tree.winfo_height() - 3), (10, y)):
        app._on_push_double_click(Mock(x=point[0], y=point[1]))
    edit.assert_not_called()
    app._on_push_double_click(Mock(x=x, y=y))
    edit.assert_called_once_with(app.push_channels[1])
    assert tree.selection() == ("b",)
    assert app.push_selected_ids == ["a"]
    app._set_running_ui(True)
    app._on_push_double_click(Mock(x=x, y=y))
    assert edit.call_count == 1


def test_changed_channel_draft_invalidates_feedback_without_erasing_other_results(app):
    app._display_push_report({
        "summary": "上次测试完成",
        "results": [{"channel_id": key, "status": "accepted"} for key in ("a", "b")],
    })
    app.push_tree.selection_set("b")
    app._toggle_push_selection()
    assert "上次测试完成" not in app.push_test_result_var.get()
    assert app._save_push_settings()
    app.push_mode_buttons[0].invoke()
    assert "已保存" not in app.push_test_result_var.get()
    app._upsert_push_channel(channel("b", token="EXAMPLE_CHANGED"))
    assert app.push_tree.set("a", "result") == "服务已接收"
    assert app.push_tree.set("b", "result") == "尚未测试"
    assert app._save_push_settings()
    app._delete_push_channel()
    assert "已保存" not in app.push_test_result_var.get()


def test_push_table_and_actions_fit_default_window_and_reveal_added_channel(app):
    app.show_window()
    app.root.geometry("1080x700")
    app.root.deiconify()
    app.notebook.select(3)
    for index in range(4):
        app._upsert_push_channel(channel(f"added_{index}"))
    app.root.update()
    assert app.push_tree.yview() == (0, 1)
    assert app.push_tree.xview() == (0, 1)
    assert app.push_canvas.yview() == (0, 1)
    for control in (app.add_push_button, app.edit_push_button, app.delete_push_button,
                    app.test_selected_push_button, app.test_push_button, app.save_push_button):
        assert control.winfo_ismapped()
        assert control.winfo_rootx() + control.winfo_width() <= (
            app.push_canvas.winfo_rootx() + app.push_canvas.winfo_width()
        )
    app._upsert_push_channel(channel("newest"))
    app.root.update()
    assert app.push_tree.bbox("newest")
    assert app.push_tree.focus() == "newest"
    assert app._highlighted_channel_id() == "newest"
    assert app.push_selected_ids == ["a"]


@pytest.mark.parametrize("app", [((1366, 728), 2.0)], indirect=True)
def test_empty_push_table_keeps_add_visible_and_restores_channel_actions(app):
    app.show_window()
    app.root.deiconify()
    app.notebook.select(3)
    app.root.update()
    for key in ("a", "b"):
        app.push_tree.selection_set(key)
        app._delete_push_channel()
    app.root.update()
    assert app.push_empty.winfo_ismapped()
    assert app.add_push_button.winfo_rooty() + app.add_push_button.winfo_height() <= (
        app.push_canvas.winfo_rooty() + app.push_canvas.winfo_height()
    )
    assert not app.delete_push_button.winfo_ismapped()
    app._upsert_push_channel(channel("replacement"))
    app.root.update()
    assert not app.push_empty.winfo_ismapped()
    assert app.delete_push_button.winfo_ismapped()
    assert app.test_selected_push_button.instate(["!disabled"])
    assert app.test_push_button.instate(["disabled"])


def populate_overview(app):
    app.entries = [
        {"id": "studio", "label": "南风", "url": "https://www.douyin.com/user/demo", "platform": "douyin"},
        {"id": "radio", "label": "电台", "url": "https://www.huya.com/sample", "platform": "huya"},
    ]
    app.runtime_by_id = {
        "studio": {"id": "studio", "status": "live", "title": "公园\n散步",
                   "notification_status": "已接收", "method": "room_page"},
        "radio": {"id": "radio", "status": "retrying", "last_error": "网络超时", "next_retry": "10:15"},
    }
    app._refresh_streamer_views()
    app.root.update()


def test_overview_displays_source_health_only_for_the_current_streamer(app):
    populate_overview(app)
    health = ("双路错峰 · 直链已核验", "直播间  正常 · 95 ms", "资料接口  正常 · 145 ms", "下次检测  12:45:30")
    app.runtime_by_id["studio"]["source_health"] = health
    app._refresh_runtime_row("studio")
    app.root.update()
    assert app.overview.health.cget("text") == "\n".join(health)
    assert app.overview.health.winfo_manager()
    app.overview.filters["attention"].invoke()
    app.root.update()
    assert not app.overview.health.winfo_manager()


def test_overview_tracks_selection_and_filters_without_mixing_logs(app):
    populate_overview(app)
    view = app.overview
    for second in range(7):
        app._append_streamer_log("studio", f"09:32:0{second} [INFO] 检测 {second}")
    app._append_streamer_log("radio", "10:10:00 [WARNING] 未能连接")
    app.root.update()
    assert view.current == "studio"
    assert view.facts[0].cget("text") == "公园 散步"
    assert view.facts[1].cget("text") == "直播间页面"
    assert view.facts[2].cget("text") == "已接收"
    assert [label.cget("text") for _, label in view.activity] == [f"检测 {i}" for i in range(6, 1, -1)]
    view.filters["attention"].invoke()
    app.root.update()
    assert view.tree.get_children() == ("radio",)
    assert view.current == app.selected_streamer_id == "radio"
    assert "下次重试 10:15" in view.facts[1].cget("text")
    assert view.activity[0][1].cget("text") == "未能连接"
    assert not view.activity[1][1].winfo_manager()
    view.query.set("抖音")
    app.root.update()
    assert not view.tree.get_children() and not view.tree.selection()
    assert not view.panel.winfo_manager()
    view.empty_action.invoke()
    app.root.update()
    assert view.tree.selection() == ("studio",)
    view.query.set("电台")
    app.root.update()
    assert view.current == "radio"
    app._refresh_streamer_views()
    app.root.update()
    assert view.tree.get_children() == ("radio",)
    view.clear_filter()
    app.root.update()
    assert view.tree.selection() == ("radio",)
    assert view.tree.get_children() == ("studio", "radio")


def test_empty_and_new_streamer_do_not_leave_stale_selection(app):
    view = app.overview
    assert view.empty_action.cget("text") == "新增主播"
    assert app.remove_button.instate(["disabled"])
    populate_overview(app)
    app._new_streamer()
    app.root.update()
    assert not app.status_tree.selection() and not app.streamer_tree.selection()
    assert not app.selected_streamer_id
    assert app.remove_button.instate(["disabled"])
    assert app.overview.log.instate(["disabled"])
    assert app.notebook.index("current") == 1


def test_monitoring_without_live_stream_and_repeated_tray_commands(app):
    populate_overview(app)
    app.service = Mock()
    app.service_thread = Mock()
    app.service_thread.is_alive.return_value = True
    app.service.snapshot.return_value = [{"id": "studio", "status": "offline"}]
    app._set_running_ui(True)
    app._handle_event({"type": "tray_start"})
    app.service.stop.assert_not_called()
    app._handle_event({"type": "status", "streamer_id": "studio"})
    assert app.global_status_var.get() == "监控中"
    assert app.global_detail_var.get() == "1 个任务运行，0 个直播中"
    assert not app.overview.new.winfo_manager()
    app._handle_event({"type": "tray_stop"})
    app._handle_event({"type": "tray_stop"})
    app._handle_event({"type": "status", "streamer_id": "studio"})
    app.service.stop.assert_called_once_with()
    assert app.global_status_var.get() == "停止中"
    assert app.stop_selected_button.instate(["disabled"])
    app._handle_event({"type": "service_finished", "success": True})
    assert app.global_status_var.get() == "已停止"


def click_notebook_tab(app, index):
    notebook = app.notebook
    y = app._px(12)
    x = next(
        x for x in range(0, notebook.winfo_width(), app._px(4))
        if notebook.identify(x, y) and notebook.index(f"@{x},{y}") == index
    )
    notebook.event_generate("<ButtonPress-1>", x=x, y=y)
    notebook.event_generate("<ButtonRelease-1>", x=x, y=y)
    app.root.update()
    assert notebook.index("current") == index


@pytest.mark.parametrize("app", [
    ((1603, 1040), 1.5), ((1366, 728), 2.0),
], indirect=True)
def test_tab_click_preserves_header_and_page_geometry(app):
    populate_overview(app)
    app._set_running_ui(True)
    app._set_global_status("monitoring", "2 个任务运行，1 个直播中")
    app.show_window()
    app.root.deiconify()
    app.root.focus_force()
    app.root.update()

    def geometry():
        return tuple(w.winfo_geometry() for w in (app.notebook, app.start_button, app.status_dot.master))

    initial = geometry()
    for index, canvas in ((1, app.detail_canvas), (2, app.settings_canvas), (3, app.push_canvas)):
        widths = []
        canvas.bind("<Configure>", lambda e: widths.append(e.width), add="+")
        click_notebook_tab(app, index)
        assert geometry() == initial
        assert len(set(widths)) <= 1
        assert canvas.yview()[0] == 0
    click_notebook_tab(app, 0)
    assert geometry() == initial


@pytest.mark.parametrize("app", [((1366, 728), 2.0)], indirect=True)
def test_clicking_tabs_preserves_scroll_and_keyboard_navigation(app):
    app.show_window()
    app.root.deiconify()
    app.root.update()
    app.start_button.focus_force()
    click_notebook_tab(app, 2)
    assert app.root.focus_get() == app.notebook
    assert app.settings_canvas.yview()[0] == 0
    app.settings_canvas.yview_moveto(1)
    app.root.update()
    scrolled = app.settings_canvas.yview()
    assert scrolled[0] > 0
    click_notebook_tab(app, 3)
    app.push_mode_buttons[0].focus_force()
    click_notebook_tab(app, 2)
    assert app.settings_canvas.yview() == scrolled
    app.notebook.event_generate("<KeyPress-Right>")
    app.root.update()
    assert app.notebook.index("current") == 3
    app.notebook.event_generate("<Control-Tab>")
    app.root.update()
    assert app.notebook.index("current") == 0


def test_tab_and_filter_focus_use_a_highlight_instead_of_text_outlines(app):
    style = gui_app.ttk.Style(app.root)
    for name in ("TNotebook.Tab", "Filter.TRadiobutton", "TButton", "TCheckbutton"):
        assert ".focus" not in str(style.layout(name))
    assert app.notebook.cget("takefocus") != "0"


def test_rounded_button_corners_keep_the_parent_background(app):
    style = gui_app.ttk.Style(app.root)
    background = style.lookup("TFrame", "background")
    for name in ("Primary.TButton", "Stop.TButton", "TButton", "Filter.TRadiobutton"):
        for state in ((), ("active",), ("active", "focus", "pressed"), ("focus",), ("disabled",)):
            assert style.lookup(name, "background", state) == background, (name, state)


@pytest.mark.skipif(not gui_app.IS_WINDOWS, reason="Windows frame presentation")
def test_switching_tabs_prepares_new_controls_before_returning(app):
    populate_overview(app)
    app.show_window()
    app.root.deiconify()
    app.root.update()
    notebook = app.notebook
    for index, control in (
        (1, app.label_entry), (2, app.startup_check), (3, app.add_push_button),
        (0, app.overview.search), (3, app.save_push_button),
    ):
        notebook.select(index)
        assert control.winfo_viewable()
        first = control.winfo_geometry()
        app.root.update()
        assert first == control.winfo_geometry()


@pytest.mark.skipif(not gui_app.IS_WINDOWS, reason="Windows frame presentation")
@pytest.mark.parametrize("editing", [False, True], ids=["new", "edit"])
def test_channel_dialog_first_frame_includes_fields_and_actions(app, editing):
    app.show_window()
    app.root.deiconify()
    app.root.update()
    app._open_channel_editor(app.push_channels[0] if editing else None)
    window = app.channel_editor
    controls = [w for w in descendants(window) if isinstance(w, (gui_app.ttk.Button, gui_app.ttk.Entry))]
    assert controls and all(w.winfo_viewable() for w in controls)
    first = [w.winfo_geometry() for w in (window, *controls)]
    assert window.attributes("-alpha") == 1.0
    assert window.grab_current() is window
    app.root.update()
    assert first == [w.winfo_geometry() for w in (window, *controls)]
    window.event_generate("<Escape>")
    assert app.channel_editor is None


@pytest.mark.skipif(not gui_app.IS_WINDOWS, reason="Windows page buffer")
def test_page_buffer_only_covers_the_active_notebook_during_paint(app, monkeypatch):
    app.show_window()
    app.root.deiconify()
    app.root.update()
    app.notebook.focus_force()
    app.root.update()
    user = windows_frame._user
    hwnd = windows_frame.w.HWND
    owner = user.GetAncestor(hwnd(app.root.winfo_id()), 2)
    monkeypatch.setattr(user, "GetForegroundWindow", lambda: owner)
    show = Mock(wraps=user.ShowWindow)
    monkeypatch.setattr(user, "ShowWindow", show)
    app.notebook.select(2)
    show.assert_called_once()
    layer = show.call_args.args[0]
    assert not user.IsWindow(layer)
    assert app.root.focus_get() == app.notebook
    monkeypatch.setattr(user, "GetForegroundWindow", lambda: None)
    app.notebook.select(3)
    show.assert_called_once()
    assert app.add_push_button.winfo_viewable()


def test_page_buffer_failure_still_paints_and_releases_resources(monkeypatch):
    events = []

    def fail(_notebook, cleanup):
        cleanup.callback(events.append, "release")
        raise OSError("buffer unavailable")

    monkeypatch.setattr(gui_render, "hold_page", fail)
    monkeypatch.setattr(gui_render, "paint_widgets", lambda _widget: events.append("paint"))
    gui_render.present_page(Mock())
    assert events == ["paint", "release"]


def test_saving_regular_parameters_leaves_another_autostart_owner_untouched(app, monkeypatch):
    monkeypatch.setattr(gui_app, "IS_WINDOWS", True)
    old = ("other.exe --gui --config other.json --autostart", 2)
    monkeypatch.setattr(gui_app, "get_autostart_snapshot", lambda: old)
    write = Mock()
    monkeypatch.setattr(gui_app, "set_autostart_enabled", write)
    app._load_settings_into_form()
    app.check_interval_var.set("45")
    app.save_settings_button.invoke()
    assert json.loads(app.config_path.read_bytes())["check_interval"] == 45
    write.assert_not_called()


@pytest.mark.parametrize("decision", ["accept", "cancel", "conflict", "unreadable", "rollback"])
def test_autostart_takeover_and_conflict_from_real_button(app, monkeypatch, decision):
    from douyin_monitor import windows_integration as win
    from test_windows_integration import FakeRegistry

    registry = FakeRegistry()
    other = ('other.exe --gui --config "other config.json" --autostart', 2)
    external = ("elsewhere", 1)
    monkeypatch.setattr(gui_app, "IS_WINDOWS", True)
    monkeypatch.setattr(win, "_registry_module", lambda _registry=None: registry)
    win.restore_autostart_value(other)
    monkeypatch.setattr(gui_app, "get_autostart_snapshot", win.get_autostart_snapshot)
    def command(_path):
        return "current.exe --gui --config current.json --autostart"
    monkeypatch.setattr(gui_app, "build_autostart_command", command)
    monkeypatch.setattr(win, "build_autostart_command", command)
    if decision == "unreadable":
        monkeypatch.setattr(gui_app, "get_autostart_snapshot", Mock(side_effect=OSError))
    app.tray_available = True
    app._load_settings_into_form()
    before = app.config_path.read_bytes()
    assert not app.autostart_var.get()
    app.check_interval_var.set("45")
    app.autostart_check.invoke()

    def takeover(_title, text, **kw):
        assert "other config.json" in text
        if decision == "conflict":
            win.restore_autostart_value(external)
        return decision != "cancel"

    confirm = Mock(side_effect=takeover)
    monkeypatch.setattr(gui_app.messagebox, "askyesno", confirm)
    if decision == "rollback":
        monkeypatch.setattr(gui_app, "save_config_atomic", Mock(side_effect=OSError("disk full")))
    app.save_settings_button.invoke()
    assert confirm.call_count == (decision != "unreadable")
    if decision == "accept":
        assert win.is_autostart_enabled(app.config_path)
        app.autostart_check.invoke()
        app.save_settings_button.invoke()
        assert win.get_autostart_snapshot() is None
    else:
        assert win.get_autostart_snapshot() == (external if decision == "conflict" else other)
    assert (app.config_path.read_bytes() != before) == (decision in {"accept", "unreadable"})


@pytest.mark.parametrize("outcome", [
    "cancel", "no_streamer", "conflict", "deleted", "invalid", "write_failure",
    "with_push", "confirmed", "service_failure",
])
def test_start_entry_is_transactional_for_both_drafts(app, monkeypatch, outcome):
    if outcome != "no_streamer":
        gui_app.add_streamer(app.config, "https://www.douyin.com/user/alice", "A")
        save_config_atomic(app.config_path, app.config)
    original_bytes = app.config_path.read_bytes()
    original = deepcopy(app.config)
    app.check_interval_var.set("0" if outcome == "invalid" else "45")
    if outcome != "with_push":
        app.push_channels.clear()
        app.push_selected_ids.clear()
    drafts = deepcopy(app._push_values())
    save = Mock(wraps=save_config_atomic)
    if outcome == "write_failure":
        save.side_effect = PermissionError("disk full")
    monkeypatch.setattr(gui_app, "save_config_atomic", save)
    registry = Mock(side_effect=AssertionError("registry forbidden"))
    monkeypatch.setattr(gui_app, "set_autostart_enabled", registry)
    monkeypatch.setattr(gui_app, "get_autostart_snapshot", registry)
    service = Mock()
    service.run.return_value = True
    factory = Mock(return_value=service)
    if outcome == "service_failure":
        factory.side_effect = ValueError("init error")
    monkeypatch.setattr(gui_app, "create_monitor_service", factory)

    def confirm(*a, **kw):
        assert app.config == original
        assert app.config_path.read_bytes() == original_bytes
        if outcome == "conflict":
            app.config_path.write_bytes(b'{"changed": true}')
        elif outcome == "deleted":
            app.config_path.unlink()
        return outcome != "cancel"

    ask = Mock(side_effect=confirm)
    monkeypatch.setattr(gui_app.messagebox, "askyesno", ask)
    started = outcome in {"with_push", "confirmed"}
    assert app._start_monitoring(silent=outcome == "no_streamer") is started
    assert factory.call_count == (started or outcome == "service_failure")
    assert save.call_count == (outcome not in {"cancel", "no_streamer", "invalid"})
    assert ask.call_count == (outcome not in {"with_push", "no_streamer", "invalid"})
    registry.assert_not_called()
    if started:
        app.service_thread.join(2)
        service.run.assert_called_once()
    if started or outcome == "service_failure":
        assert app.config["check_interval"] == 45
        assert json.loads(app.config_path.read_bytes()) == app.config
        if outcome == "service_failure":
            assert "已保存" in str(gui_app.messagebox.showerror.call_args)
    else:
        assert app.config == original and app.config.revision == original.revision
        assert app._push_values() == drafts
        assert app.check_interval_var.get() == ("0" if outcome == "invalid" else "45")
        if outcome == "deleted":
            assert not app.config_path.exists()
        elif outcome == "conflict":
            assert app.config_path.read_bytes() == b'{"changed": true}'
        else:
            assert app.config_path.read_bytes() == original_bytes


@pytest.mark.parametrize("change", ["different", "label", "failed", "cancel"])
def test_edit_same_local_id_keeps_only_relevant_log_history(app, monkeypatch, change):
    first = gui_app.add_streamer(app.config, "https://www.douyin.com/user/alice", "A")
    other = gui_app.add_streamer(app.config, "https://www.douyin.com/user/other", "C")
    save_config_atomic(app.config_path, app.config)
    app.entries = list(app.config["streamers"])
    key = app.selected_streamer_id = first["id"]
    app._refresh_streamer_views()
    app.runtime_by_id[key] = {"nickname": "A", "status": "error"}
    app._append_streamer_log(key, "old")
    app._append_streamer_log(other["id"], "other")
    app._show_streamer_log(key)
    window = app.streamer_log_windows[key]["window"]
    for target in [key, other["id"]]:
        app._enqueue_streamer_log_event({"type": "log", "streamer_id": target, "message": "late"})
    app.streamer_label_var.set("新名称")
    app.streamer_url_var.set(first["url"] if change == "label" else "https://www.douyin.com/user/bob")
    if change == "failed":
        monkeypatch.setattr(gui_app, "save_config_atomic", Mock(side_effect=PermissionError))
    monkeypatch.setattr(gui_app.messagebox, "askyesno", Mock(return_value=change != "cancel"))
    app._save_streamer()
    app._drain_events()
    assert app.streamer_logs.get(other["id"]) == ["other", "late"]
    if change == "different":
        assert not app.streamer_logs.get(key) and key not in app.runtime_by_id
        assert not window.winfo_exists() and key not in app.streamer_log_windows
    else:
        assert app.streamer_logs.get(key) == ["old", "late"] and window.winfo_exists()
        assert app.entries[0]["url"] == first["url"]
        if change == "label":
            assert "新名称" in window.title()


def test_restart_ignores_late_session_events_and_out_of_order_delivery_reports(app):
    from douyin_monitor.gui_session import session_events

    events = []
    old = session_events(events.append, object())
    app._session_token = object()
    current = session_events(events.append, app._session_token)
    app._set_running_ui(True)

    def report(sequence, status, code=""):
        return {"type": "notification", "delivery_report": {
            "sequence": sequence, "summary": f"summary {sequence}", "results": [
                {"channel_id": "a", "status": status, "error_code": code},
            ],
        }}

    current(report(5, "cancelled", "queue_full"))
    current(report(2, "accepted"))
    old(report(12, "rejected"))
    old({"type": "service_finished", "success": True})
    old({"type": "log", "streamer_id": "studio", "message": "late session"})
    for event in events:
        app._handle_event(event)
    assert app.monitoring_ui_active
    assert app.push_test_result_var.get() == "summary 5"
    assert "未提交" in app.push_tree.set("a", "result")
    assert not app.streamer_logs.count("studio")


@pytest.mark.parametrize("app", [((1366, 728), 1.5), ((1280, 680), 2.0)], indirect=True)
def test_mapped_windows_including_native_title_bars_fit_taskbar_work_area(app):
    import ctypes
    from ctypes import wintypes
    import sys

    def assert_fits(window):
        window.update()
        if sys.platform == "win32":
            user = ctypes.WinDLL("user32")
            user.GetAncestor.restype = wintypes.HWND
            hwnd = wintypes.HWND(user.GetAncestor(wintypes.HWND(window.winfo_id()), 2))
            rect = wintypes.RECT()
            assert hwnd and user.GetWindowRect(hwnd, ctypes.byref(rect))
            bounds = rect.left, rect.top, rect.right, rect.bottom
        else:
            bounds = (window.winfo_x(), window.winfo_y(), window.winfo_x() + window.winfo_width(),
                      window.winfo_y() + window.winfo_height())
        x, y, width, height = app.work_area
        assert x <= bounds[0] < bounds[2] <= x + width, bounds
        assert y <= bounds[1] < bounds[3] <= y + height, bounds

    app.show_window()
    app.root.deiconify()
    assert_fits(app.root)
    app.notebook.select(3)
    app.root.update()
    app._open_channel_editor()
    assert_fits(app.channel_editor)
    app.channel_editor.tk.call(app.channel_editor.protocol("WM_DELETE_WINDOW"))
    app.entries = [{"id": "sample", "label": "示例", "url": "https://www.douyin.com/user/sample"}]
    app._show_streamer_log("sample")
    assert_fits(app.streamer_log_windows["sample"]["window"])


@pytest.mark.parametrize("app", [((1280, 680), 2.0), ((1366, 728), 2.0)], indirect=True)
def test_compact_push_page_keeps_long_results_and_channel_columns_visible(app):
    app.show_window()
    app.root.deiconify()
    app.notebook.select(3)
    app.root.update()
    app._display_push_report({
        "summary": "已受理 1/3，失败 0，结果未知 1，取消 1。队列已满，1 个目标未提交",
        "results": [],
    })
    app.root.update()
    app.push_canvas.yview_moveto(1)
    app.root.update()
    result = next(widget for widget in app.push_hint.master.winfo_children() if widget is not app.push_hint)
    assert result.winfo_width() >= result.winfo_reqwidth()
    assert result.winfo_height() >= result.winfo_reqheight()
    assert result.winfo_rootx() + result.winfo_width() <= app.push_canvas.winfo_rootx() + app.push_canvas.winfo_width()
    assert app.push_tree.xview() == (0, 1)
    assert app.save_push_button.winfo_rooty() + app.save_push_button.winfo_height() <= (
        app.push_canvas.winfo_rooty() + app.push_canvas.winfo_height()
    )


def test_idle_tray_exit_drops_remaining_commands_before_tk_shutdown(app):
    app.show_window()
    app.root.deiconify()
    app.root.update()
    app.event_queue.put({"type": "tray_exit"})
    app.event_queue.put({"type": "tray_open"})
    app._drain_events()
    app._drain_events()
    assert app.runtime_closed
    assert not app.root.winfo_exists()
