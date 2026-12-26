"""Shared runtime paths, logging and best-effort console output."""

from __future__ import annotations

import logging
import os
import stat
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys

from .streamer_logging import RedactingFormatter


def _get_runtime_dir() -> Path:
    """Get the directory where the executable/config lives.

    When frozen by PyInstaller, sys.executable is the .exe path.
    Source deployments keep the writable files beside the root entry points.
    """
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parents[1]


# ===== Constants =====
APP_VERSION = "1.10.0"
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


def flush_console(stream) -> None:
    """Keep an interpreter shutdown flush from changing a CLI result to 120."""
    if stream is None:
        return
    try:
        stream.flush()
    except (OSError, ValueError):
        # On Windows a disconnected pipe often reports EINVAL, not EPIPE.
        # Redirect only our own failed pipe, never an embedding app's stream,
        # a console, or a regular file that could have a real disk error.
        if stream is not sys.__stdout__ and stream is not sys.__stderr__:
            return
        try:
            descriptor = stream.fileno()
            if not stat.S_ISFIFO(os.fstat(descriptor).st_mode):
                return
            with open(os.devnull, "wb") as discard:
                os.dup2(discard.fileno(), descriptor, inheritable=False)
        except (AttributeError, OSError, ValueError):
            pass


class _ConsoleHandler(logging.StreamHandler):
    def handleError(self, record) -> None:
        # The file and GUI handlers still receive records after stdout closes.
        if isinstance(sys.exc_info()[1], (OSError, ValueError)):
            flush_console(self.stream)
        else:
            super().handleError(record)


def log_file_unavailable() -> bool:
    return any(getattr(handler, "_monitor_file_error", False)
               for handler in logging.getLogger().handlers)


def setup_logging(verbose: bool = False, *, log_file: Path = LOG_FILE) -> logging.Logger:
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
        console = _ConsoleHandler(sys.stdout)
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
    if console is not None:
        root.addHandler(console)
    try:
        file_handler = RotatingFileHandler(
            str(log_file), maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8",
        )
    except OSError:
        # Frozen GUI applications may have no stdout. Keep the in-memory log path.
        if console is None:
            console = logging.NullHandler()
            root.addHandler(console)
        console._monitor_file_error = True
        logger.warning("无法写入日志文件，将继续使用控制台或窗口日志。")
    else:
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(
            RedactingFormatter(
                "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        root.addHandler(file_handler)

    # urllib3 DEBUG output includes full request URLs. Push URLs contain the
    # SendKey, so third-party connection logs must never be written verbatim.
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    return logging.getLogger("douyin_monitor")


logger = logging.getLogger("douyin_monitor")


def safe_print(value: object = "") -> None:
    try:
        try:
            print(value, flush=True)
        except UnicodeEncodeError:
            print(str(value).encode("ascii", errors="replace").decode("ascii"), flush=True)
    except (OSError, ValueError):
        # GUI processes can lack a console and CLI output can be closed at any time.
        flush_console(sys.stdout)


class ConsoleCommands:
    """Poll the interactive terminal without a thread left inside input() on shutdown."""

    def __init__(self):
        self._line = ""
        self._extended = False
        try:
            self._stdin = sys.stdin if sys.stdin is not None and sys.stdin.isatty() else None
        except (AttributeError, OSError, ValueError):
            self._stdin = None

    def poll(self) -> str | None:
        if self._stdin is None:
            return None
        try:
            if sys.platform == "win32":
                import msvcrt

                return self.read_windows(msvcrt)

            import select

            # A terminal in canonical mode becomes readable on Enter or EOF.
            if select.select([self._stdin], [], [], 0)[0]:
                line = self._stdin.readline()
                if line:
                    return line.strip().lower()
                self._stdin = None
        except (OSError, ValueError, TypeError):
            self._stdin = None
        return None

    def read_windows(self, console) -> str | None:
        # Limit work per tick, even if someone pastes a large block of text.
        for _ in range(64):
            if not console.kbhit():
                break
            key = console.getwche()
            if self._extended:
                self._extended = False
            elif key in ("\x00", "\xe0"):
                self._extended = True
            elif key in ("\r", "\n"):
                command, self._line = self._line.strip().lower(), ""
                return command
            elif key == "\b":
                self._line = self._line[:-1]
            elif len(self._line) < 64:
                self._line += key
        return None
