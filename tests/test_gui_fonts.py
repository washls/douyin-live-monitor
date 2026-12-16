"""Keep the GUI's Chinese font choice portable across installed fonts."""

import pytest

from douyin_monitor import gui_app


@pytest.mark.parametrize(("families", "fallback", "expected"), [
    (("Segoe UI", "Microsoft YaHei", "Microsoft YaHei UI"), "Arial", "Microsoft YaHei UI"),
    (("Segoe UI", "Microsoft YaHei"), "Arial", "Microsoft YaHei"),
    (("Segoe UI",), "Arial", "Arial"),
])
def test_ui_font_family_prefers_chinese_ui_and_then_system_default(families, fallback, expected):
    assert gui_app.select_ui_font_family(families, fallback) == expected
