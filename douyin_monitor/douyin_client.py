"""Douyin status checks with identity-bound evidence and per-source diagnostics."""

from __future__ import annotations

import json
import ipaddress
import logging
import os
import re
import socket
import time
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Optional, Dict, Any, Callable
from urllib.parse import unquote, urljoin, urlparse

import requests
from requests.adapters import HTTPAdapter
from .runtime import BASE_DIR
from .douyin_discovery import discover_profile
from .douyin_schedule import API, ROOM, NEVER, SourceSchedule
from .douyin_session import SessionDiscovery, ShareGate
from .douyin_share import ROOM_CHALLENGE as _ROOM_CHALLENGE, rate_limit_seconds as _rate_limit_seconds
from .douyin_evidence import (
    api_access_restricted, api_success, first_room_number, profile_identity, profile_room_hints,
    read_user, room_identity, room_number, room_state, web_room_key,
)
from .room_cache import RoomCache
from .monitor_errors import ProfileAccessError, ProfileDNSError, ProfileLinkError, failure_reason

logger = logging.getLogger(__name__)

# ── Precompiled regex patterns (compiled once at import, not per call) ──

_RE_ROOM_ID_REFLOW = re.compile(r'/reflow/(\d+)')
_RE_ROOM_ID_LIVE = re.compile(r'live\.douyin\.com/(\d+)')
_RE_TTWID = re.compile(r'ttwid=([^;]+)')

_RE_RENDER_DATA = re.compile(
    r'<script[^>]*id="RENDER_DATA"[^>]*>(.*?)</script>', re.DOTALL
)
_RE_INITIAL_STATE_SCRIPT = re.compile(
    r'window\.__INITIAL_STATE__\s*=\s*({.*?});\s*</script>', re.DOTALL
)
_RE_INITIAL_STATE_BARE = re.compile(
    r'__INITIAL_STATE__\s*=\s*({.*?});', re.DOTALL
)
_RE_PACE_F = re.compile(r'self\.__pace_f\s*=\s*(\[.*?\]);', re.DOTALL)

_RE_NICKNAME = re.compile(r'"nickname"\s*:\s*"([^"]+)"')
_RE_SCRIPT_TAGS = re.compile(r'<script[^>]*>(.*?)</script>', re.DOTALL)
_RE_NEXT_DATA = re.compile(r'id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL)
_RE_WINDOW_DATA = re.compile(
    r'<script[^>]*>\s*window\._data\s*=\s*({.*?});\s*</script>', re.DOTALL
)

_RE_AVATAR = re.compile(
    r'"avatar_thumb"\s*:\s*\{[^}]*"url_list"\s*:\s*\["([^"]+)"\]'
)

# Common live-text indicators
_LIVE_TEXT_INDICATORS = ('直播中', '正在直播', 'live_status":1', 'live_status": 1')
_LIVE_STATUS_PATTERNS = (
    (re.compile(r'"status"\s*:\s*2\b'), 'room.status=2'),
    (re.compile(r'"live_status"\s*:\s*1\b'), 'live_status=1'),
    (re.compile(r'"is_living"\s*:\s*true'), 'is_living=true'),
    (re.compile(r'"living"\s*:\s*true'), 'living=true'),
)

# Max number of profile HTML pages to keep in cache (each ~200 KB).
# LRU eviction via dict ordering (Python 3.7+).
_MAX_HTML_CACHE_SIZE = 3

# Connection-pool size for the session.  We hit a single host at a time so
# 2 connections (one for douyin.com, one for live.douyin.com) is plenty.
_POOL_CONNECTIONS = 2
_POOL_MAXSIZE = 2

# Avoid rebuilding a persistently rejected session on every polling round.
_AUTH_REFRESH_COOLDOWN_SECONDS = 60.0
_MAX_REDIRECTS = 5
_ALLOWED_REDIRECT_DOMAINS = ("douyin.com", "iesdouyin.com", "amemv.com")
_ROOM_PAGE_BUDGET_SECONDS = 15.0
_MAX_ROOM_PAGE_BYTES = 4 * 1024 * 1024


class LiveDecision(Enum):
    """Internal tri-state decision for one detection source."""

    LIVE = "live"
    OFFLINE = "offline"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class DetectionEvidence:
    """Normalized evidence emitted by one detection strategy."""

    decision: LiveDecision
    method: str
    result: Dict[str, Any]
    reason: str = ""


class DouyinAccess:
    """Back off a challenged endpoint across the workers sharing this service."""

    def __init__(self):
        self._lock = threading.Lock()
        self._until: dict[str, float] = {}
        self._delays: dict[str, float] = {}
        self._retry_at = 0.0
        self.share_gate = ShareGate()
        self._slots = {name: threading.BoundedSemaphore(1) for name in (API, ROOM)}

    def resume_at(self, name: str) -> float:
        with self._lock:
            return self._until.get(name, 0)

    def acquire_source(self, name: str) -> bool:
        return self._slots[name].acquire(blocking=False)

    def release_source(self, name: str) -> None:
        self._slots[name].release()

    def rate_limit(self, now: float, seconds: float = 0) -> float:
        """A late response to a parallel check must still honor Retry-After."""
        with self._lock:
            if seconds:
                self._retry_at = max(self._retry_at, now + seconds)
            return max(0.0, self._retry_at - now)

    def paused(self, source: str, now: float) -> bool:
        with self._lock:
            return now < self._until.get(source, float("-inf"))

    def observe(self, source: str, now: float, *, restricted: bool, verified: bool) -> None:
        with self._lock:
            if restricted:
                delay = min(300, self._delays.get(source, 30) * 2)
                self._delays[source] = delay
                self._until[source] = now + delay
                logger.warning("抖音 %s 访问受限，暂停该来源 %d 秒", source, delay)
            elif verified:
                self._delays.pop(source, None)
                self._until.pop(source, None)


@dataclass
class _Review:
    account: str = ""
    last_at: float = float("-inf")
    skipped: int = 0
    conflict: bool = False
    offline_needed: int = 0

    def due(self, room: LiveDecision, now: float) -> bool:
        if self.conflict or room is LiveDecision.UNKNOWN:
            return True
        return room is LiveDecision.OFFLINE and (
            self.offline_needed > 0 or self.skipped >= 4 or now - self.last_at >= 120
        )

    def record(self, decision: LiveDecision, conflict: bool, now: float, both: bool) -> None:
        self.conflict = conflict
        if decision is LiveDecision.LIVE:
            self.offline_needed = 2
        elif decision is LiveDecision.UNKNOWN:
            if self.offline_needed:
                self.offline_needed = 2
        elif self.offline_needed:
            self.offline_needed -= 1
        if decision is LiveDecision.UNKNOWN or (not both and decision is LiveDecision.LIVE):
            self.last_at = float("-inf")
        elif both:
            self.last_at, self.skipped = now, 0
        else:
            self.skipped = min(4, self.skipped + 1)


class _ContinuousChecks:
    """Per-worker background I/O. Only the polling thread can change the live state."""

    def __init__(self, client: DouyinClient, wake: Callable[[], None], stopped: threading.Event):
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="douyin-source")
        self.wake = wake
        self.stopped = stopped
        self.room = DouyinClient(headers=client._session_headers, access=client.access)
        self.schedule = SourceSchedule(client, self.pool, wake, stopped)
        self.mobile = SessionDiscovery(self.schedule, DouyinClient(headers=client._session_headers, access=client.access))
        self.mobile.client._adapter.schedule = self.schedule
        self.mobile.client._adapter.enable_idle_cleanup()
        if client.session_seed:
            self.mobile.seed(*client.session_seed)
            client.session_seed = None
        self.pending = self.schedule.pending
        self.render: Future | None = None
        self.next_render = 0.0
        self.last_render = float("-inf")
        self.missing: dict[str, int] = {}
        self.rejected: dict[str, float] = {}
        self.hints: tuple[str, ...] = ()
        self.save: tuple[str, str] | None = None
        self.forget: tuple[str, str] | None = None

    def close(self) -> None:
        self.pool.shutdown(wait=True)
        self.mobile.client.close()
        self.room.close()

    def discover(self, uid: str, now: float) -> None:
        def paused():
            access = self.schedule.access
            at = self.schedule.clock()
            return bool(access.rate_limit(at) or access.paused(API, at) or access.paused(ROOM, at))

        if self.render is not None or self.stopped.is_set() or now < self.next_render or paused():
            return
        self.next_render = now + 1800
        self.last_render = now
        self.render = self.pool.submit(copy_context().run, discover_profile, uid, self.stopped, paused)

        def ready(future):
            if not future.cancelled() and not future.exception() and future.result() and not self.stopped.is_set():
                self.wake()

        self.render.add_done_callback(ready)

    def candidate(self, now: float) -> str:
        if self.render is not None and self.render.done():
            completed, self.render = self.render, None
            if not completed.cancelled() and not completed.exception():
                hints = completed.result()
                if hints is None:  # Interrupted before launch, no browser attempt to throttle.
                    self.next_render = now + self.schedule.access.rate_limit(now)
                else:
                    self.hints = tuple(dict.fromkeys((*self.hints, *hints)))[:6]
        self.rejected = {k: end for k, end in self.rejected.items() if now < end}
        return next((k for k in self.hints if k not in self.rejected), "")

    def completed_room(self) -> tuple[str, DetectionEvidence] | None:
        """Consume only ownership evidence left over when a live profile won."""
        future = self.pending.get("room_page")
        if future is None or not future.done():
            return None
        del self.pending["room_page"]
        if self.schedule.key and not future.cancelled() and not future.exception():
            return self.schedule.key, future.result()[0]
        return None


class _PollingAdapter(HTTPAdapter):
    """Recheck stop and shared cooldown on each send, including automatic redirects."""

    schedule: SourceSchedule | None = None
    _last_use: dict[str, float] | None = None

    def enable_idle_cleanup(self) -> None:
        """Only for the dedicated mobile adapter, serialized through ShareGate."""
        self._last_use = {}

    def check_active(self) -> None:
        if self.schedule is not None:
            if self.schedule.stopped.is_set():
                raise ProfileAccessError("监控任务已停止", "cancelled")
            remaining = self.schedule.access.rate_limit(self.schedule.clock())
            if remaining:
                raise ProfileAccessError("抖音请求频率受限，稍后重试", "rate_limited", remaining)

    def send(self, request, **kwargs):
        self.check_active()
        if self._last_use is not None and self.schedule is not None:
            # A category GET does not keep the share host's socket alive. The
            # gate holds the preceding job through response-body consumption.
            host = urlparse(request.url).netloc
            previous = self._last_use.get(host)
            if previous is not None and self.schedule.clock() - previous >= 90:
                self.close()  # Drop both pools, retaining session cookies and headers.
                self._last_use.clear()
                self.check_active()
            try:
                response = super().send(request, **kwargs)
            finally:
                self._last_use[host] = self.schedule.clock()
        else:
            response = super().send(request, **kwargs)
        if self.schedule is not None and response.status_code == 429:
            self.schedule.access.rate_limit(self.schedule.clock(), _rate_limit_seconds(response))
        return response


def _page_is_trusted(html: str, final_url: str, sec_uid: str) -> bool:
    parsed = urlparse(final_url)
    if parsed.scheme != "https" or parsed.hostname not in (
        "www.douyin.com", "douyin.com", "www.iesdouyin.com", "iesdouyin.com",
    ):
        return False
    return (
        parsed.path.rstrip("/") in (f"/user/{sec_uid}", f"/share/user/{sec_uid}")
        and not _ROOM_CHALLENGE.search(html)
        and "captcha" not in html[:20000].lower()
        and len(set(_RE_ROOM_ID_LIVE.findall(html))) <= 1
        and len(set(_RE_ROOM_ID_REFLOW.findall(html))) <= 1
    )


def _read_page_user(result: Dict[str, Any], html: str, sec_uid: str) -> None:
    """Read known profile containers only, never page text or recommendation lists."""
    for pattern in (_RE_RENDER_DATA, _RE_INITIAL_STATE_SCRIPT, _RE_INITIAL_STATE_BARE,
                    _RE_WINDOW_DATA, _RE_NEXT_DATA, _RE_PACE_F):
        match = pattern.search(html)
        if not match:
            continue
        raw = match.group(1)
        data = json.loads(unquote(raw) if pattern is _RE_RENDER_DATA else raw)
        for root in data if isinstance(data, list) else [data]:
            if not api_success(root):
                continue
            props = root.get("props")
            page = None
            if isinstance(props, dict):
                page = props.get("pageProps") or props.get("page_props")
            for container in (root.get("app"), page, root):
                if not isinstance(container, dict):
                    continue
                profile = container.get("profile")
                user = (container.get("userInfo") or container.get("user") or container.get("authorInfo")
                        or (profile.get("user", profile) if isinstance(profile, dict) else None))
                if isinstance(user, dict) and isinstance(user.get("user"), dict):
                    user = user["user"]
                if not user and container.get("sec_uid") == sec_uid:
                    user = container
                if not isinstance(user, dict) or not user:
                    continue
                room = root.get("room") or root.get("live_room") or root.get("roomInfo")
                read_user(result, user, sec_uid, page_room=room)
                if result["is_live"] and not result["room_id"]:
                    reflow = _RE_ROOM_ID_REFLOW.search(html)
                    if reflow:
                        result["room_id"] = room_number(reflow[1])
                return


# Default browser-like headers
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Sec-Ch-Ua": (
        '"Chromium";v="142", "Google Chrome";v="142", "Not=A?Brand";v="99"'
    ),
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}


def compact_log_preview(value: Any, limit: int = 240) -> str:
    """Return a bounded single-line preview for persistent and GUI logs."""
    return " ".join(str(value or "").split())[:limit].rstrip()


RUNTIME_DIR = str(BASE_DIR)
DEBUG_DIR = os.path.join(RUNTIME_DIR, "debug_dumps")


class DouyinClient:
    """Client for checking Douyin user live status."""

    def __init__(
        self, headers: Optional[Dict[str, str]] = None, debug: bool = False, *,
        room_cache: Optional[RoomCache] = None, access: Optional[DouyinAccess] = None,
    ):
        self._session_headers = dict(headers or DEFAULT_HEADERS)
        self._continuous: _ContinuousChecks | None = None
        self.session = self._build_session()

        self._cached_room_id: str = ""
        self.session_seed: tuple[str, str, str] | None = None
        self._resolved_web_room: tuple[str, str] = ("", "")
        self.on_room_revoked: Optional[Callable[[str], None]] = None
        self._candidate_web_room: tuple[str, str] = ("", "")
        self._cached_user_info: Dict[str, Any] = {}
        self._cookies_initialized = False
        self._last_auth_refresh_at = float("-inf")
        self._ies_share_url: str = ""
        # Short-link redirects are stable during one monitor run. Caching the
        # target avoids repeated HEAD requests on every polling round.
        self._resolved_url_cache: Dict[str, str] = {}
        self._profile_html_cache: Dict[str, str] = {}
        self._profile_final_url_cache: Dict[str, str] = {}
        self.room_cache = room_cache if room_cache is not None else RoomCache()
        self.access = access if access is not None else DouyinAccess()
        self._review = _Review()
        self._last_http: tuple[Optional[int], Optional[int]] = (None, None)
        self._monotonic = time.monotonic
        self.debug = debug

        if self.debug:
            os.makedirs(DEBUG_DIR, exist_ok=True)
            logger.info(f"[DEBUG] 调试输出目录: {DEBUG_DIR}")

    def _build_session(self) -> requests.Session:
        """Create one isolated, bounded HTTP session for this streamer."""
        session = requests.Session()
        session.headers.update(self._session_headers)
        # Disable system proxy — on some Windows machines, stray proxy settings
        # (e.g. HTTP_PROXY env var, IE proxy config) cause connection refused
        # errors even when no proxy is actually running.
        session.trust_env = False
        session.proxies = {"http": None, "https": None}

        # Shrink the connection pool — we hit at most 2 hosts concurrently
        # (douyin.com + live.douyin.com).  Default is 10 per host.
        adapter = self._adapter = _PollingAdapter(
            pool_connections=_POOL_CONNECTIONS,
            pool_maxsize=_POOL_MAXSIZE,
        )
        if self._continuous is not None:  # Rebuilt profile session
            adapter.schedule = self._continuous.schedule
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        return session

    def _refresh_auth_session(self) -> bool:
        """Rebuild only this streamer's rejected session, with a cooldown."""
        now = time.monotonic()
        elapsed = now - self._last_auth_refresh_at
        if elapsed < _AUTH_REFRESH_COOLDOWN_SECONDS:
            logger.warning(
                "[API检测] 会话刚刷新过，跳过重复刷新 "
                f"(cooldown={_AUTH_REFRESH_COOLDOWN_SECONDS:.0f}s)"
            )
            return False

        self._last_auth_refresh_at = now
        previous_session = self.session
        self.session = self._build_session()
        self._cookies_initialized = False
        try:
            previous_session.close()
        except (AttributeError, OSError):
            pass
        logger.info("[API检测] 响应为空或不是 JSON，正在重建当前主播会话")
        self._ensure_cookies()
        return True

    def enable_continuous(self, wake: Callable[[], None], stopped: threading.Event) -> None:
        if self._continuous is None:
            self._continuous = _ContinuousChecks(self, wake, stopped)
            self._adapter.schedule = self._continuous.room._adapter.schedule = self._continuous.schedule

    def flush_room(self) -> None:
        """Do not put an atomic cache write ahead of a live notification."""
        poll = self._continuous
        if not poll:
            return
        options = {"executor": poll.pool} if poll.schedule.interval else {}
        if poll.forget:
            pending, poll.forget = poll.forget, None
            self.room_cache.forget(*pending, **options)
        if poll.save:
            pending, poll.save = poll.save, None
            if not poll.stopped.is_set():
                self.room_cache.remember(*pending, **options)

    def _record_room(self, sec_uid: str, key: str, room: DetectionEvidence,
                     poll: _ContinuousChecks | None, now: float) -> None:
        """Only the polling thread may trust or revoke a room, including late results."""
        mismatch = room.reason == "room_identity_mismatch"
        missing = room.reason in {"room_identity_missing", "room_not_unique_or_missing"}
        if poll and missing:
            poll.missing[key] = poll.missing.get(key, 0) + 1
        if mismatch or (poll and missing and poll.missing[key] >= 2):
            self._resolved_web_room = self._candidate_web_room = ("", "")
            if self.on_room_revoked:
                self.on_room_revoked(sec_uid)
            room.result["discard_web_rid"] = True
            if poll:
                poll.rejected[key] = now + 1800
                poll.forget = (sec_uid, key)
                poll.missing.pop(key, None)
                poll.hints = tuple(k for k in poll.hints if k != key)
                # Loss of a known address warrants fresh metadata. Bound browser
                # launches even if a profile keeps supplying broken addresses.
                poll.next_render = min(poll.next_render, poll.last_render + 60)
            else:
                self.room_cache.forget(sec_uid, key)
        elif room.decision is not LiveDecision.UNKNOWN:
            self._candidate_web_room = ("", "")
            self._resolved_web_room = (sec_uid, key)
            room.result["verified_web_rid"] = key
            if poll:
                poll.missing.pop(key, None)
                poll.save = (sec_uid, key)
            else:
                self.room_cache.remember(sec_uid, key)
        elif poll and (missing or room.result.get("error_kind") == "parse"):
            poll.rejected[key] = now + 300

    def close(self) -> None:
        """Release pooled connections owned by this client."""
        if self._continuous is not None:
            self._continuous.close()
            self._continuous = None
        session = getattr(self, "session", None)
        if session is not None:
            try:
                session.close()
            finally:
                self.session = None

    @staticmethod
    def _validate_redirect_target(url: str) -> str:
        """Reject redirect targets that could escape trusted public HTTPS hosts."""
        parsed = urlparse(url)
        hostname = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme != "https":
            raise ProfileLinkError("抖音链接重定向必须使用 HTTPS")
        if parsed.username is not None or parsed.password is not None:
            raise ProfileLinkError("抖音链接不能包含账号凭据")
        if parsed.port not in (None, 443):
            raise ProfileLinkError("抖音链接重定向只能使用标准 HTTPS 端口")
        if not any(
            hostname == domain or hostname.endswith(f".{domain}")
            for domain in _ALLOWED_REDIRECT_DOMAINS
        ):
            raise ProfileLinkError("抖音链接重定向到了不受信任的域名")
        try:
            addresses = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ProfileDNSError("DNS 域名解析失败，暂时无法验证抖音链接的公网地址") from exc
        if not addresses:
            raise ProfileDNSError("DNS 未返回可验证的地址")
        for address in {item[4][0] for item in addresses}:
            ip = ipaddress.ip_address(address.split("%", 1)[0])
            if not ip.is_global:
                raise ProfileLinkError("抖音链接不能指向非公网地址")
        return parsed.geturl()

    def _dump_debug(self, name: str, content: str, is_json: bool = False) -> None:
        """Save raw response to disk for debugging."""
        if not self.debug:
            return
        try:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            safe_name = re.sub(r'[^a-zA-Z0-9_-]', '_', name)
            filename = f"{timestamp}_{safe_name}"
            if is_json:
                filename += ".json"
                filepath = os.path.join(DEBUG_DIR, filename)
                with open(filepath, "w", encoding="utf-8") as f:
                    if isinstance(content, str):
                        try:
                            data = json.loads(content)
                            json.dump(data, f, ensure_ascii=False, indent=2)
                        except (json.JSONDecodeError, TypeError):
                            f.write(content)
                    else:
                        json.dump(content, f, ensure_ascii=False, indent=2)
            else:
                filename += ".html"
                filepath = os.path.join(DEBUG_DIR, filename)
                with open(filepath, "w", encoding="utf-8") as f:
                    f.write(content)
            logger.info(f"[DEBUG] 已保存: {filepath} ({len(content)} bytes)")
        except Exception as e:
            logger.warning(f"[DEBUG] 保存失败: {e}")

    def _cache_profile_html(self, url: str, html: str) -> None:
        """Cache profile page HTML.  Evicts oldest entry on overflow."""
        if len(self._profile_html_cache) >= _MAX_HTML_CACHE_SIZE:
            oldest = next(iter(self._profile_html_cache))
            del self._profile_html_cache[oldest]
        self._profile_html_cache[url] = html

    def _observe_response(self, response) -> None:
        """Keep only HTTP metadata for the current strategy. Never log response bodies."""
        body = getattr(response, "content", None)
        size = len(body) if isinstance(body, bytes) else len(response.text.encode("utf-8"))
        self._last_http = (response.status_code, size)

    def _get_profile_page(self, sec_uid: str) -> tuple[str, str, bool]:
        """Fetch a profile once per polling round and classify its safety."""
        url = f"https://www.douyin.com/user/{sec_uid}"
        if url not in self._profile_html_cache:
            resp = self.session.get(
                url,
                timeout=15,
                allow_redirects=True,
                headers={
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                },
            )
            self._observe_response(resp)
            resp.raise_for_status()
            if resp.status_code != 200:
                return "", resp.url, False
            self._cache_profile_html(url, resp.text)
            self._profile_final_url_cache[url] = resp.url
        html = self._profile_html_cache[url]
        final_url = self._profile_final_url_cache.get(url, url)
        trustworthy = len(html) >= 5000 and _page_is_trusted(html, final_url, sec_uid)
        render_match = _RE_RENDER_DATA.search(html)
        if render_match:
            try:
                json.loads(unquote(render_match.group(1)))
            except (json.JSONDecodeError, TypeError):
                trustworthy = False
        return html, final_url, trustworthy

    @staticmethod
    def _evidence(result: Dict[str, Any]) -> DetectionEvidence:
        """Normalize a strategy's legacy dictionary into tri-state evidence."""
        method = str(result.get("method") or "unknown")
        decision = LiveDecision.UNKNOWN
        if not result.get("error") and not result.get("indeterminate"):
            if result.get("is_live") is True and result.get("determined") is True:
                decision = LiveDecision.LIVE
            elif result.get("is_live") is False and result.get("determined") is True:
                decision = LiveDecision.OFFLINE
        return DetectionEvidence(
            decision=decision,
            method=method,
            result=result,
            reason=str(result.get("error") or ""),
        )

    @staticmethod
    def _finish_result(
        result: Dict[str, Any], methods_tried: list[str]
    ) -> Dict[str, Any]:
        finished = dict(result)
        finished["methods_tried"] = list(methods_tried)
        finished["timestamp"] = time.time()
        return finished

    def _ensure_cookies(self) -> bool:
        """Initialize anonymous cookies once and let the session handle updates."""
        if self._cookies_initialized or "ttwid" in self.session.cookies:
            return "ttwid" in self.session.cookies

        try:
            logger.info("获取初始 Cookie...")

            resp = self.session.get(
                "https://live.douyin.com",
                timeout=15,
                allow_redirects=True,
            )
            resp.raise_for_status()
            cookie_names = sorted(self.session.cookies.keys())
            logger.debug(
                "Cookie names=%s, ttwid=%s",
                cookie_names,
                "present" if "ttwid" in self.session.cookies else "absent",
            )

            # Step 2: Also visit douyin.com for any additional cookies
            if "ttwid" not in self.session.cookies:
                resp2 = self.session.get(
                    "https://www.douyin.com",
                    timeout=15,
                    allow_redirects=True,
                )
                resp2.raise_for_status()
                # Extract ttwid from response if still not set
                if "ttwid" not in self.session.cookies:
                    ttwid_match = _RE_TTWID.search(resp2.text[:50000])
                    if ttwid_match:
                        self.session.cookies.set(
                            "ttwid",
                            ttwid_match.group(1),
                            domain=".douyin.com",
                        )

            if "ttwid" in self.session.cookies:
                logger.info("Cookie 初始化完成 (已获取 ttwid)")
            else:
                logger.warning(
                    "Cookie 初始化完成 (未获取到 ttwid) — API 检测可能失效"
                )

            self._cookies_initialized = True
            return "ttwid" in self.session.cookies
        except Exception as e:
            logger.warning(
                "Cookie 初始化失败 (%s)，API 检测可能失效", type(e).__name__
            )
            # Resume an interrupted bootstrap once the shared 429 expires.
            self._cookies_initialized = not (self._continuous and self.access.rate_limit(self._monotonic()))
            return False

    def resolve_short_link(self, short_url: str) -> str:
        """
        Resolve a v.douyin.com short link to the full user profile URL.

        Args:
            short_url: Short Douyin link (e.g., https://v.douyin.com/xxx/)

        Returns:
            Full profile URL or live stream URL
        """
        # Canonical URLs already contain the full identity. HEAD often returns 404.
        if re.fullmatch(r"https://www\.douyin\.com/user/[A-Za-z0-9_-]{1,256}/?(?:\?[^\s]*)?", short_url):
            return short_url
        cached_url = self._resolved_url_cache.get(short_url)
        if cached_url:
            self.extract_sec_uid(cached_url)
            room_match = _RE_ROOM_ID_REFLOW.search(urlparse(cached_url).path)
            if room_match:
                self._cached_room_id = room_match.group(1)
            if "iesdouyin.com/share/user/" in cached_url:
                self._ies_share_url = cached_url
            logger.debug("short link redirect reused from cache")
            return cached_url
        if str(short_url).startswith("http://"):
            short_url = "https://" + str(short_url)[len("http://"):]
        logger.info("解析短链接")

        try:
            final_url = self._validate_redirect_target(short_url)
            for redirect_count in range(_MAX_REDIRECTS + 1):
                resp = self.session.head(
                    final_url,
                    timeout=15,
                    allow_redirects=False,
                )
                code = resp.status_code
                if code == 429:
                    raise ProfileAccessError("抖音请求频率受限", "rate_limited", _rate_limit_seconds(resp))
                if code in (401, 403, 412):
                    raise ProfileAccessError("抖音暂时限制访问分享链接", "restricted")
                if code >= 500 or code == 408:
                    raise ProfileAccessError("抖音分享链接服务暂时不可用", "network")
                if not resp.is_redirect:
                    # A canonical profile may reject HEAD despite having a valid identity.
                    if not self.extract_sec_uid(final_url) and urlparse(final_url).hostname != "live.douyin.com":
                        if code in (404, 410):
                            raise ProfileLinkError("抖音分享链接无效或已过期")
                        raise ProfileAccessError("抖音分享链接暂未返回主播地址", "parse")
                    break
                if redirect_count >= _MAX_REDIRECTS:
                    raise ValueError("抖音链接重定向次数过多")
                location = resp.headers.get("Location", "")
                if not location:
                    raise ValueError("抖音链接重定向缺少目标地址")
                final_url = self._validate_redirect_target(
                    urljoin(final_url, location)
                )
            else:  # pragma: no cover - loop always exits or raises
                raise ValueError("抖音链接重定向次数过多")
            self._resolved_url_cache[short_url] = final_url
            logger.debug("短链接解析成功")

            # Extract sec_uid from the URL
            self.extract_sec_uid(final_url)

            # Detect if this is a live stream share link
            if "webcast.amemv.com" in final_url or "webcast" in final_url:
                logger.info("检测到直播分享链接!")
                # Extract room_id from /reflow/{room_id}
                room_match = _RE_ROOM_ID_REFLOW.search(urlparse(final_url).path)
                if room_match:
                    self._cached_room_id = room_match.group(1)
                    logger.debug("已提取内部场次号")
            # Save the IES share URL for later use
            if "iesdouyin.com/share/user/" in final_url:
                self._ies_share_url = final_url
                logger.info("保存IES分享页URL")

            return final_url
        except Exception as e:
            logger.error("短链接解析失败 (%s)", type(e).__name__)
            raise

    @staticmethod
    def _room_infos_from_html(html: str) -> list[Dict[str, Any]]:
        """Decode room-store JSON without executing page scripts or scanning accounts."""
        roots = []
        render = _RE_RENDER_DATA.search(html)
        if render:
            try:
                roots.append(json.loads(unquote(render.group(1))))
            except (json.JSONDecodeError, ValueError, RecursionError):
                pass
        decoder = json.JSONDecoder()
        for script in _RE_SCRIPT_TAGS.findall(html):
            for marker in re.finditer(r'self\.__pace_f\.push\s*\(', script):
                try:
                    event, _end = decoder.raw_decode(script[marker.end():].lstrip())
                    if not isinstance(event, list) or len(event) < 2 or not isinstance(event[1], str):
                        continue
                    payload = event[1].split(":", 1)[-1]
                    roots.append(json.loads(payload))
                except (json.JSONDecodeError, ValueError, RecursionError):
                    continue
        rooms = []
        while roots:
            item = roots.pop()
            if isinstance(item, list):
                roots.extend(item)
            elif isinstance(item, dict):
                state = item.get("state", item)
                store = state.get("roomStore") if isinstance(state, dict) else None
                room = store.get("roomInfo") if isinstance(store, dict) else None
                if isinstance(room, dict):
                    rooms.append(room)
                else:
                    roots.extend(value for value in item.values() if isinstance(value, (dict, list)))
        return rooms

    def _get_live_room_page(self, url: str) -> str:
        """Fetch one public room page with bounded size, time and trusted redirects."""
        deadline = self._monotonic() + _ROOM_PAGE_BUDGET_SECONDS
        for hop in range(_MAX_REDIRECTS + 1):
            self._adapter.check_active()  # Redirect validation itself performs DNS.
            url = self._validate_redirect_target(url)
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                raise requests.Timeout("抖音直播间解析超过时限")
            timeout = max(0.05, min(5.0, remaining / 2))
            with self.session.get(url, stream=True, allow_redirects=False,
                                  timeout=(timeout, timeout)) as response:
                code = response.status_code
                self._last_http = (code, None)
                if code == 429:
                    cooldown = _rate_limit_seconds(response)
                    raise ProfileAccessError("抖音请求频率受限，稍后重试", "rate_limited", cooldown)
                if code in {401, 403, 412}:
                    raise ProfileAccessError("抖音暂时限制匿名访问", "restricted")
                if code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("Location", "")
                    if hop == _MAX_REDIRECTS or not location:
                        raise ProfileAccessError("抖音直播间重定向无法完成")
                    url = urljoin(url, location)
                    if re.search(r'/(?:login|passport|captcha|verify)(?:[/?]|$)', urlparse(url).path, re.I):
                        raise ProfileAccessError("抖音要求登录或安全验证", "restricted")
                    continue
                if code == 404:
                    raise ProfileAccessError("暂时无法读取抖音直播间")
                if code >= 400:
                    raise ProfileAccessError("抖音直播间服务请求失败", "network")
                response.raise_for_status()
                chunks = []
                size = 0
                for chunk in response.iter_content(chunk_size=16384):
                    if self._monotonic() >= deadline:
                        raise requests.Timeout("抖音直播间解析超过时限")
                    size += len(chunk)
                    if size > _MAX_ROOM_PAGE_BYTES:
                        raise ProfileAccessError("抖音直播间响应超过大小限制")
                    chunks.append(chunk)
                self._last_http = (code, size)
                html = b"".join(chunks).decode("utf-8-sig", errors="replace")
            if _ROOM_CHALLENGE.search(html):
                raise ProfileAccessError("抖音要求登录或安全验证", "restricted")
            return html
        raise ProfileAccessError("抖音直播间解析无法完成")

    def resolve_live_room_url(self, url: str) -> Dict[str, str]:
        """Resolve a public web room to its stable anchor identity within one budget."""
        parsed = urlparse(url)
        if (parsed.hostname != "live.douyin.com" or parsed.params
                or not re.fullmatch(r"/[^/]+/?", parsed.path) or not web_room_key(parsed.path.strip("/"))):
            raise ProfileLinkError("请填写完整的抖音直播间链接")
        expected_web_rid = parsed.path.strip("/")
        if self.access.paused("room_page", self._monotonic()):
            raise ProfileAccessError("抖音直播间暂时限制匿名访问", "restricted")
        try:
            html = self._get_live_room_page(url)
        except ProfileAccessError as exc:
            if exc.error_kind == "restricted":
                self.access.observe("room_page", self._monotonic(), restricted=True, verified=False)
            raise
        rooms = [info for info in self._room_infos_from_html(html)
                 if web_room_key(info.get("web_rid")) == expected_web_rid]
        if len(rooms) != 1:
            raise ProfileAccessError("抖音直播间暂未提供唯一主播身份")
        sec_uid, error = room_identity(rooms[0])
        if error:
            raise ProfileAccessError("抖音直播间暂未提供唯一主播身份")
        nickname = str(rooms[0]["anchor"].get("nickname") or "")
        self.access.observe("room_page", self._monotonic(), restricted=False, verified=True)
        self._candidate_web_room = ("", "")
        self._resolved_web_room = (sec_uid, expected_web_rid)
        room = rooms[0].get("room")
        if isinstance(room, dict) and room_state(room.get("status")) is True:
            session = first_room_number(room.get("id_str"), room.get("id"), rooms[0].get("roomId"))
            self.session_seed = (sec_uid, session, expected_web_rid)
        self.room_cache.remember(sec_uid, expected_web_rid)
        return {"sec_uid": sec_uid, "nickname": nickname, "web_rid": expected_web_rid,
                "url": f"https://www.douyin.com/user/{sec_uid}"}

    def extract_sec_uid(self, url: str) -> str:
        return profile_identity(url)

    def check_live_by_html(self, sec_uid: str) -> Dict[str, Any]:
        """Read the requested profile's structured live state."""
        result = self._empty_result("html")
        try:
            html, _, trustworthy = self._get_profile_page(sec_uid)
            if not trustworthy:
                result["error"] = "profile_page_untrusted"
                return result
            _read_page_user(result, html, sec_uid)
            if not result["determined"]:
                self._dump_debug("html_parse_failed", html)
        except requests.RequestException as exc:
            result["error"] = failure_reason(exc)
        except (ValueError, TypeError, RecursionError):
            result["error"] = "profile_page_parse_error"
        return result

    @staticmethod
    def _empty_result(method: str) -> Dict[str, Any]:
        return {"is_live": False, "determined": False, "method": method,
                "room_id": "", "title": "", "nickname": ""}

    def check_live_by_iesdouyin_api(self, sec_uid: str) -> Dict[str, Any]:
        """Read the IES profile API without inferring offline from an empty user."""
        result = self._empty_result("iesdouyin_api")
        try:
            resp = self.session.get(
                "https://www.iesdouyin.com/web/api/v2/user/info/",
                params={"sec_uid": sec_uid}, timeout=15,
                headers={
                    "Referer": f"https://www.iesdouyin.com/share/user/{sec_uid}",
                    "Accept": "application/json, text/plain, */*",
                },
            )
            self._observe_response(resp)
            if resp.status_code == 200:
                data = resp.json()
                self._dump_debug("ies_api_response", data, is_json=True)
                if api_success(data, require_code=True):
                    read_user(result, data.get("user_info") or data.get("user"), sec_uid)
        except requests.RequestException as exc:
            result["error"] = failure_reason(exc)
        except (ValueError, TypeError, RecursionError):
            result["error"] = "ies_api_parse_error"
        return result

    def check_live_by_api(self, sec_uid: str) -> Dict[str, Any]:
        """Retry one unreadable profile response after a successful session reset."""
        try:
            result = self._profile_attempt(sec_uid)
            if result.get("error") in ("profile_api_non_json_response", "profile_api_empty_response"):
                self._adapter.check_active()
                logger.debug("[api] 首次请求 %s HTTP=%s bytes=%s", result["error"], *self._last_http)
                if self._refresh_auth_session():
                    self._last_http = (None, None)
                    result = self._profile_attempt(sec_uid)
                    result["retries"] = 1
        except ProfileAccessError as exc:
            result = dict(self._empty_result("api"), error=exc.error_kind, error_kind=exc.error_kind,
                          cooldown=exc.cooldown)
        return result

    def _profile_attempt(self, sec_uid: str) -> Dict[str, Any]:
        result = self._empty_result("api")
        try:
            # Keep the anonymous session stable across polls. A fresh random
            # token on each request can replace a server-issued cookie.
            logger.debug("[API检测] 请求用户资料")
            resp = self.session.get(
                "https://www.douyin.com/aweme/v1/web/user/profile/other/",
                params={"device_platform": "webapp", "aid": "6383", "sec_user_id": sec_uid},
                headers={
                    "Referer": f"https://www.douyin.com/user/{sec_uid}",
                    "Accept": "application/json",
                },
                timeout=15, allow_redirects=False,
            )
            self._observe_response(resp)
            if resp.status_code != 200:
                result["error"] = "profile_api_status_error"
                if resp.status_code == 429:
                    result["error_kind"] = "rate_limited"
                    result["cooldown"] = _rate_limit_seconds(resp)
                elif resp.status_code in (301, 302, 303, 307, 308, 401, 403, 412):
                    result["error_kind"] = "restricted"
                return result
            try:
                data = resp.json()
            except ValueError:
                if not resp.text.strip():
                    result.update(error="profile_api_empty_response", error_kind="empty_response")
                elif _ROOM_CHALLENGE.search(resp.text):
                    result.update(error="profile_api_challenge", error_kind="restricted")
                else:
                    result["error"] = "profile_api_non_json_response"
                return result

            self._dump_debug("api_response", data, is_json=True)
            if api_access_restricted(data):
                result.update(error="profile_api_challenge", error_kind="restricted")
                return result
            if not api_success(data, require_code=True):
                result["error"] = "profile_api_status_error"
                return result
            user_data = data.get("user")
            if not isinstance(user_data, dict) or not user_data:
                result["error"] = "profile_api_missing_user"
                return result
            if user_data.get("sec_uid") != sec_uid:
                result["error"] = "profile_identity_unconfirmed"
                return result
            read_user(result, user_data, sec_uid)
            hints = profile_room_hints(user_data, sec_uid)
            if hints:
                result["room_hints"] = hints
            # A missing flag, room number or empty room never proves offline.
            if "live_status" not in user_data or not result["determined"]:
                result["determined"] = result["is_live"] = False
                result["error"] = ("profile_status_missing" if "live_status" not in user_data
                                   else "profile_status_invalid_or_conflicting")

            # Also check live_commerce info
            live_commerce = user_data.get("live_commerce_info", {}) or user_data.get(
                "live_agreement", {}
            )
            if isinstance(live_commerce, dict) and live_commerce.get(
                "has_live_product"
            ):
                result["has_products"] = True

        except requests.RequestException as exc:
            result["error"] = failure_reason(exc)
            result["error_kind"] = "network"
        except (ValueError, TypeError, RecursionError, KeyError):
            result["error"] = "profile_api_parse_error"

        return result

    def check_live_by_iesdouyin_share_page(self, sec_uid: str) -> Dict[str, Any]:
        """Read the IES share page's structured profile, excluding challenge pages."""
        result = self._empty_result("ies_share")
        try:
            resp = self.session.get(
                f"https://www.iesdouyin.com/share/user/{sec_uid}",
                timeout=15, allow_redirects=True,
                headers={
                    "Referer": "https://www.iesdouyin.com/",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                },
            )
            self._observe_response(resp)
            html = resp.text
            if resp.status_code != 200 or not _page_is_trusted(html, resp.url, sec_uid):
                result["error"] = "ies_share_untrusted"
                return result
            _read_page_user(result, html, sec_uid)
            if not result["determined"]:
                self._dump_debug("ies_share_parse_failed", html)
        except requests.RequestException as exc:
            result["error"] = failure_reason(exc)
        except (ValueError, TypeError, RecursionError):
            result["error"] = "ies_share_parse_error"
        return result

    def check_live_by_webcast_api(self, sec_uid: str) -> Dict[str, Any]:
        """Read Webcast user information once, without an unscoped room lookup."""
        result = self._empty_result("webcast_api")
        try:
            resp = self.session.get(
                "https://live.douyin.com/webcast/user/info/",
                params={
                    "sec_user_id": sec_uid,
                    "version_code": "170400",
                    "webcast_sdk_version": "2.0.0",
                    "device_platform": "web",
                },
                timeout=15,
                headers={
                    "Referer": "https://live.douyin.com/",
                    "Accept": "application/json, text/plain, */*",
                },
            )
            self._observe_response(resp)
            if resp.status_code == 200:
                data = resp.json()
                self._dump_debug("webcast_api_response", data, is_json=True)
                if api_success(data):
                    read_user(result, data.get("data") or data.get("user"), sec_uid, webcast=True)
        except requests.RequestException as exc:
            result["error"] = failure_reason(exc)
        except (ValueError, TypeError, RecursionError):
            result["error"] = "webcast_api_parse_error"
        return result

    def check_live_by_room_page(
        self, web_rid: str, expected_sec_uid: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Check only the requested web room's structured state and internal ID."""
        result = {"is_live": False, "room_id": "", "web_rid": web_rid,
                  "title": "", "nickname": "", "method": "room_page", "determined": False}
        if not web_room_key(web_rid):
            return result
        try:
            html = self._get_live_room_page(f"https://live.douyin.com/{web_rid}")
            rooms = [room for room in self._room_infos_from_html(html)
                     if str(room.get("web_rid") or "") == str(web_rid)]
            if len(rooms) != 1:
                # Duplicate stores cannot establish status. A contradictory
                # identity still invalidates the previously trusted link.
                mismatch = any(room_identity(info, expected_sec_uid)[1] == "room_identity_mismatch"
                               for info in rooms)
                result["error"] = "room_identity_mismatch" if mismatch else "room_not_unique_or_missing"
                return result
            info = rooms[0]
            anchor = info.get("anchor")
            _identity, error = room_identity(info, expected_sec_uid)
            if error:
                result["error"] = error
                return result
            result["verified_web_rid"] = web_rid
            room = info.get("room")
            if not isinstance(room, dict):
                return result
            if isinstance(anchor, dict):
                result["nickname"] = str(anchor.get("nickname") or "")
            result["room_id"] = first_room_number(room.get("id_str"), room.get("id"), info.get("roomId"))
            result["title"] = str(room.get("title") or "")
            result["status_fields"] = ["room.status"] if "status" in room else []
            state = room_state(room.get("status"))
            result["determined"] = state is not None
            result["is_live"] = state is True
            if state is None:
                result["error"] = "room_status_unknown"
        except (requests.RequestException, ProfileAccessError) as exc:
            result["error"] = str(exc) if isinstance(exc, ProfileAccessError) else failure_reason(exc)
            result["error_kind"] = getattr(exc, "error_kind", "network")
            if getattr(exc, "cooldown", 0):
                result["cooldown"] = exc.cooldown
            logger.warning("[直播间检测] 请求暂时失败 (%s)", type(exc).__name__)
        except (ValueError, RecursionError):
            # A rejected redirect invalidates this optional source, not the
            # original profile. The explicit URL resolver still rejects it.
            result["error"] = "room_page_untrusted"
            result["error_kind"] = "parse"
        return result

    @staticmethod
    def webcast_user_query(sec_uid: str) -> dict:
        """Keep the standalone comparison and the seven-source diagnostic on one request format."""
        return {
            "url": "https://live.douyin.com/webcast/room/info_by_user/",
            "params": {
                "sec_user_id": sec_uid,
                "version_code": "170400",
                "device_platform": "web",
                "webcast_sdk_version": "2.5.0",
                "cookie_enabled": "true",
                "screen_width": "1920",
                "screen_height": "1080",
                "browser_language": "zh-CN",
                "browser_platform": "Win32",
                "browser_name": "Chrome",
                "browser_version": "120.0.0.0",
                "browser_online": "true",
            },
            "headers": {
                "Referer": "https://live.douyin.com/",
                "Accept": "application/json, text/plain, */*",
            },
        }

    def check_live_by_webcast_info_by_user(self, sec_uid: str) -> Dict[str, Any]:
        """Check the requested user's Webcast room, requiring an explicit room status."""
        result = self._empty_result("webcast_info_by_user")
        try:
            logger.debug("[Webcast info_by_user] 查询房间状态")
            query = self.webcast_user_query(sec_uid)
            resp = self.session.get(query["url"], params=query["params"], headers=query["headers"], timeout=15)

            self._observe_response(resp)
            if resp.status_code != 200:
                return result
            data = resp.json()
            self._dump_debug("webcast_info_by_user", data, is_json=True)
            if not api_success(data):
                return result
            body = data.get("data", data)
            if not isinstance(body, dict):
                return result
            room = body.get("room", body)
            if not isinstance(room, dict):
                return result
            for identity in (body, room, body.get("owner"), body.get("user"),
                             room.get("owner"), room.get("anchor")):
                if isinstance(identity, dict) and identity.get("sec_uid", sec_uid) != sec_uid:
                    return result
            owner = room.get("owner") or body.get("owner") or body.get("user")
            if isinstance(owner, dict):
                result["nickname"] = str(owner.get("nickname") or "")
            result["room_id"] = room_number(
                room.get("room_id") or room.get("id_str") or body.get("room_id") or body.get("id_str")
            )
            web_rid = web_room_key(room.get("web_rid") or body.get("web_rid"))
            if web_rid:
                result["web_rid"] = web_rid
            result["title"] = str(room.get("title") or "")
            result["status_fields"] = ["status"] if "status" in room or "status" in body else []
            state = room_state(room.get("status", body.get("status")))
            result["determined"] = state is not None
            result["is_live"] = state is True
        except requests.RequestException as exc:
            result["error"] = failure_reason(exc)
        except (ValueError, TypeError, RecursionError):
            result["error"] = "info_by_user_parse_error"
        return result

    def check_live_by_profile_live_link(self, sec_uid: str) -> Dict[str, Any]:
        """
        Legacy link extraction helper. This does not cast a separate vote.

        When a user is live, their douyin.com profile page contains an
        embedded link to their live room. This method scans for that link.

        Args:
            sec_uid: User's sec_uid

        Returns:
            Dict with live status info
        """
        result = {
            "is_live": False,
            "room_id": "",
            "title": "",
            "nickname": "",
            "method": "profile_live_link",
        }

        try:
            logger.debug("[Profile直播链接检测] 访问用户主页")
            html, _final_url, trustworthy = self._get_profile_page(sec_uid)
            if not trustworthy:
                result["determined"] = False
                result["error"] = "profile_page_untrusted"
                return result

            # Look for live room URL patterns in the HTML
            live_room_matches = _RE_ROOM_ID_LIVE.findall(html)
            # Pattern 2: webcast.amemv.com/reflow/{room_id}
            webcast_matches = _RE_ROOM_ID_REFLOW.findall(html)

            all_room_ids = set(webcast_matches)

            if len(all_room_ids) > 1 or len(set(live_room_matches)) > 1:
                result["determined"] = False
                result["error"] = "profile_multiple_rooms"
                return result
            if all_room_ids:
                # Use the first found room_id
                room_id = list(all_room_ids)[0]
                result["room_id"] = room_id
                logger.debug(
                    f"[Profile直播链接检测] 发现直播间链接: room_id={room_id}"
                )
                # Don't assume live just from link — verify next

            # Also look for live status indicators in the profile page
            for pattern, _desc in _LIVE_STATUS_PATTERNS:
                if pattern.search(html):
                    logger.debug(
                        f"[Profile直播链接检测] 匹配直播标识: {pattern.pattern}"
                    )
                    result["is_live"] = True
                    break

            # Also check text-based indicators
            if not result["is_live"]:
                for indicator in _LIVE_TEXT_INDICATORS:
                    if indicator in html:
                        logger.debug(
                            f"[Profile直播链接检测] 匹配直播文本: {indicator}"
                        )
                        result["is_live"] = True
                        break

            # Extract nickname from page
            nick_match = _RE_NICKNAME.search(html)
            if nick_match:
                result["nickname"] = nick_match.group(1)

            # Try to extract room_id and title from RENDER_DATA
            render_match = _RE_RENDER_DATA.search(html)
            if render_match:
                try:
                    data_str = unquote(render_match.group(1))
                    data = json.loads(data_str)
                    self._dump_debug(
                        "profile_live_link_render", data, is_json=True
                    )

                    if isinstance(data, dict):
                        # Walk through possible paths for room info
                        for top_key in ["app", "root", "data"]:
                            app = data.get(top_key, {})
                            if isinstance(app, dict):
                                # Try common paths for user room info
                                for path in [
                                    ["userInfo", "room"],
                                    ["user", "room"],
                                    ["userInfo", "live_room"],
                                    ["user", "live_room"],
                                ]:
                                    node = app
                                    for key in path:
                                        node = node.get(key, {}) if isinstance(node, dict) else {}
                                    if isinstance(node, dict) and node:
                                        rid = (
                                            node.get("room_id", "")
                                            or node.get("id_str", "")
                                            or node.get("rid", "")
                                        )
                                        if rid:
                                            result["room_id"] = str(rid)
                                        if node.get("title"):
                                            result["title"] = node["title"]
                                        status = node.get("status", 0)
                                        if status == 2:
                                            result["is_live"] = True
                                        break
                except (json.JSONDecodeError, KeyError, TypeError):
                    pass

            logger.debug(
                f"[Profile直播链接检测] 结果: is_live={result['is_live']}, "
                f"room_id={result['room_id']}, nickname={result['nickname']}"
            )

        except requests.RequestException as e:
            logger.warning("[Profile直播链接检测] 请求失败 (%s)", type(e).__name__)
        except Exception as e:
            logger.warning("[Profile直播链接检测] 异常 (%s)", type(e).__name__)

        return result

    def check_live(
        self, target_url: Optional[str] = None, sec_uid: Optional[str] = None,
        *, diagnose: bool = False,
    ) -> Dict[str, Any]:
        """Use validated sources for decisions. Diagnostics cannot override them."""
        # Reset per-call state to prevent stale data leaking between
        # calls for different users.
        self._cached_room_id = ""
        self._ies_share_url = ""
        # Share HTML between strategies in this check only; never reuse a
        # previous polling round's page and its stale live status.
        self._profile_html_cache.clear()
        self._profile_final_url_cache.clear()

        # Resolve sec_uid from URL if needed
        if target_url and not sec_uid and self._continuous and not diagnose:
            # The adapter has already followed the short link during preparation.
            sec_uid = profile_identity(target_url)
        if target_url and not sec_uid:
            final_url = self.resolve_short_link(target_url)
            sec_uid = self.extract_sec_uid(final_url)

        if not sec_uid:
            logger.error("无法获取用户 sec_uid")
            return {
                "is_live": False,
                "room_id": "",
                "title": "",
                "nickname": "",
                "method": "none",
                "timestamp": time.time(),
                "error": "Could not resolve sec_uid",
            }

        methods: list[str] = []
        diagnostics: dict[str, dict] = {}

        def measure(client, name, strategy, *args, **kwargs):
            client._last_http = (None, None)
            started = time.monotonic()
            result = strategy(*args, **kwargs)
            item = self._evidence(result)
            http, size = client._last_http
            reason = item.reason
            if item.decision is LiveDecision.UNKNOWN and not reason:
                reason = ("http_error" if http and http != 200 else
                          "invalid_or_conflicting_status" if result.get("status_fields") else
                          "no_status")
            details = {
                "decision": item.decision.value, "http": http, "bytes": size,
                "ms": round((time.monotonic() - started) * 1000),
                "fields": result.get("status_fields", []), "reason": reason,
                "retries": result.get("retries", 0),
            }
            logger.debug("[%s] %s | HTTP=%s bytes=%s %dms 状态字段=%s 重试=%d 原因=%s",
                         name, item.decision.value, http, size, details["ms"],
                         ",".join(details["fields"]) or "-", details["retries"], reason or "-")
            return item, details

        def record(name, measured):
            item, details = measured
            diagnostics[name] = details
            if details["decision"] != "skipped":
                methods.append(name)
            return item

        def skip(name, reason):
            diagnostics[name] = {"decision": "skipped", "reason": reason}
            if diagnose:
                logger.debug("[%s] 跳过 | %s", name, reason)

        # A room number is only a routing hint. Each page must prove the identity again.
        now = self._monotonic()
        poll = self._continuous if not diagnose else None
        web_rid = next((rid for uid, rid in (self._candidate_web_room, self._resolved_web_room)
                        if uid == sec_uid and rid), "") or self.room_cache.lookup(sec_uid)
        if poll and ROOM in poll.pending:
            # Preserve the key of the outstanding proof across newer profile hints.
            # A revoked or superseded request may still report a platform cooldown,
            # but must never change the binding or contribute a live decision.
            requested = poll.schedule.key
            if poll.rejected.get(requested, 0) > now or (
                web_rid and web_rid != requested and poll.rejected.get(web_rid, 0) <= now
            ):
                poll.pending.pop(ROOM)
            else:
                web_rid = requested
        if poll and not poll.schedule.interval:
            late = poll.completed_room()
            if late:
                self._record_room(sec_uid, late[0], late[1], poll, now)
            cooldown = self.access.rate_limit(now)
            if cooldown:
                return self._finish_result(dict(self._empty_result("unknown"), indeterminate=True,
                    error_kind="rate_limited", cooldown=cooldown, error="rate_limited"), [])
        new_hint = False
        if poll:
            candidate = poll.candidate(now)
            if not web_rid or web_rid in poll.rejected:
                web_rid = candidate
                new_hint = bool(candidate)
        if self._review.account != sec_uid:
            self._review = _Review(account=sec_uid)
        review = self._review
        reliable = []

        def probe(client, name, strategy, *args, **kwargs):
            if self.access.paused(name, self._monotonic()):
                return (self._evidence({"method": name, "error": "restricted", "error_kind": "restricted"}),
                        {"decision": "skipped", "reason": "restricted"})
            started = time.monotonic()
            try:
                if name == "api":
                    client._ensure_cookies()
                item, details = measure(client, name, strategy, *args, **kwargs)
            except Exception as exc:
                if not poll:
                    raise
                logger.warning("抖音 %s 检测失败 (%s)", name, type(exc).__name__)
                item = self._evidence({"method": name, "error": "source_failed", "error_kind": "network"})
                details = {"decision": "unknown", "reason": "source_failed"}
            details["ms"] = round((time.monotonic() - started) * 1000)
            self.access.observe(name, self._monotonic(),
                                restricted=item.result.get("error_kind") == "restricted",
                                verified=item.decision is not LiveDecision.UNKNOWN)
            if poll and item.result.get("cooldown"):
                self.access.rate_limit(self._monotonic(), item.result["cooldown"])
            return item, details

        def probe_profile():
            return probe(self, "api", self.check_live_by_api, sec_uid)

        def probe_room():
            client = poll.room if poll else self
            return probe(client, "room_page", client.check_live_by_room_page, web_rid,
                         expected_sec_uid=sec_uid)

        def accept_room(room):
            self._record_room(sec_uid, web_rid, room, poll, now)
            reliable.append(room)
            return room

        room = profile = None
        if poll:
            schedule = poll.schedule
            observations = schedule.poll(web_rid, probe_room, probe_profile, new_hint=new_hint)
            for name, result in observations:
                item = record(name, result)
                if name == ROOM:
                    room = item
                    self._record_room(sec_uid, web_rid, room, poll, now)
                else:
                    profile = item
                if schedule.current(name, item):
                    reliable.append(item)
            for name in (ROOM, API):
                if name not in diagnostics:
                    skip(name, "in_flight" if name in poll.pending else "not_due")
            if profile:
                hints = profile.result.get("room_hints", ())
                candidate = web_room_key(profile.result.get("web_rid"))
                if candidate:
                    hints = (candidate, *hints)
                if hints:
                    poll.hints = tuple(dict.fromkeys((*hints, *poll.hints)))[:6]
            verified = self._resolved_web_room[1] if self._resolved_web_room[0] == sec_uid else ""
            hint = poll.mobile.update(sec_uid, reliable, verified, poll.rejected)
            if hint:
                poll.hints = tuple(dict.fromkeys((hint, *poll.hints)))[:6]
            # A slow profile must not delay a first room lookup indefinitely.
            slow_profile = now >= schedule.render_at
            if slow_profile:
                schedule.render_at = NEVER
            if not web_rid or web_rid in poll.rejected:
                if not web_rid:
                    skip(ROOM, "no_web_rid")
                if poll.candidate(now):
                    if not poll.stopped.is_set():
                        poll.wake()
                elif not schedule.collect_only and (profile or slow_profile or room) and (
                    not profile or profile.result.get("error_kind") not in {"restricted", "rate_limited", "network"}
                ) and not any(self.access.paused(name, now) for name in (ROOM, API)) and not self.access.rate_limit(now):
                    poll.discover(sec_uid, now)
        else:
            if web_rid:
                room = accept_room(record(ROOM, probe_room()))
            if room and room.result.get("cooldown"):
                skip(API, "rate_limited")
            elif room and not diagnose and not review.due(room.decision, now):
                skip(API, "room_live" if room.decision is LiveDecision.LIVE else "stable_offline")
            else:
                profile = record(API, probe_profile())
                reliable.append(profile)

        if poll:
            if schedule.interval and not any(item.decision is not LiveDecision.UNKNOWN for item in reliable):
                # A completion from one lane must not reset the live state or
                # count as a failed check while the other lane is healthy.
                other_ok = any(src.healthy for src in schedule.sources.values())
                if not reliable or ((other_ok or poll.pending) and not any(x.result.get("cooldown") for x in reliable)):
                    pending = dict(self._empty_result("pending"), poll_pending=True, indeterminate=True)
                    if self._resolved_web_room == (sec_uid, web_rid) and web_rid not in poll.rejected:
                        pending["verified_web_rid"] = web_rid
                    else:
                        pending["pending_room"] = True
                    if room and room.result.get("discard_web_rid"):
                        pending["discard_web_rid"] = True
                    return self._finish_result(pending, methods)
        elif profile:
            candidate = web_room_key(profile.result.get("web_rid"))
            if candidate and candidate != web_rid:
                # A live profile can notify immediately. Verify its hint next poll
                # before writing it to disk. Never retry a rejected room this round.
                self._candidate_web_room = (sec_uid, candidate)
                if not room and (diagnose or profile.decision is not LiveDecision.LIVE):
                    web_rid = candidate
                    accept_room(record("room_page", probe_room()))
                elif not room:
                    skip("room_page", "profile_live")
            elif not room:
                skip("room_page", "no_web_rid")

        live = next((x for x in reliable if x.decision is LiveDecision.LIVE), None)
        offline = next((x for x in reliable if x.decision is LiveDecision.OFFLINE), None)
        winner = live or offline
        if poll and poll.schedule.interval:
            poll.schedule.commit(live, offline)
        limited = next((x for x in reliable if x.result.get("cooldown")), None)
        conflict = bool(live and offline)
        if diagnose:
            for name, strategy in (
                ("webcast_info_by_user", self.check_live_by_webcast_info_by_user),
                ("html", self.check_live_by_html),
                ("ies_api", self.check_live_by_iesdouyin_api),
                ("webcast_api", self.check_live_by_webcast_api),
                ("ies_share", self.check_live_by_iesdouyin_share_page),
            ):
                if limited:
                    skip(name, "rate_limited")
                else:
                    extra = record(name, measure(self, name, strategy, sec_uid))
                    if diagnostics[name]["http"] == 429:
                        limited = extra
        else:
            review.record(winner.decision if winner else LiveDecision.UNKNOWN, conflict,
                          now, "api" in methods and "room_page" in methods)

        if winner:
            # Do not import a previous session ID or title from a conflicting source.
            best = dict(winner.result)
            best.pop("room_hints", None)
            if not best.get("nickname"):
                best["nickname"] = next((x.result["nickname"] for x in reliable
                                         if x.result.get("nickname")), "")
        else:
            best = self._empty_result("unknown")
            best["indeterminate"] = True
            best["error"] = next((x.reason for x in reliable if x.reason), "status_unknown")
            best["room_id"] = self._cached_room_id
            best["error_kind"] = "parse"
        if limited:
            best.update(error_kind="rate_limited", cooldown=limited.result.get("cooldown", 60))
        elif not live:
            kinds = {item.result.get("error_kind") for item in reliable}
            for kind in ("restricted", "parse", "network", "empty_response"):
                if kind in kinds:
                    best["error_kind"] = kind
                    break
        if conflict:
            logger.warning("抖音两路检测结果冲突，采用已核实的开播状态，下一轮复核")
        best["conflict"] = conflict
        # Profile and disk values are routing hints. Only a bound page proves a URL.
        if poll and (not web_rid or web_rid in poll.rejected or self._resolved_web_room != (sec_uid, web_rid)):
            best["pending_room"] = True
        elif self._resolved_web_room[0] == sec_uid:
            best["verified_web_rid"] = self._resolved_web_room[1]
        if any(item.result.get("discard_web_rid") for item in reliable):
            best.pop("verified_web_rid", None)
            best.pop("web_rid", None)
            best["discard_web_rid"] = True
        best["source_diagnostics"] = diagnostics
        logger.debug("抖音检测：%s | 判定来源=%s 冲突=%s 实查=%d 跳过=%d",
                     "开播" if live else "未开播" if offline else "未知",
                     winner.method if winner else "-", bool(live and offline),
                     len(methods), len(diagnostics) - len(methods))
        return self._finish_result(best, methods)

    def get_user_info(self, sec_uid: str) -> Dict[str, Any]:
        """
        Get basic user info without checking live status.

        Args:
            sec_uid: User's sec_uid

        Returns:
            Dict with nickname, avatar, follower_count, etc.
        """
        self._ensure_cookies()

        try:
            url = f"https://www.douyin.com/user/{sec_uid}"
            # Reuse cached profile HTML if available
            if url in self._profile_html_cache:
                html = self._profile_html_cache[url]
            else:
                resp = self.session.get(url, timeout=15)
                html = resp.text
                self._cache_profile_html(url, html)

            info = {"sec_uid": sec_uid}

            # Extract nickname
            nick_match = _RE_NICKNAME.search(html)
            if nick_match:
                info["nickname"] = nick_match.group(1)

            # Extract avatar
            avatar_match = _RE_AVATAR.search(html)
            if avatar_match:
                info["avatar"] = avatar_match.group(1)

            return info
        except Exception as e:
            logger.warning("获取用户信息失败 (%s)", type(e).__name__)
            return {"sec_uid": sec_uid}
