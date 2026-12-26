"""Synthetic mobile share pages only. Unknown evidence must never imply offline."""

import io
import json
from email.utils import formatdate
from threading import Event
from types import SimpleNamespace

import pytest
import requests

from douyin_monitor import douyin_share as mobile
from douyin_monitor.monitor_errors import ProfileAccessError
from tools import probe_douyin_share as share
from test_douyin_client import RoomResponse


NOW = 1_700_000_000
UID, RID = "test_anchor", "demo555"
SESSION = "7580000000000000001"
PROFILE = f"https://www.douyin.com/user/{UID}"
MOBILE = f"https://webcast.amemv.com/webcast/reflow/{SESSION}"
DIRECT = f"{PROFILE} https://live.douyin.com/{RID} {MOBILE}"
CATEGORY = "https://live.douyin.com/category/111_222/"


@pytest.fixture
def record():
    room = {
        "idStr": SESSION,
        "id": 7580000000000000000,  # Rounded by JavaScript; idStr is exact.
        "owner": {"secUid": UID, "webRid": RID, "idStr": "12345", "id": 12345},
        "ownerUserId": 12345,
        "status": 2,
        "isReplay": False,
        "replay": True,
        "startTime": NOW - 1000,
        "lastPingTime": NOW - 40,
        "finishTime": NOW - 40,
        "streamCloseTime": 0,
        "shareUrl": f"https://live.douyin.com/{RID}",
    }
    return {"id": SESSION, "webId": "abc", "hasError": False,
            "data": {"room": room, "user": {"id": 0, "webRid": "", "secUid": ""}}}


def page(record, kind="rsc"):
    body = json.dumps([1, "a:" + json.dumps(["$", "$L2", None, record]) + "\n"])
    return f"<script>self.__{kind}_f.push({body})</script>"


def check(html, state="unknown"):
    result = share.inspect_share(html, UID, RID, SESSION, NOW)
    assert result["state"] == state
    output = json.dumps(result, ensure_ascii=False)
    for private in (UID, RID, SESSION, "7580000000000000000", "12345", "https://", str(NOW - 40), str(NOW - 1000)):
        assert private not in output


@pytest.mark.parametrize("age", [40, 120, -5])
def test_fresh_bound_session_accepts_rounded_number_and_replay_permission(record, age):
    record["data"]["room"].update(lastPingTime=NOW - age, finishTime=NOW - age)
    check(page(record), "live")


@pytest.mark.parametrize("changes", [
    {"status": 4}, {"status": 3}, {"status": "2"}, {"status": 2.0},
    {"isReplay": True}, {"isReplay": 0}, {"isReplay": None},
    {"streamCloseTime": NOW - 1}, {"lastPingTime": NOW - 121},
    {"lastPingTime": NOW + 6}, {"startTime": NOW + 6},
    {"startTime": NOW - 5, "lastPingTime": NOW - 20, "finishTime": NOW - 20},
    {"idStr": "7580000000000000002"}, {"id": 7580000000000004096},
])
def test_stale_closed_replay_or_ambiguous_room_is_unknown(record, changes):
    record["data"]["room"].update(changes)
    check(page(record))


@pytest.mark.parametrize("changes", [
    {"secUid": "different"}, {"sec_uid": "different"}, {"secUid": ""},
    {"webRid": "other_room"}, {"webRid": ""},
])
def test_mismatched_owner_is_not_rescued_by_viewer_data(record, changes):
    record["data"]["room"]["owner"].update(changes)
    record["data"]["user"].update(secUid=UID, webRid=RID)
    check(page(record))


@pytest.mark.parametrize("section, field", [
    ("root", "hasError"), ("root", "id"), ("room", "idStr"), ("room", "status"),
    ("room", "lastPingTime"), ("room", "startTime"), ("room", "isReplay"),
    ("room", "streamCloseTime"), ("room", "owner"), ("owner", "secUid"), ("owner", "webRid"),
])
def test_missing_proof_never_defaults_to_live(record, section, field):
    room = record["data"]["room"]
    del {"root": record, "room": room, "owner": room["owner"]}[section][field]
    check(page(record))


@pytest.mark.parametrize("changes", [
    {"hasError": True}, {"hasError": 0}, {"hasError": None},
    {"id": "7580000000000000002"},
])
def test_error_or_different_root_session_is_unknown(record, changes):
    record.update(changes)
    check(page(record))


def test_ambiguous_and_challenge_pages_do_not_trust_embedded_room(record):
    html = page(record)
    check(html + html)
    check("<title>安全验证</title>" + html)
    check(html[:len(html) // 2])
    check("<script>self.__rsc_f.push([1, null])</script>")
    check("")


@pytest.mark.parametrize("rid", [RID, ""])
def test_internal_observation_can_recover_room_only_from_proven_session(record, rid):
    html = page(record)
    assert mobile.observe_share(html, UID, rid, SESSION, NOW) == {
        "state": "live", "reason": "fresh_session", "heartbeat_age": 40,
        "ping": NOW - 40, "start": NOW - 1000, "web_rid": RID,
    }
    assert share.inspect_share(html, UID, rid, SESSION, NOW) == {
        "state": "live", "reason": "fresh_session", "heartbeat_age": 40,
    }


def test_rounded_numeric_owner_copies_do_not_replace_exact_string_identity(record):
    room = record["data"]["room"]
    room["owner"].update(idStr="7123456789000000001", id=7123456789000001000)
    room["ownerUserId"] = 7123456789000000001
    assert mobile.observe_share(page(record), UID, "", SESSION, NOW)["state"] == "live"
    room["ownerUserId"] += 4096
    assert mobile.observe_share(page(record), UID, "", SESSION, NOW)["state"] == "unknown"


@pytest.mark.parametrize("uid, rid, session, changes", [
    ("", "", SESSION, {}), ("wrong", "", SESSION, {}), (UID, "wrong", SESSION, {}),
    (UID, "", "7580000000000000002", {}), (UID, "", SESSION, {"webRid": "../other"}),
    (UID, "", SESSION, {"webRid": ""}), (UID, "", SESSION, {"sec_uid": "other"}),
    (UID, "", SESSION, {"web_rid": "other"}), (UID, "", SESSION, {"idStr": "999"}),
])
def test_ambiguous_identity_cannot_disclose_a_candidate_or_end_a_session(record, uid, rid, session, changes):
    room = record["data"]["room"]
    room["owner"].update(changes)
    for status in (2, 4):
        room["status"] = status
        evidence = mobile.observe_share(page(record), uid, rid, session, NOW)
        assert evidence["state"] == "unknown" and set(evidence) == {"state", "reason"}


def test_old_ended_session_is_not_an_offline_decision_or_a_new_room_binding(record):
    record["data"]["room"].update(status=4, lastPingTime=NOW - 500, finishTime=NOW - 480,
                                  streamCloseTime=NOW - 460)
    html = page(record)
    episode = mobile.observe_share(html, UID, "", SESSION, NOW)
    assert episode["state"] == "ended" and set(episode) == {"state", "reason"}
    check(html)


@pytest.mark.parametrize("changes", [
    {"isReplay": True}, {"isReplay": 0}, {"status": "4"}, {"status": 4.0},
    {"startTime": NOW + 10}, {"finishTime": NOW + 6}, {"streamCloseTime": NOW - 1200},
])
def test_replay_and_inconsistent_end_data_do_not_retire_a_session(record, changes):
    record["data"]["room"].update({"status": 4, **changes})
    assert mobile.observe_share(page(record), UID, RID, SESSION, NOW)["state"] == "unknown"


def card(uid=UID):
    return {"web_rid": RID if uid == UID else "otherRoom",
            "room": {"owner": {"sec_uid": uid}, "id_str": SESSION if uid == UID else "1234"}}


def listing(*cards):
    return page({"categoryLevel": 1, "roomsData": {"data": cards}}, kind="pace")


def test_find_cards_requires_one_matching_top_level_owner():
    assert share.find_cards(listing(card("other"), card()), {UID}) == {UID: (RID, SESSION)}
    for html in (
        listing(card("other")), listing(card(), card()), listing(card()) * 2,
        listing(dict(card(), secUid="other")), listing(dict(card(), web_rid="../invalid")),
        listing({"recommendations": [card()]}),
    ):
        assert share.find_cards(html, {UID}) == {}


def test_conflicting_room_or_session_is_not_a_candidate():
    other = dict(card("other"), web_rid=RID)
    same_session = card("other")
    same_session["room"]["id_str"] = SESSION
    for html in (
        listing(card(), other), listing(card(), same_session),
        listing(dict(card(), room={**card()["room"], "webRid": "different"})),
    ):
        assert share.find_cards(html, {UID}) == {}


@pytest.fixture
def cli(monkeypatch, capsys):
    site = SimpleNamespace(seconds=0, calls=[], replies=[])

    def advance(seconds):
        site.seconds += seconds

    def request(session, method, url, **kwargs):
        assert method == "GET" and kwargs["stream"] and not kwargs["allow_redirects"]
        site.calls.append((site.seconds, url))
        response = site.replies.pop(0)
        if isinstance(response, Exception):
            raise response
        response.headers.setdefault("Date", formatdate(NOW + site.seconds, usegmt=True))
        return response

    def run(lines, *args):
        monkeypatch.setattr(share.sys, "stdin", io.StringIO(lines))
        monkeypatch.setattr(share.sys, "argv", ["probe", *args])
        try:
            share.main()
        finally:
            output = capsys.readouterr()
            for token in (UID, RID, SESSION, "https://", "private", str(NOW - 40), str(NOW - 1000)):
                assert token not in output.out + output.err
        return [json.loads(line) for line in output.out.splitlines()]

    clock = SimpleNamespace(monotonic=lambda: site.seconds, time=lambda: NOW + site.seconds, sleep=advance)
    monkeypatch.setattr(share, "time", clock)
    monkeypatch.setattr(mobile, "time", clock)
    monkeypatch.setattr(share.logging, "disable", lambda level: None)
    monkeypatch.setattr(requests.Session, "request", request)
    def fetch(url=MOBILE, **kwargs):
        with requests.Session() as session:
            return mobile.fetch_page(SimpleNamespace(session=session), url, **kwargs)

    site.run, site.fetch = run, fetch
    return site


@pytest.mark.parametrize("url", [
    MOBILE + "?token=private", MOBILE + "#private", MOBILE.replace(SESSION, "0"),
    MOBILE.replace("webcast.amemv.com", "example.invalid"), MOBILE.replace("https:", "http:"),
    CATEGORY + "1", CATEGORY + "?key=private", CATEGORY.replace("live.", "live.private."),
])
def test_production_fetch_rejects_noncanonical_targets_before_sending(cli, url):
    html, now, stats = cli.fetch(url)
    assert html is now is None and stats["reason"] == "invalid_target"
    assert not cli.calls and "private" not in repr(stats)


@pytest.mark.parametrize("retry, cooldown", [("1", 60), ("92", 92), ("8888", 3600), ("private", 60)])
def test_rate_limit_carries_bounded_shared_cooldown(cli, retry, cooldown):
    response = RoomResponse(status_code=429, headers={"Retry-After": retry})
    cli.replies.append(response)
    html, now, stats = cli.fetch(CATEGORY)
    assert not html and not now and stats["reason"] == "rate_limited" and stats["cooldown"] == cooldown
    assert "private" not in repr(stats) and cli.calls == [(0, CATEGORY)] and response.closed


@pytest.mark.parametrize("reason", ["paused", "cancelled", "timeout"])
def test_interruption_before_send_or_during_read_discards_complete_html(cli, record, reason):
    stop, pause = Event(), Event()

    def interrupt():
        if reason == "timeout":
            cli.seconds += mobile.BUDGET
        else:
            (stop if reason == "cancelled" else pause).set()

    def chunks():
        yield page(record).encode()
        interrupt()

    response = RoomResponse(chunks=chunks())
    cli.replies.append(response)
    html, now, stats = cli.fetch(stopped=stop, paused=pause.is_set)
    assert html is now is None and stats["reason"] == reason and response.closed
    if reason != "timeout":
        assert cli.fetch(stopped=stop, paused=pause.is_set)[2]["reason"] == reason
    assert cli.calls == [(0, MOBILE)]


def test_adapter_cooldown_race_is_reported_without_exception_text(cli):
    cli.replies.append(ProfileAccessError("private", "rate_limited", 32))
    html, now, stats = cli.fetch()
    assert html is now is None and stats["reason"] == "rate_limited" and stats["cooldown"] == 32
    assert "private" not in repr(stats) and cli.calls == [(0, MOBILE)]


def test_oversized_body_discarded_before_parsing(cli, record):
    cli.replies.append(RoomResponse(chunks=[page(record).encode(), b"x" * mobile.MAX_PAGE]))
    html, now, stats = cli.fetch()
    assert html is now is None and stats["reason"] == "oversized"


def test_category_cli_pins_exact_card_and_checks_advancement_across_rounds(cli, record):
    cli.replies.append(RoomResponse(text=listing(card("other"), card())))
    for offset in (10, 70, 250):
        record["data"]["room"].update(lastPingTime=NOW + offset - 40, finishTime=NOW + offset - 40)
        cli.replies.append(RoomResponse(text=page(record)))
    result, first, absent, second, third = cli.run(
        f"{PROFILE}\n{PROFILE}_absent", "--category", CATEGORY, "--rounds", "3")
    assert result["matched"] == 1
    assert absent["sample"] == 2 and absent["state"] == "unknown" and absent["skipped"] == "no_unique_card"
    assert [r["state"] for r in (first, second, third)] == ["live"] * 3
    assert second["advanced"] and third["advanced"]
    assert cli.calls == [(0, CATEGORY), (10, MOBILE), (70, MOBILE), (250, MOBILE)]


@pytest.mark.parametrize("delta", [0, -1])
def test_fresh_but_frozen_or_regressing_heartbeat_is_unknown(cli, record, delta):
    cli.replies.append(RoomResponse(text=page(record)))
    record["data"]["room"]["lastPingTime"] += delta
    cli.replies.append(RoomResponse(text=page(record)))
    first, second = cli.run(DIRECT, "--rounds", "2")
    assert first["state"] == "live" and second["state"] == "unknown"
    assert second["reason"] == "heartbeat_not_advancing" and not second["advanced"]
    assert cli.calls == [(0, MOBILE), (60, MOBILE)]


@pytest.mark.parametrize("lines, args", [
    (DIRECT + "?token=private", ()),
    (DIRECT.replace("webcast.amemv.com", "example.invalid"), ()),
    (DIRECT.replace(RID, "../invalid"), ()),
    (DIRECT + "\n" + DIRECT, ()),
    (DIRECT + "\n" + DIRECT.replace(UID, "different"), ()),
    (PROFILE, ("--category", CATEGORY + "?token=private")),
    (PROFILE, ("--category", "https://example.invalid/category/1")),
    (DIRECT, ("--rounds", "4")),
])
def test_cli_rejects_invalid_links_or_budget_before_requests(cli, lines, args):
    with pytest.raises(SystemExit) as caught:
        cli.run(lines, *args)
    assert caught.value.code and "private" not in str(caught.value) and not cli.calls


@pytest.mark.parametrize("headers, reason", [
    ({"Date": formatdate(NOW - 31, usegmt=True)}, "stale_page"),
    ({"Date": formatdate(NOW + 31, usegmt=True)}, "stale_page"),
    ({"Age": "31"}, "stale_page"),
    ({"Date": ""}, "invalid_date"),
])
def test_uncertain_server_date_invalidates_live_share(cli, record, headers, reason):
    cli.replies.append(RoomResponse(text=page(record), headers=headers))
    row, = cli.run(DIRECT)
    assert row["state"] == "unknown" and row["reason"] == reason


@pytest.mark.parametrize("response, reason", [
    (RoomResponse(text="<title>安全验证</title>"), "challenge"),
    (RoomResponse(text="<script>__ac_nonce</script>"), "challenge"),
    (RoomResponse(status_code=302), "redirect"),
    (RoomResponse(status_code=429), "rate_limited"),
    (RoomResponse(status_code=403), "restricted"),
])
def test_share_restriction_cancels_remaining_accounts_and_rounds(cli, response, reason):
    cli.replies.append(response)
    other = DIRECT.replace(UID, "other").replace(RID, "other_room").replace(SESSION, "98765")
    row, = cli.run(f"{DIRECT}\n{other}", "--rounds", "3")
    assert row["state"] == "unknown" and row["reason"] == reason
    assert cli.calls == [(0, MOBILE)] and response.closed


def test_category_challenge_stops_before_embedded_card(cli):
    cli.replies.append(RoomResponse(text="<title>安全验证</title>" + listing(card())))
    row, = cli.run(PROFILE, "--category", CATEGORY, "--rounds", "3")
    assert row["reason"] == "challenge" and row["matched"] == 0
    assert cli.calls == [(0, CATEGORY)]


def test_network_failure_is_redacted_and_next_account_waits(cli):
    cli.replies.extend([requests.ReadTimeout("private"), RoomResponse(text="")])
    other = DIRECT.replace(UID, "other").replace(RID, "other_room").replace(SESSION, "98765")
    first, second = cli.run(f"{DIRECT}\n{other}")
    assert first["network_kind"] == "read_timeout" and second["reason"] == "empty"
    assert cli.calls == [(0, MOBILE), (10, MOBILE.replace(SESSION, "98765"))]
