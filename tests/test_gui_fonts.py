"""Keep the GUI's Chinese font choice portable across installed fonts."""

import tkinter as tk
from tkinter import font as tkfont

import pytest

from douyin_monitor import gui_app


@pytest.mark.parametrize(("families", "fallback", "expected"), [
    (("Segoe UI", "Microsoft YaHei", "Microsoft YaHei UI"), "Arial", "Microsoft YaHei UI"),
    (("Segoe UI", "Microsoft YaHei"), "Arial", "Microsoft YaHei"),
    (("Segoe UI",), "Arial", "Arial"),
])
def test_ui_font_family_prefers_chinese_ui_and_then_system_default(families, fallback, expected):
    assert gui_app.select_ui_font_family(families, fallback) == expected


def test_named_fonts_use_the_window_interpreter_on_python_39(monkeypatch, tk_window):
    # Python 3.9's nametofont only accepts a name and uses the default root.
    def legacy_nametofont(name):
        return tkfont.Font(name=name, exists=True)

    root = tk_window
    app = gui_app.MonitorGui.__new__(gui_app.MonitorGui)
    app.root = root
    app.compact_layout = False
    with monkeypatch.context() as patch:
        patch.setattr(tkfont, "nametofont", legacy_nametofont)
        patch.setattr(tk, "_default_root", object())
        app._configure_fonts()
    for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont"):
        font = tkfont.Font(root=root, name=name, exists=True)
        assert font.actual("family") == app.fonts["body"].actual("family")
        assert font.actual("size") == app.fonts["body"].actual("size")
