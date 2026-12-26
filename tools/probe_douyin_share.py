"""Read-only, redacted comparison of a public listing and a mobile share page."""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import sys
import time

from douyin_monitor.douyin_client import DouyinClient
from douyin_monitor.douyin_evidence import web_room_key
from douyin_monitor.douyin_share import CATEGORY, SHARE, fetch_page, find_cards, inspect_share, valid_session
from tools.probe_douyin_fallback import STOP, account_key, room_key


def compare(targets, rounds, emit, *, category=None):
    """Hold the initial binding fixed. Check if the same mobile session advances."""
    if (not 1 <= len(targets) <= 12 or rounds not in (1, 2, 3)
            or (category is not None and not CATEGORY.fullmatch(category))):
        raise ValueError("invalid sample or request budget")
    with contextlib.closing(DouyinClient()) as client:
        last = float("-inf")
        if category:
            last = time.monotonic()
            html, _, stats = fetch_page(client, category)
            cards = find_cards(html, targets) if html else {}
            emit(dict(stats, source="category", matched=len(cards)))
            if not html:
                return
        else:
            cards = targets
        schedule = {}
        prior = {}
        for turn in range(1, rounds + 1):
            for number, uid in enumerate(targets, 1):
                row = {"sample": number, "round": turn}
                if uid not in cards:
                    if turn == 1:
                        emit(dict(row, state="unknown", skipped="no_unique_card"))
                    continue
                rid, session = cards[uid]
                if not web_room_key(rid) or not valid_session(session):
                    raise ValueError("invalid binding")
                due = max(last + 10, schedule.get(uid, float("-inf")) + (60 if turn == 2 else 180))
                time.sleep(max(0, due - time.monotonic()))
                last = schedule[uid] = time.monotonic()
                html, now, stats = fetch_page(client, SHARE + session)
                row.update(stats)
                row["state"] = "unknown"
                if html:
                    row.update(inspect_share(html, uid, rid, session, now))
                    if row["state"] == "live":
                        ping = now - row["heartbeat_age"]
                        if uid in prior:
                            step = ping - prior[uid]
                            if step > 0:
                                row["advanced"] = True
                            else:
                                row.update(state="unknown", advanced=False, reason="heartbeat_not_advancing")
                        prior[uid] = max(prior.get(uid, 0), ping)
                emit(row)
                if row.get("reason") in STOP:
                    return


def parse_targets(lines, category):
    """Read either a public profile per line or a profile, web room and share URL."""
    targets = {}
    for line in lines:
        parts = line.split()
        if not parts:
            continue
        uid = account_key(parts[0])
        if (not uid or uid in targets or len(targets) >= 12 or len(parts) != (1 if category else 3)):
            raise ValueError("invalid sample")
        if category:
            targets[uid] = None
        else:
            rid = room_key(parts[1])
            session = parts[2][len(SHARE):] if parts[2].startswith(SHARE) else ""
            if not rid or not valid_session(session) or any(
                rid == key or session == old for key, old in targets.values()
            ):
                raise ValueError("invalid links")
            targets[uid] = (rid, session)
    return targets


def main():
    parser = argparse.ArgumentParser(description="仅观察移动直播分享页。标准输入每行提供主播主页、直播间直链和本场分享直链。")
    parser.add_argument("--category", help="公开分类页直链。此模式每行仅需提供主播主页。")
    parser.add_argument("--rounds", type=int, choices=(1, 2, 3), default=1)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        targets = parse_targets(sys.stdin, args.category)
        compare(targets, args.rounds, lambda row: print(json.dumps(row), flush=True), category=args.category)
    except (ValueError, OSError, RecursionError):
        raise SystemExit("对照未完成。请检查 1 到 12 组互不重复、无附加参数的公开链接。") from None


if __name__ == "__main__":
    main()
