"""Exercise interpreter shutdown, including real redirected standard streams."""

import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("output", ["status", "log"])
@pytest.mark.parametrize("exit_code", [0, 1])
def test_broken_pipe_during_shutdown_preserves_process_exit_code(tmp_path, output, exit_code):
    script = """
from pathlib import Path
import logging
import sys
from douyin_monitor import runtime
runtime.setup_logging(log_file=Path(sys.argv[1]))
sys.stdin.readline()
if sys.argv[2] == "log":
    logging.warning("log output")
else:
    runtime.safe_print("status output")
logging.info("processing continued")
sys.exit(int(sys.argv[3]))
"""
    log = tmp_path / "check.log"
    env = os.environ.copy()
    env.pop("PYTHONUNBUFFERED", None)
    with subprocess.Popen(
        [sys.executable, "-c", script, str(log), output, str(exit_code)],
        cwd=Path(__file__).resolve().parents[1], env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as process:
        process.stdout.close()
        process.stdin.write(b"continue\n")
        process.stdin.close()
        try:
            assert process.wait(timeout=15) == exit_code
            assert not process.stderr.read()
        finally:
            if process.poll() is None:
                process.kill()
    assert "processing continued" in log.read_text(encoding="utf-8")


@pytest.mark.parametrize("flag", ["--version", "--help"])
def test_meta_output_to_closed_pipe_needs_no_log_and_still_exits_zero(flag):
    with subprocess.Popen(
        [sys.executable, "monitor.py", flag], cwd=Path(__file__).resolve().parents[1],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as process:
        process.stdout.close()
        try:
            assert process.wait(timeout=15) == 0
            assert not process.stderr.read()
        finally:
            if process.poll() is None:
                process.kill()


def test_interactive_commands_stop_without_leaving_a_blocked_reader(monkeypatch):
    import threading
    from collections import deque
    from unittest.mock import Mock
    from douyin_monitor import runtime
    from douyin_monitor.monitor_service import MonitorService

    console = Mock()
    keys = deque()
    console.kbhit.side_effect = lambda: bool(keys)
    console.getwche.side_effect = keys.popleft
    reader = runtime.ConsoleCommands()
    assert reader.read_windows(console) is None
    keys.extend("\xe0q")
    assert reader.read_windows(console) is None
    keys.extend("qq\b")
    assert reader.read_windows(console) is None
    keys.append("\r")
    assert reader.read_windows(console) == "q"
    keys.extend("quit\r")
    assert reader.read_windows(console) == "quit"
    assert not keys

    service = MonitorService([{"id": "one", "url": "https://www.douyin.com/user/test"}],
                             worker_factory=Mock(), enable_console_stop=True, quiet=True)
    monkeypatch.setattr(runtime.ConsoleCommands, "poll", lambda _self: "退出")
    assert service.run()
    assert service.is_cancelled()
    service.worker_factory.assert_not_called()
    assert all(t.name != "monitor-service-stop-listener" for t in threading.enumerate())


def test_console_closed_or_redirected_never_waits_for_keyboard_input(monkeypatch):
    from unittest.mock import Mock
    from douyin_monitor.runtime import ConsoleCommands

    closed, redirected = Mock(), Mock()
    closed.isatty.side_effect = ValueError("closed")
    redirected.isatty.return_value = False
    for stdin in (None, closed, redirected):
        monkeypatch.setattr(sys, "stdin", stdin)
        reader = ConsoleCommands()
        assert reader.poll() is None
        if stdin:
            stdin.readline.assert_not_called()
