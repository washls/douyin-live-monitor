"""Controlled Webcast comparison, isolated from settings, room caches and notifications.

Run python -m tools.probe_douyin_fallback with one public room URL per stdin line,
or pass --profiles for public account URLs without room addresses.
Only anonymous sample numbers and response metadata go to stdout.
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack, closing
import json
import logging
import re
import sys
import time
from urllib.parse import urlsplit

import requests

from douyin_monitor.douyin_client import DouyinClient, _ROOM_CHALLENGE
from douyin_monitor.douyin_evidence import (
    api_access_restricted, api_success, matching_identities, profile_identity, room_identity,
    room_state, web_room_key,
)
from douyin_monitor.monitor_errors import ProfileAccessError
from douyin_monitor.douyin_share import network_kind


MAX_BODY = 1024 * 1024
BUDGET = 5.0
STOP = {"restricted", "rate_limited", "challenge", "redirect"}


def examine(data, uid, reference):
    """Report possible evidence, never a production live decision or a raw identifier."""
    if api_access_restricted(data):
        return {"reason": "restricted"}
    if not api_success(data, require_code=True):
        code = data.get("status_code") if isinstance(data, dict) else None
        return {"reason": "business_error" if type(code) is int else "missing_code",
                "code": code if type(code) is int and abs(code) <= 999999 else None}
    body = data.get("data")
    if not isinstance(body, dict) or not body:
        return {"reason": "missing_data"}
    room = body.get("room")
    if not isinstance(room, dict) or not room or body.get("rooms"):
        return {"reason": "missing_unique_room"}
    owners = [room.get("owner"), room.get("anchor")]
    related = [body, body.get("owner"), body.get("anchor"), body.get("user"), room, *owners]
    if not uid or not any(isinstance(o, dict) and ("sec_uid" in o or "secUid" in o) for o in owners):
        return {"reason": "missing_owner"}
    if not matching_identities(uid, *related):
        return {"reason": "owner_mismatch"}
    bound = [room] + [o for o in owners if isinstance(o, dict) and ("sec_uid" in o or "secUid" in o)]
    keys = {web_room_key(obj[k]) for obj in bound
            for k in ("web_rid", "webRid") if k in obj and obj[k] not in (None, "")}
    if len(keys) > 1 or "" in keys:
        return {"reason": "invalid_or_conflicting_address"}
    state = room_state(room.get("status"))
    for obj in related:
        if isinstance(obj, dict) and "live_status" in obj:
            flag = obj["live_status"]
            if type(flag) not in (int, str) or str(flag) not in ("0", "1") or (
                state is not None and state != (str(flag) == "1")
            ):
                return {"reason": "status_conflict"}
    # A valid state is an observation only. No freshness proof has been established.
    return {"reason": "status_observed" if state is not None else "missing_status",
            "state": "unknown" if state is None else "live" if state else "offline",
            "address": "none" if not keys else "candidate" if not reference else
                       "reference" if reference in keys else "different"}


def probe(client, uid, reference):
    """Single GET. Bound decoded bytes and discard responses arriving outside the budget."""
    started = time.monotonic()
    result = {"http": None, "bytes": 0, "state": "unknown", "address": "none"}
    try:
        with client.session.get(**client.webcast_user_query(uid), stream=True,
                                allow_redirects=False, timeout=(2, 3)) as response:
            code = result["http"] = response.status_code
            if code != 200:
                result["reason"] = ("rate_limited" if code == 429 else "restricted"
                                    if code in (401, 403, 412, 444) else "redirect"
                                    if 300 <= code < 400 else "http_error")
                return result
            raw = bytearray()
            for chunk in response.iter_content(16384):
                if time.monotonic() - started >= BUDGET:
                    result["reason"] = "timeout"
                    return result
                if len(raw) + len(chunk) > MAX_BODY:
                    result["reason"] = "oversized"
                    return result
                raw.extend(chunk)
            result["bytes"] = len(raw)
            if not raw.strip():
                result["reason"] = "empty"
            else:
                try:
                    data = json.loads(raw)
                except ValueError:
                    if not _ROOM_CHALLENGE.search(raw.decode("utf-8", "replace")):
                        raise
                    result["reason"] = "challenge"
                else:
                    result.update(examine(data, uid, reference))
    except requests.RequestException as exc:
        result["reason"] = "timeout" if isinstance(exc, requests.Timeout) else "network"
        result["network_kind"] = network_kind(exc)
    except (ValueError, RecursionError):
        result["reason"] = "invalid_json"
    finally:
        elapsed = time.monotonic() - started
        result["ms"] = round(elapsed * 1000)
        if elapsed >= BUDGET and result.get("reason") not in STOP:
            result.update(reason="timeout", state="unknown", address="none")
    return result


def room_key(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "live.douyin.com" or parts.query or parts.fragment:
        return ""
    match = re.fullmatch(r"/([^/]+)/?", parts.path)
    return web_room_key(match[1]) if match else ""


def account_key(url):
    if not re.fullmatch(r"https://www\.douyin\.com/user/[A-Za-z0-9_-]{1,256}/?", url):
        return ""
    return profile_identity(url)


def reference_room(client, key, expected):
    """Read ownership and the reference state from the same page, even on the first round."""
    html = client._get_live_room_page("https://live.douyin.com/" + key)
    rooms = [info for info in client._room_infos_from_html(html) if web_room_key(info.get("web_rid")) == key]
    if len(rooms) != 1:
        return None, "unconfirmed_room"
    uid, error = room_identity(rooms[0], expected)
    if error:
        return None, error
    room = rooms[0].get("room")
    state = room_state(room.get("status")) if isinstance(room, dict) else None
    return uid, "unknown" if state is None else "live" if state else "offline"


def compare(keys, rounds, emit, *, profiles=False):
    """Recheck the reference source first. No room URL is needed in profile mode."""
    with ExitStack() as stack:
        targets = {}
        seen = set()
        last = float("-inf")
        client = stack.enter_context(closing(DouyinClient()))
        for turn in range(1, rounds + 1):
            for number, key in enumerate(keys, 1):
                row = {"sample": number, "round": turn}
                if turn > 1 and number not in targets:
                    continue
                expected, observer, previous = targets.get(number, (None, None, float("-inf")))
                due = max(last + 10, previous + (60 if turn == 2 else 180))
                time.sleep(max(0, due - time.monotonic()))
                last = time.monotonic()
                client._last_http = (None, None)
                if profiles:
                    uid = key
                    # One comparison GET only. Do not refresh cookies or retry an empty baseline.
                    baseline = client._profile_attempt(uid)
                    row["profile"] = client._evidence(baseline).decision.value
                    row["profile_http"], row["profile_bytes"] = client._last_http
                    reason = baseline.get("error_kind")
                    if row["profile"] == "unknown":
                        row["profile_reason"] = reason or "unconfirmed"
                    if reason in STOP or client._last_http[0] == 444:
                        emit(dict(row, skipped=reason or "restricted", http=client._last_http[0]))
                        return
                    if reason == "network":
                        emit(dict(row, skipped=reason))
                        continue
                else:
                    try:
                        uid, row["room"] = reference_room(client, key, expected)
                    except (ProfileAccessError, requests.RequestException, ValueError) as exc:
                        reason = getattr(exc, "error_kind", "unresolved")
                        emit(dict(row, skipped=reason, http=client._last_http[0]))
                        if reason in STOP or client._last_http[0] == 444:
                            return
                        continue
                    if not uid or row["room"] == "unknown":
                        emit(dict(row, skipped=row["room"]))
                        continue
                if not expected:
                    if uid in seen:
                        emit(dict(row, skipped="duplicate"))
                        continue
                    seen.add(uid)
                    observer = stack.enter_context(closing(DouyinClient()))
                last = time.monotonic()
                targets[number] = (uid, observer, last)
                row["probe"] = probe(observer, uid, "" if profiles else key)
                emit(row)
                if row["probe"]["reason"] in STOP:
                    return


def main():
    parser = argparse.ArgumentParser(description="第三路只读对照，每行输入一条不带参数的公开直播间直链。")
    parser.add_argument("--rounds", type=int, choices=(1, 2, 3), default=1)
    parser.add_argument("--profiles", action="store_true", help="改用公开主页链接和资料接口作为对照")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        parse = account_key if args.profiles else room_key
        keys = list(dict.fromkeys(parse(line.strip()) for line in sys.stdin if line.strip()))
        if not keys or len(keys) > 12 or "" in keys:
            parser.error("请提供 1 到 12 条与所选对照模式相符的有效链接。")
        compare(keys, args.rounds, lambda row: print(json.dumps(row), flush=True), profiles=args.profiles)
    except (OSError, ValueError, requests.RequestException, RecursionError, ProfileAccessError):
        raise SystemExit("对照未完成，请检查网络和输入。") from None


if __name__ == "__main__":
    main()
