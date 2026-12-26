"""Read public profile hints without sharing a browser profile or deciding live status."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
from typing import Callable
from urllib.parse import unquote

from .douyin_evidence import profile_room_hints


logger = logging.getLogger(__name__)
_MAX_DOM = 6 * 1024 * 1024
_RENDER_SLOT = threading.BoundedSemaphore(1)
_SCRIPT = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.I | re.S)
_PUSH = re.compile(r"self\.__pace_f\.push\s*\(\s*")


def rendered_hints(html: str, sec_uid: str) -> tuple[str, ...]:
    """Only read structured data tied to the requested user, never recommendations or DOM text."""
    if not html or len(html) > _MAX_DOM or sec_uid not in html:
        return ()
    if re.search(r"<title[^>]*>[^<]*(?:登录|验证|captcha)|请完成安全验证|访问过于频繁", html, re.I):
        return ()
    decoder = json.JSONDecoder()
    hints: dict[str, None] = {}
    for attrs, script in _SCRIPT.findall(html):
        if sec_uid not in script:
            continue
        roots = []
        if re.search(r"""\bid=["']RENDER_DATA["']""", attrs, re.I):
            try:
                roots.append(json.loads(unquote(script)))
            except (ValueError, RecursionError):
                pass
        for match in _PUSH.finditer(script):
            try:
                frame, _ = decoder.raw_decode(script, match.end())
                if isinstance(frame, list) and len(frame) > 1 and isinstance(frame[1], str):
                    payload = re.sub(r"^[a-zA-Z0-9]+:", "", frame[1], count=1)
                    roots.append(json.loads(unquote(payload) if payload.startswith("%") else payload))
            except (ValueError, RecursionError):
                continue
        while roots:
            item = roots.pop()
            if isinstance(item, list):
                roots.extend(item)
            elif isinstance(item, dict):
                if "secUid" in item or "sec_uid" in item:
                    for hint in profile_room_hints(item, sec_uid):
                        hints[hint] = None
                roots.extend(v for v in item.values() if isinstance(v, (list, dict)))
    return tuple(hints)[:4]


def _browser() -> Path | None:
    # Do not search the working directory or launch the user's regular browser profile.
    for folder in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        root = os.environ.get(folder)
        if root:
            for name in ("Google/Chrome/Application/chrome.exe", "Microsoft/Edge/Application/msedge.exe"):
                path = Path(root) / name
                if path.is_file():
                    return path
    return None


def discover_profile(sec_uid: str, stopped: threading.Event,
                     paused: Callable[[], bool] | None = None) -> tuple[str, ...] | None:
    """Return None for cancellation before launch, or hints from one bounded render."""
    def cancelled():
        return stopped.is_set() or (paused is not None and paused())

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", sec_uid):
        return ()
    if cancelled():
        return None
    browser = _browser()
    if browser is None:
        logger.debug("无可用的 Chrome 或 Edge，将继续从抖音资料获取房间地址")
        return ()
    while not _RENDER_SLOT.acquire(timeout=0.25):
        if cancelled():
            return None
    try:
        if cancelled():
            return None
        with tempfile.TemporaryDirectory(prefix="douyin-room-") as profile:
            args = [
                str(browser), "--headless=new", "--no-first-run", "--no-default-browser-check",
                "--disable-extensions", "--disable-background-networking", "--disable-sync",
                "--mute-audio", "--blink-settings=imagesEnabled=false", "--disable-gpu",
                f"--user-data-dir={profile}", "--dump-dom", f"https://www.douyin.com/user/{sec_uid}",
            ]
            if cancelled():
                return None
            with subprocess.Popen(
                args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ) as process:
                deadline = time.monotonic() + 20
                while not cancelled() and time.monotonic() < deadline:
                    try:
                        data, _ = process.communicate(timeout=0.25)
                        if process.returncode == 0 and len(data) <= _MAX_DOM and not cancelled():
                            return rendered_hints(data.decode("utf-8", "replace"), sec_uid)
                        return ()
                    except subprocess.TimeoutExpired:
                        continue
                process.kill()
                process.wait()
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("抖音主页后台查询未完成 (%s)", type(exc).__name__)
    finally:
        _RENDER_SLOT.release()
    return ()
