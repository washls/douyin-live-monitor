"""Bounded, best-effort hints for finding a room. Never store live status."""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import threading
import time

from .douyin_evidence import web_room_key

logger = logging.getLogger(__name__)
_TTL = 30 * 86400
_LIMIT = 100


def _key(sec_uid: str) -> str:
    return hashlib.sha256(sec_uid.encode("utf-8")).hexdigest()


def _valid_room(value: object) -> bool:
    return isinstance(value, str) and bool(web_room_key(value))


class RoomCache:
    """Shared by all Douyin workers in one monitor service."""

    def __init__(self, path: Path | None = None):
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._path = path
        self._entries: dict[str, dict] = {}
        if path is None:
            return
        try:
            if path.stat().st_size > 65536:
                return
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError):
            logger.warning("无法读取抖音房间缓存，将重新核对房间")
            return
        if isinstance(data, dict):
            for key, item in data.items():
                if (re.fullmatch("[a-f0-9]{64}", key) and isinstance(item, dict)
                        and _valid_room(item.get("web_rid")) and type(item.get("verified_at")) is int):
                    self._entries[key] = {"web_rid": item["web_rid"], "verified_at": item["verified_at"]}
            self._prune(int(time.time()))

    def _prune(self, now: int) -> None:
        for key, item in list(self._entries.items()):
            if not 0 <= now - item["verified_at"] < _TTL:
                del self._entries[key]
        if len(self._entries) > _LIMIT:
            keys = sorted(self._entries, key=lambda key: self._entries[key]["verified_at"])
            for key in keys[:-_LIMIT]:
                del self._entries[key]

    def lookup(self, sec_uid: str) -> str:
        with self._lock:
            self._prune(int(time.time()))
            return self._entries.get(_key(sec_uid), {}).get("web_rid", "")

    def remember(self, sec_uid: str, web_rid: str, *, executor=None) -> None:
        if not sec_uid or not _valid_room(web_rid):
            return
        with self._lock:
            now = int(time.time())
            key = _key(sec_uid)
            old = self._entries.get(key)
            # Coalesce renewals to avoid writing the file on every poll.
            if old and old["web_rid"] == web_rid and 0 <= now - old["verified_at"] < 3600:
                return
            self._entries[key] = {"web_rid": web_rid, "verified_at": now}
            self._prune(now)
        self._persist(executor)

    def forget(self, sec_uid: str, web_rid: str = "", *, executor=None) -> None:
        with self._lock:
            # A late mismatch must not invalidate a newer, verified association.
            key = _key(sec_uid)
            if web_rid and self._entries.get(key, {}).get("web_rid") != web_rid:
                return
            if not self._entries.pop(key, None):
                return
        self._persist(executor)

    def _persist(self, executor) -> None:
        if self._path is None:
            return
        if executor is None:
            self._save()
        else:
            executor.submit(self._save)

    def _save(self) -> None:
        # Serialize disk writes, but never block a room lookup behind the disk.
        # Snapshot *after* acquiring the writer lock so a late task cannot put
        # back a room that another task has already revoked.
        with self._write_lock:
            with self._lock:
                data = self._entries.copy()
            self._write(data)

    def _write(self, data: dict) -> None:
        if self._path is None:
            return
        temp = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self._path.parent,
                prefix=".douyin_room_cache.", suffix=".tmp", delete=False,
            ) as stream:
                temp = Path(stream.name)
                json.dump(data, stream)
            os.replace(temp, self._path)
        except OSError:
            logger.warning("无法保存抖音房间缓存，本次运行仅使用内存")
            self._path = None
            if temp:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass
