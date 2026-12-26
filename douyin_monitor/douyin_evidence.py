"""Pure parsing of Douyin account identifiers and live status evidence."""

from __future__ import annotations

import json
import re
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse


DOUYIN_HOSTS = frozenset({
    "douyin.com", "www.douyin.com", "v.douyin.com", "live.douyin.com",
    "iesdouyin.com", "www.iesdouyin.com", "webcast.amemv.com",
})


def profile_identity(url: str) -> str:
    """Parse only an account path and explicit, mutually consistent query fields."""
    try:
        parsed = urlparse(url)
        if (parsed.scheme not in {"https", "http"} or parsed.hostname not in DOUYIN_HOSTS
                or parsed.username is not None or parsed.params):
            return ""
        query = parse_qs(parsed.query, keep_blank_values=True)
    except ValueError:
        return ""
    path = re.fullmatch(r"/(?:share/)?user/([A-Za-z0-9_-]{1,256})/?", parsed.path)
    identities = [path[1]] if path else []
    for key in ("sec_uid", "sec_user_id"):
        for value in query.get(key, ()):
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value):
                return ""
            identities.append(value)
    return identities[0] if len(set(identities)) == 1 else ""


def room_number(value: Any) -> str:
    """Keep only positive decimal identifiers, never bools or placeholders."""
    raw = str(value or "")
    return raw if re.fullmatch(r"[0-9]{1,32}", raw) and raw.strip("0") else ""


def first_room_number(*values: Any) -> str:
    for candidate in values:
        number = room_number(candidate)
        if number:
            return number
    return ""


def web_room_key(value: Any) -> str:
    """A single public room path segment, never an internal session identifier."""
    if type(value) is int:
        return room_number(value)
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,31}", value):
        return ""
    if ".." in value or value.endswith(".") or not value.strip("0"):
        return ""
    if value.lower() in {"login", "passport", "verify", "captcha", "webcast", "user", "live"}:
        return ""
    return value


def profile_room_hints(user: dict, sec_uid: str) -> tuple[str, ...]:
    """Use only the requested account's metadata. Every hint still needs a room check."""
    ids = [user[k] for k in ("sec_uid", "secUid") if k in user]
    if not sec_uid or not ids or any(uid != sec_uid for uid in ids):
        return ()
    values = [user.get("web_rid"), user.get("webRid")]
    for key in ("room", "live_room", "room_data", "roomData"):
        room = user.get(key)
        if isinstance(room, str):
            try:
                room = json.loads(room)
            except (ValueError, RecursionError):
                continue
        if not isinstance(room, dict):
            continue
        owners = (room, room.get("owner"), room.get("anchor"))
        if any(obj.get(k, sec_uid) != sec_uid for obj in owners
               if isinstance(obj, dict) for k in ("sec_uid", "secUid")):
            continue
        for obj in owners:
            if isinstance(obj, dict):
                values.extend((obj.get("web_rid"), obj.get("webRid")))
    values.extend((user.get("unique_id"), user.get("uniqueId"),
                   room_number(user.get("short_id")), room_number(user.get("shortId"))))
    return tuple(dict.fromkeys(k for v in values if (k := web_room_key(v))))


_ACCESS_MESSAGE = re.compile(
    r"验证码|安全验证|访问验证|请.{0,4}登录|未登录|登录后|频繁|操作受限|访问受限|"
    r"access denied|captcha|login required|log in to|too many requests|rate limit", re.I,
)


def api_access_restricted(data: Any) -> bool:
    """Check API messages only. Do not match profile biographies or room titles."""
    if not isinstance(data, dict):
        return False
    for obj in (data, data.get("data"), data.get("extra")):
        if isinstance(obj, dict):
            for field in ("status_msg", "message", "prompt", "msg", "description"):
                message = obj.get(field)
                if isinstance(message, str) and _ACCESS_MESSAGE.search(message):
                    return True
    return False


def api_success(data: Any, *, require_code: bool = False) -> bool:
    if not isinstance(data, dict):
        return False
    code = data.get("status_code", None if require_code else 0)
    return type(code) is int and code == 0


def room_state(value: Any) -> Optional[bool]:
    if type(value) is int and value in (2, 3, 4):
        return value == 2
    return None


def _user_state(user: dict, room: dict, *, webcast: bool = False) -> Optional[bool]:
    """Accept explicit flags only. Missing, malformed or conflicting evidence abstains."""
    states = set()
    if "live_status" in user:
        value = user["live_status"]
        if type(value) not in (str, int) or str(value) not in ("0", "1"):
            return None
        states.add(str(value) == "1")
    for key in ("is_living", "living", "on_live"):
        if key in user:
            value = str(user[key]).lower()
            if value not in ("0", "1", "false", "true"):
                return None
            states.add(value in ("1", "true"))
    if "status" in room:
        states.add(room_state(room["status"]))
    elif webcast and not states and "status" in user:
        states.add(room_state(user["status"]))
    return states.pop() if len(states) == 1 else None


def matching_identities(sec_uid: str, *accounts: Any) -> bool:
    """All identities present in one source must refer to the same account."""
    return all(account.get(key, sec_uid) == sec_uid
               for account in accounts if isinstance(account, dict) for key in ("sec_uid", "secUid"))


def room_identity(info: dict, expected: Optional[str] = None) -> tuple[str, str]:
    """Use the same proof for initial URL resolution and every later poll."""
    anchor = info.get("anchor")
    actual = anchor.get("sec_uid") if isinstance(anchor, dict) else None
    room = info.get("room") if isinstance(info.get("room"), dict) else {}
    accounts = (anchor, info.get("owner"), room.get("owner"), room.get("anchor"))
    if expected and not matching_identities(expected, *accounts):
        return "", "room_identity_mismatch"
    if not isinstance(actual, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", actual):
        return "", "room_identity_missing"
    if not matching_identities(actual, *accounts):
        return "", "room_identity_mismatch"
    return actual, ""


def read_user(result: Dict[str, Any], user: Any, sec_uid: str, *,
               page_room: Any = None, webcast: bool = False) -> None:
    """Bind status and metadata to the requested profile, even when status is absent."""
    if not isinstance(user, dict) or not user:
        return
    room = (user.get("room") or user.get("live_room") or user.get("room_data")
            or page_room or {})
    # The profile API often serializes room_data separately from the user.
    if isinstance(room, str) and room == user.get("room_data"):
        try:
            room = json.loads(room)
        except (ValueError, RecursionError):
            room = {}
    if not isinstance(room, dict):
        room = {}
    if not matching_identities(sec_uid, user, user.get("owner"), user.get("anchor"),
                               room.get("owner"), room.get("anchor")):
        return
    result["nickname"] = str(user.get("nickname") or "")
    result["title"] = str(room.get("title") or room.get("room_title") or "")
    result["room_id"] = first_room_number(
        room.get("room_id"), room.get("id_str"), room.get("id"), room.get("rid"),
        user.get("room_id"), user.get("room_id_str"),
    )
    owner = room.get("owner")
    owner_web = owner.get("web_rid") if isinstance(owner, dict) else None
    web_rid = (web_room_key(user.get("web_rid")) or web_room_key(room.get("web_rid"))
               or web_room_key(owner_web))
    if web_rid:
        result["web_rid"] = web_rid
    result["status_fields"] = [k for k in ("live_status", "is_living", "living", "on_live") if k in user]
    if "status" in room or (webcast and "status" in user):
        result["status_fields"].append("status")
    state = _user_state(user, room, webcast=webcast)
    result["determined"] = state is not None
    result["is_live"] = state is True
