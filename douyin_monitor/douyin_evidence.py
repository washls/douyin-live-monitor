"""Pure parsing of Douyin account identifiers and live status evidence."""

from __future__ import annotations

import json
import re
from typing import Any, Dict, Optional


def room_number(value: Any) -> str:
    """Keep only positive decimal identifiers, never bools or placeholders."""
    raw = str(value or "")
    return raw if re.fullmatch(r"[0-9]{1,32}", raw) and raw.strip("0") else ""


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
    for identity in (user, room.get("owner"), room.get("anchor")):
        if isinstance(identity, dict) and identity.get("sec_uid", sec_uid) != sec_uid:
            return
    result["nickname"] = str(user.get("nickname") or "")
    result["title"] = str(room.get("title") or room.get("room_title") or "")
    result["room_id"] = room_number(
        room.get("room_id") or room.get("id_str") or room.get("rid")
        or user.get("room_id") or user.get("room_id_str")
    )
    owner = room.get("owner")
    owner_web = owner.get("web_rid") if isinstance(owner, dict) else None
    web_rid = room_number(user.get("web_rid") or room.get("web_rid") or owner_web)
    if web_rid:
        result["web_rid"] = web_rid
    result["status_fields"] = [k for k in ("live_status", "is_living", "living", "on_live") if k in user]
    if "status" in room or (webcast and "status" in user):
        result["status_fields"].append("status")
    state = _user_state(user, room, webcast=webcast)
    result["determined"] = state is not None
    result["is_live"] = state is True
