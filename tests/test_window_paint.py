"""Verify restored windows stay visible while all controls finish repainting."""

from types import SimpleNamespace
import tkinter as tk
from unittest.mock import Mock, call

import pytest

import monitor
from douyin_monitor import gui_app
from douyin_monitor.gui_app import MonitorGui
from douyin_monitor.streamer_config import save_config_atomic


@pytest.fixture(scope="module")
def paint_runtime():
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def paint_app(tmp_path, monkeypatch, paint_runtime):
    root = tk.Toplevel(paint_runtime)
    root.withdraw()
    config = monitor._default_config()
    path = tmp_path / "config.json"
    save_config_atomic(path, config)
    monkeypatch.setattr(monitor, "load_monitor_state", lambda: {})
    monkeypatch.setattr(gui_app, "load_streamer_entries", lambda _path, loaded, _state: list(loaded["streamers"]))
    monkeypatch.setattr(gui_app, "is_autostart_enabled", lambda _path: False)
    monkeypatch.setattr(gui_app, "get_display_scale", lambda _root: 1.0)
    monkeypatch.setattr(gui_app, "get_work_area", lambda _root: (0, 0, 1920, 1040))
    monkeypatch.setattr(MonitorGui, "_start_tray", lambda _self: None)
    monkeypatch.setattr(MonitorGui, "_create_app_icon", lambda self: tk.PhotoImage(master=self.root, width=1, height=1))
    app = MonitorGui(root, path)
    try:
        app.show_window()
        root.deiconify()
        root.update()
        yield app
    finally:
        app.shutdown_after_mainloop()
        for after_id in root.tk.call("after", "info"):
            root.after_cancel(after_id)
        if root.winfo_exists():
            root.destroy()


def descendants(widget):
    yield widget
    for child in widget.winfo_children():
        if child.winfo_toplevel() is widget.winfo_toplevel():
            yield from descendants(child)


@pytest.mark.skipif(not gui_app.IS_WINDOWS, reason="Windows restore painting")
@pytest.mark.parametrize("tab_index", range(4))
def test_restore_paints_every_visible_control_and_keeps_window_visible(paint_app, monkeypatch, tab_index):
    app = paint_app
    root = app.root
    app.notebook.select(tab_index)
    root.update()
    actions = []
    original_generate = tk.Misc.event_generate
    original_attributes = root.attributes
    original_update = tk.Misc.update_idletasks

    def record_generate(widget, sequence, **kwargs):
        if sequence == "<Expose>":
            actions.append(("expose", str(widget), kwargs))
        return original_generate(widget, sequence, **kwargs)

    def record_attributes(*args, **kwargs):
        if len(args) == 2 and args[0] == "-alpha":
            actions.append(("alpha", float(args[1]), root.state()))
        return original_attributes(*args, **kwargs)

    def record_update(widget):
        original_update(widget)
        actions.append(("paint", str(widget)))

    monkeypatch.setattr(tk.Misc, "event_generate", record_generate)
    monkeypatch.setattr(root, "attributes", record_attributes)
    monkeypatch.setattr(tk.Misc, "update_idletasks", record_update)
    root.iconify()
    root.update()
    withdraw = Mock(wraps=root.withdraw)
    iconify = Mock(wraps=root.iconify)
    monkeypatch.setattr(root, "withdraw", withdraw)
    monkeypatch.setattr(root, "iconify", iconify)
    root.deiconify()
    root.update()

    visible = {str(widget): widget for widget in descendants(root) if widget.winfo_viewable()}
    exposures = {action[1]: action[2] for action in actions if action[0] == "expose"}
    assert set(exposures) == set(visible)
    for name, widget in visible.items():
        assert exposures[name] == {
            "x": 0, "y": 0, "width": widget.winfo_width(),
            "height": widget.winfo_height(), "count": 0, "when": "now",
        }
    alpha_changes = [action for action in actions if action[0] == "alpha"]
    assert [action[1] for action in alpha_changes] == [0.0, 1.0]
    assert alpha_changes[0][2] in {"iconic", "withdrawn"}
    assert alpha_changes[1][2] in {"normal", "zoomed"}
    assert actions[-2][0] == "paint"
    assert actions[-1] == alpha_changes[-1]
    withdraw.assert_not_called()
    iconify.assert_not_called()
    assert float(original_attributes("-alpha")) == 1.0
    for tab_id in app.notebook.tabs():
        if tab_id != app.notebook.select():
            hidden_tab = root.nametowidget(tab_id)
            assert not any(str(widget) in exposures for widget in descendants(hidden_tab))
    for widget in visible.values():
        if isinstance(widget, tk.Canvas):
            assert widget.winfo_children()
            assert all(str(child) in exposures for child in widget.winfo_children())


def test_child_map_does_not_schedule_window_paint():
    app = MonitorGui.__new__(MonitorGui)
    app.root = Mock()
    app.exiting = False
    app._window_paint_job = None

    app._on_window_map(SimpleNamespace(widget=Mock()))

    app.root.attributes.assert_not_called()
    app.root.after_idle.assert_not_called()


def test_root_map_keeps_window_visible_and_schedules_paint():
    app = MonitorGui.__new__(MonitorGui)
    app.root = Mock()
    app.root.after_idle.return_value = "paint-job"
    app.exiting = False
    app._window_paint_job = None

    app._on_window_map(SimpleNamespace(widget=app.root))

    app.root.attributes.assert_not_called()
    app.root.withdraw.assert_not_called()
    app.root.iconify.assert_not_called()
    app.root.after_idle.assert_called_once_with(app._paint_window)
    assert app._window_paint_job == "paint-job"


def test_closing_map_does_not_schedule_window_paint():
    app = MonitorGui.__new__(MonitorGui)
    app.root = Mock()
    app.exiting = True
    app._window_paint_job = None

    app._on_window_map(SimpleNamespace(widget=app.root))

    app.root.attributes.assert_not_called()
    app.root.after_idle.assert_not_called()


@pytest.mark.parametrize("state", ["iconic", "withdrawn"])
def test_hidden_window_is_not_repainted_or_revealed(state):
    app = MonitorGui.__new__(MonitorGui)
    app.root = Mock()
    app.root.state.return_value = state
    app.exiting = False
    app._window_paint_job = "pending"
    app._window_paint_alpha = 0.8

    app._paint_window()

    app.root.update_idletasks.assert_not_called()
    app.root.winfo_children.assert_not_called()
    app.root.deiconify.assert_not_called()
    app.root.attributes.assert_not_called()
    assert all(not state_call.args for state_call in app.root.state.call_args_list)
    assert app._window_paint_job is None
    assert app._window_paint_alpha == 0.8


def test_paint_scheduled_before_exit_does_not_touch_window():
    app = MonitorGui.__new__(MonitorGui)
    app.root = Mock()
    app.root.state.return_value = "withdrawn"
    app.exiting = True
    app._window_paint_job = "pending"
    app._window_paint_alpha = 0.8

    app._paint_window()

    app.root.update_idletasks.assert_not_called()
    app.root.deiconify.assert_not_called()
    app.root.attributes.assert_not_called()
    assert app._window_paint_job is None


def test_duplicate_map_keeps_the_pending_paint():
    app = MonitorGui.__new__(MonitorGui)
    app.root = Mock()
    app.exiting = False
    app._window_paint_job = "pending"

    app._on_window_map(SimpleNamespace(widget=app.root))

    app.root.attributes.assert_not_called()
    app.root.after_idle.assert_not_called()


def test_hidden_transition_prepares_the_window_once():
    app = MonitorGui.__new__(MonitorGui)
    app.root = Mock()
    app.root.state.return_value = "iconic"
    app.root.winfo_viewable.return_value = False
    app.root.attributes.return_value = 0.8
    app.exiting = False
    app._window_paint_alpha = None

    app._on_window_unmap(SimpleNamespace(widget=app.root))
    app._on_window_unmap(SimpleNamespace(widget=app.root))

    assert app._window_paint_alpha == 0.8
    assert app.root.attributes.call_args_list == [call("-alpha"), call("-alpha", 0.0)]
    app.root.deiconify.assert_not_called()


def test_other_unmaps_keep_window_visibility_unchanged():
    for event_is_root, exiting, state in (
        (False, False, "iconic"), (True, True, "iconic"), (True, False, "normal"),
    ):
        app = MonitorGui.__new__(MonitorGui)
        app.root = Mock()
        app.root.state.return_value = state
        app.root.winfo_viewable.return_value = state == "normal"
        app.exiting = exiting
        app._window_paint_alpha = None

        app._on_window_unmap(SimpleNamespace(widget=app.root if event_is_root else Mock()))

        app.root.attributes.assert_not_called()
        assert app._window_paint_alpha is None


def test_hidden_paint_retains_alpha_until_the_next_visible_paint():
    app = MonitorGui.__new__(MonitorGui)
    app.root = Mock()
    app.root.state.return_value = "iconic"
    app.root.winfo_toplevel.return_value = app.root
    app.root.winfo_viewable.return_value = True
    app.root.winfo_children.return_value = []
    app.root.after_idle.return_value = "paint-job"
    app.exiting = False
    app._window_paint_job = "pending"
    app._window_paint_alpha = 0.8

    app._paint_window()

    app.root.attributes.assert_not_called()
    assert app._window_paint_alpha == 0.8
    assert app._window_paint_job is None
    app.root.state.return_value = "normal"
    app._on_window_map(SimpleNamespace(widget=app.root))
    app._paint_window()

    app.root.attributes.assert_called_once_with("-alpha", 0.8)
    assert app._window_paint_alpha is None
    assert app._window_paint_job is None
