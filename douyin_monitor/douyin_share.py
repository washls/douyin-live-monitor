"""Read identity-bound, short-lived Douyin mobile session evidence.

Only a fresh heartbeat can support a live observation. The end of an individual
session never means that the account is currently offline.
"""

from __future__ import annotations

from collections import Counter
import email.utils
import json
import re
import time

import requests

from .douyin_evidence import matching_identities, room_number, web_room_key
from .monitor_errors import ProfileAccessError


BUDGET = 5.0
CATEGORY = re.compile(r"https://live\.douyin\.com/category/[0-9]{1,10}(?:_[0-9]{1,10}){0,7}/?")
SHARE = "https://webcast.amemv.com/webcast/reflow/"
MAX_PAGE = 4 * 1024 * 1024
MAX_AGE = 120
SCRIPTS = re.compile(r"<script\b[^>]*>(.*?)</script>", re.I | re.S)
FRAME = re.compile(r"(?:self|window)\.__(pace|rsc)_f\.push\(\s*")
ROOM_CHALLENGE = re.compile(
    r'<title[^>]*>[^<]*(?:登录|验证码|安全验证|访问验证|access denied|captcha)|'
    r'请完成安全验证|访问过于频繁', re.I,
)


def rate_limit_seconds(response) -> int:
    retry = response.headers.get("Retry-After", "")
    valid = isinstance(retry, str) and retry.isascii() and retry.isdecimal() and len(retry) < 8
    return min(3600, max(60, int(retry))) if valid else 60


def network_kind(error):
    """Only expose fixed categories, never exception messages, URLs or hostnames."""
    for category, label in (
        (requests.ConnectTimeout, "connect_timeout"),
        (requests.ReadTimeout, "read_timeout"),
        (requests.Timeout, "timeout"),
        (requests.exceptions.SSLError, "tls"),
        (requests.exceptions.ProxyError, "proxy"),
        (requests.ConnectionError, "connection"),
        (requests.exceptions.ChunkedEncodingError, "incomplete_response"),
        (requests.exceptions.ContentDecodingError, "decoding"),
    ):
        if isinstance(error, category):
            return label
    return "request"


def _challenged(html):
    return ROOM_CHALLENGE.search(html) or "__ac_nonce" in html[:50000]


def _frames(html, kind):
    """Decode fixed JSON frames only. Do not execute scripts or search nested recommendations."""
    decoder = json.JSONDecoder()
    for script in SCRIPTS.findall(html):
        for match in FRAME.finditer(script):
            if match[1] != kind:
                continue
            try:
                outer, end = decoder.raw_decode(script, match.end())
                if (not script[end:].lstrip().startswith(")") or not isinstance(outer, list)
                        or len(outer) != 2 or not isinstance(outer[1], str)):
                    continue
                tag, _, payload = outer[1].partition(":")
                if not re.fullmatch(r"[A-Za-z0-9]+", tag):
                    continue
                frame = json.loads(payload)
                if isinstance(frame, list):
                    yield frame
            except (ValueError, RecursionError):
                continue


def valid_session(value):
    return isinstance(value, str) and bool(room_number(value))


def _same_number(value, exact):
    """The root and string ID are exact. The JS numeric copy can lose precision."""
    return type(value) is int and 0 < value < 10**32 and float(value) == float(exact)


def _bound_room(html, uid, rid, room_id):
    if not isinstance(html, str) or not html or len(html) > MAX_PAGE:
        return "missing_page", None
    if _challenged(html):
        return "challenge", None
    if (not isinstance(uid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", uid)
            or not isinstance(rid, str) or web_room_key(rid) != rid or not valid_session(room_id)):
        return "invalid_target", None
    records = [f[3] for f in _frames(html, "rsc")
               if len(f) == 4 and f[0] == "$" and isinstance(f[3], dict)
               and isinstance(f[3].get("data"), dict) and "room" in f[3]["data"]]
    if len(records) != 1:
        return "no_unique_share", None
    root = records[0]
    data = root["data"]
    room = data["room"]
    if root.get("hasError") is not False or not isinstance(room, dict):
        return "share_error", None
    if (root.get("id") != room_id or room.get("idStr") != room_id
            or not _same_number(room.get("id"), room_id)):
        return "wrong_session", None
    owner = room.get("owner")
    if not isinstance(owner, dict) or owner.get("secUid") != uid:
        return "owner_mismatch", None
    rid = rid or web_room_key(owner.get("webRid"))
    if not rid or owner.get("webRid") != rid:
        return "owner_mismatch", None
    user = data.get("user")
    # On anonymous pages the viewer has empty identity placeholders.
    if isinstance(user, dict) and any(user.get(k) for k in ("secUid", "sec_uid", "webRid", "web_rid")):
        if not matching_identities(uid, user) or any(
            user.get(k, rid) != rid for k in ("webRid", "web_rid")
        ):
            return "conflicting_identity", None
    related = (root, data, room, owner, room.get("anchor"), data.get("owner"), data.get("anchor"))
    if (not matching_identities(uid, *related)
            or any(obj.get(k, rid) != rid for obj in related if isinstance(obj, dict)
                   for k in ("webRid", "web_rid"))):
        return "owner_mismatch", None
    if (not valid_session(owner.get("idStr")) or not _same_number(owner.get("id"), owner["idStr"])
            or not _same_number(room.get("ownerUserId"), owner["idStr"])):
        return "owner_mismatch", None
    return "", room


def observe_share(html, uid, rid, room_id, now):
    """Internal observation only. An ended session cannot rule out a newer one."""
    reason, room = _bound_room(html, uid, rid, room_id)
    if room is None:
        return {"state": "unknown", "reason": reason}
    # User.status refers to the user, not this session. The general 'replay'
    # flag also occurs on live pages. Require the explicit isReplay field.
    if type(room.get("status")) is not int or room["status"] not in (2, 4):
        return {"state": "unknown", "reason": "not_live_session"}
    if room.get("isReplay") is not False:
        return {"state": "unknown", "reason": "replay_or_closed"}
    start, ping = room.get("startTime"), room.get("lastPingTime")
    if type(now) is not int or type(start) is not int or not 0 < start <= now + 5:
        return {"state": "unknown", "reason": "unconfirmed_time"}
    if room["status"] == 4:
        # A historical end is useful solely to retire this specific session.
        for key in ("finishTime", "streamCloseTime", "lastPingTime"):
            stamp = room.get(key, 0)
            if type(stamp) is not int or (stamp and not start <= stamp <= now + 5):
                return {"state": "unknown", "reason": "unconfirmed_time"}
        return {"state": "ended", "reason": "not_live_session"}
    if type(room.get("streamCloseTime")) is not int or room["streamCloseTime"] != 0:
        return {"state": "unknown", "reason": "replay_or_closed"}
    if type(ping) is not int or not start <= ping <= now + 5 or now - ping > MAX_AGE:
        return {"state": "unknown", "reason": "unconfirmed_time"}
    return {"state": "live", "reason": "fresh_session", "heartbeat_age": now - ping,
            "ping": ping, "start": start, "web_rid": room["owner"]["webRid"]}


def inspect_share(html, uid, rid, room_id, now):
    """The probe can report only a relative heartbeat age, never private fields."""
    result = observe_share(html, uid, rid, room_id, now)
    if result["state"] != "live":
        return {"state": "unknown", "reason": result["reason"]}
    return {"state": "live", "reason": result["reason"], "heartbeat_age": result["heartbeat_age"]}


def find_cards(html, wanted):
    """Match only target accounts in the top-level category result, never by nickname."""
    return directory_cards(html, wanted) or {}


def directory_cards(html, wanted=None):
    """Distinguish a valid empty directory from a malformed response."""
    if not isinstance(html, str) or not html or len(html) > MAX_PAGE or _challenged(html):
        return None
    boxes = [obj for frame in _frames(html, "pace") for obj in frame
             if isinstance(obj, dict) and "roomsData" in obj and "categoryLevel" in obj]
    if len(boxes) != 1 or boxes[0].get("error") not in (None, "", "$undefined"):
        return None
    block = boxes[0]["roomsData"]
    rows = block.get("data") if isinstance(block, dict) else None
    if not isinstance(rows, list) or len(rows) > 100:
        return None
    found = {}
    seen = set()
    room_counts, session_counts = Counter(), Counter()
    for row in rows:
        room = row.get("room") if isinstance(row, dict) else None
        owner = room.get("owner") if isinstance(room, dict) else None
        if not isinstance(owner, dict):
            continue
        uid = owner.get("sec_uid")
        if not isinstance(uid, str) or not uid:
            continue
        rid, session = web_room_key(row.get("web_rid")), room.get("id_str")
        room_counts[rid] += 1
        if valid_session(session):
            session_counts[session] += 1
        if (uid in seen or not rid or not valid_session(session)
                or any(obj.get(k, rid) != rid for obj in (row, room, owner) for k in ("webRid", "web_rid"))
                or not matching_identities(uid, row, room, owner, room.get("anchor"))):
            found.pop(uid, None)
        elif (wanted is None or uid in wanted) and len(uid) <= 256:
            found[uid] = (rid, session)
        seen.add(uid)
    return {uid: (rid, session) for uid, (rid, session) in found.items()
            if room_counts[rid] == session_counts[session] == 1}


def fetch_page(client, url, *, stopped=None, paused=None):
    """One public GET to a fixed host, no login, redirect, stream media or retry."""
    started = time.monotonic()
    stats = {"http": None, "bytes": 0}

    def interrupted():
        if stopped is not None and stopped.is_set():
            stats["reason"] = "cancelled"
        elif paused is not None and paused():
            stats["reason"] = "paused"
        elif time.monotonic() - started >= BUDGET:
            stats["reason"] = "timeout"
        return "reason" in stats

    try:
        if not isinstance(url, str) or not (
            CATEGORY.fullmatch(url) or (url.startswith(SHARE) and valid_session(url[len(SHARE):]))
        ):
            stats["reason"] = "invalid_target"
            return None, None, stats
        if interrupted():
            return None, None, stats
        with client.session.get(url, timeout=(2, 3), stream=True, allow_redirects=False) as response:
            code = stats["http"] = response.status_code
            if code != 200:
                stats["reason"] = ("rate_limited" if code == 429 else "redirect" if 300 <= code < 400
                                   else "restricted" if code in (401, 403, 412, 444) else "http_error")
                if code == 429:
                    stats["cooldown"] = rate_limit_seconds(response)
                return None, None, stats
            if interrupted():
                return None, None, stats
            body = bytearray()
            for chunk in response.iter_content(16384):
                if interrupted():
                    return None, None, stats
                if len(body) + len(chunk) > MAX_PAGE:
                    stats["reason"] = "oversized"
                    return None, None, stats
                body.extend(chunk)
            stats["bytes"] = len(body)
            if interrupted():
                return None, None, stats
            html = body.decode("utf-8-sig", "replace")
            if not html.strip():
                stats["reason"] = "empty"
                return None, None, stats
            if _challenged(html):
                stats["reason"] = "challenge"
                return None, None, stats
            date = email.utils.parsedate_to_datetime(response.headers.get("Date", ""))
            if date.tzinfo is None:
                stats["reason"] = "invalid_date"
                return None, None, stats
            now = int(date.timestamp())
            if abs(time.time() - now) > 30 or int(response.headers.get("Age", "0")) not in range(31):
                stats["reason"] = "stale_page"
                return None, None, stats
            if interrupted():
                return None, None, stats
            return html, now, stats
    except ProfileAccessError as exc:
        if exc.error_kind == "rate_limited":
            stats.update(reason="rate_limited", cooldown=exc.cooldown or 60)
        else:
            stats["reason"] = "cancelled" if exc.error_kind == "cancelled" else "restricted"
    except requests.RequestException as exc:
        stats.update(reason="network", network_kind=network_kind(exc))
    except (ValueError, TypeError, OverflowError, OSError):
        stats["reason"] = "invalid_date"
    finally:
        stats["ms"] = round((time.monotonic() - started) * 1000)
    return None, None, stats
