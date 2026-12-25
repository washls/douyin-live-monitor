"""Shared runtime paths, logging and best-effort console output."""

from __future__ import annotations

import logging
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
APP_VERSION = "1.9.4"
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


class _ConsoleHandler(logging.StreamHandler):
    def handleError(self, record) -> None:
        # The file and GUI handlers still receive records after stdout closes.
        if not isinstance(sys.exc_info()[1], (OSError, ValueError)):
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
        pass
