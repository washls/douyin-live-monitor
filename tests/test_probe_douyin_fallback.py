"""The comparison runs entirely on synthetic room pages and Webcast responses."""

import io
import json
from types import SimpleNamespace

import pytest
import requests

from tools import probe_douyin_fallback as fallback
from test_douyin_client import FakeResponse, RoomResponse, live_room_page


UID = "synthetic_owner"
KEY = "demo204"
OWNER = {"sec_uid": UID}
LIVE = {"owner": OWNER, "status": 2}


def payload(room, **extra):
    return {"status_code": 0, "data": {"room": room, **extra}}


@pytest.mark.parametrize("data, state, address", [
    (payload({**LIVE, "web_rid": KEY}), "live", "reference"),
    (payload({"anchor": {"secUid": UID, "webRid": "other"}, "status": 4}), "offline", "different"),
    (payload({**LIVE, "room_id": "987"}), "live", "none"),
    (payload(LIVE, user={"web_rid": KEY}), "live", "none"),
    (payload({"owner": OWNER}, status=2, user={"live_status": 1}), "unknown", "none"),
    (payload({"owner": OWNER, "status": "2", "web_rid": KEY}), "unknown", "reference"),
])
def test_only_room_status_and_web_address_are_observations(data, state, address):
    result = fallback.examine(data, UID, KEY)
    assert (result["state"], result["address"]) == (state, address)
    assert UID not in repr(result) and KEY not in repr(result)


@pytest.mark.parametrize("data, reason", [
    ({"data": {"room": LIVE}}, "missing_code"),
    ({**payload(LIVE), "status_code": False}, "missing_code"),
    ({**payload(LIVE), "status_code": 123}, "business_error"),
    (payload(LIVE, rooms=[LIVE]), "missing_unique_room"),
    (payload({"status": 2}, user=OWNER), "missing_owner"),
    (payload({**LIVE, "anchor": {"secUid": "wrong"}}), "owner_mismatch"),
    (payload(LIVE, user={"sec_uid": UID, "secUid": "wrong"}), "owner_mismatch"),
    (payload({**LIVE, "web_rid": KEY, "webRid": "other"}), "invalid_or_conflicting_address"),
    (payload(LIVE, live_status=0), "status_conflict"),
])
def test_ambiguous_or_unbound_response_provides_no_evidence(data, reason):
    result = fallback.examine(data, UID, KEY)
    assert result["reason"] == reason
    assert "state" not in result and "address" not in result


@pytest.fixture
def site(monkeypatch):
    record = SimpleNamespace(now=0, calls=[], pages={}, reply=RoomResponse(text=json.dumps(payload(LIVE))))
    record.profiles = []
    record.profile = FakeResponse(payload={"status_code": 0, "user": {**OWNER, "live_status": 0}})

    def advance(seconds):
        record.now += seconds

    def request(session, method, url, **kwargs):
        assert method == "GET" and kwargs["allow_redirects"] is False
        if url.endswith("/user/profile/other/"):
            record.profiles.append(kwargs["params"]["sec_user_id"])
            if isinstance(record.profile, Exception):
                raise record.profile
            return record.profile
        if url.endswith("/webcast/room/info_by_user/"):
            record.calls.append((record.now, kwargs["params"]["sec_user_id"]))
            if isinstance(record.reply, Exception):
                raise record.reply
            return record.reply
        assert url.startswith("https://live.douyin.com/")
        key = url.rsplit("/", 1)[1]
        return record.pages.get(key, RoomResponse(text=live_room_page(key, UID, room={"status": 2})))

    monkeypatch.setattr(fallback, "time", SimpleNamespace(monotonic=lambda: record.now, sleep=advance))
    monkeypatch.setattr(fallback.DouyinClient, "_validate_redirect_target", staticmethod(lambda url: url))
    monkeypatch.setattr(fallback.DouyinClient, "_ensure_cookies", lambda self: True)
    monkeypatch.setattr(requests.Session, "request", request)
    return record


@pytest.mark.parametrize("response, reason", [
    (RoomResponse(status_code=429), "rate_limited"),
    (RoomResponse(status_code=302), "redirect"),
    (RoomResponse(status_code=403), "restricted"),
    (RoomResponse(text="<title>安全验证</title>"), "challenge"),
    (RoomResponse(text=json.dumps({"message": "请完成安全验证"})), "restricted"),
    (RoomResponse(text=json.dumps({"status_code": 1, "status_msg": "请先登录"})), "restricted"),
    (RoomResponse(text=json.dumps({"data": {"prompt": "操作太频繁"}})), "restricted"),
])
def test_probe_stops_entire_run_on_access_controls(site, response, reason):
    site.reply = response
    rows = []
    fallback.compare([KEY, "other"], 3, rows.append)
    assert len(rows) == 1 and rows[0]["probe"]["reason"] == reason
    assert site.calls == [(0, UID)] and response.closed


def test_reference_limit_stops_before_webcast(site):
    site.pages[KEY] = RoomResponse(status_code=429)
    rows = []
    fallback.compare([KEY, "other"], 3, rows.append)
    assert len(rows) == 1 and rows[0]["skipped"] == "rate_limited"
    assert not site.calls


@pytest.mark.parametrize("response, reason", [
    (requests.Timeout("private_target"), "timeout"),
    (requests.ConnectionError("private_target"), "network"),
    (RoomResponse(text="private_target"), "invalid_json"),
    (RoomResponse(text=" "), "empty"),
    (RoomResponse(chunks=[b"X" * fallback.MAX_BODY, b"Y"]), "oversized"),
])
def test_failed_probe_does_not_retry_or_emit_private_data(site, response, reason):
    site.reply = response
    rows = []
    fallback.compare([KEY], 1, rows.append)
    result = rows[0]["probe"]
    assert result["reason"] == reason and result["state"] == "unknown"
    assert site.calls == [(0, UID)]
    assert not any(token in repr(rows) for token in (UID, KEY, "private_target", "https://"))


@pytest.mark.parametrize("exc, kind", [
    (requests.ConnectTimeout, "connect_timeout"),
    (requests.ReadTimeout, "read_timeout"),
    (requests.ConnectionError, "connection"),
    (requests.exceptions.SSLError, "tls"),
    (requests.exceptions.ChunkedEncodingError, "incomplete_response"),
])
def test_network_subtypes_never_leak_error_text(site, exc, kind):
    site.reply = exc("private_target")
    rows = []
    fallback.compare([KEY], 1, rows.append)
    assert rows[0]["probe"]["network_kind"] == kind
    assert site.calls == [(0, UID)] and "private_target" not in repr(rows)


def test_valid_but_late_reply_has_no_effect(site):
    def delayed():
        yield json.dumps(payload({**LIVE, "web_rid": KEY})).encode()
        site.now += fallback.BUDGET

    site.reply = RoomResponse(chunks=delayed())
    rows = []
    fallback.compare([KEY], 1, rows.append)
    result = rows[0]["probe"]
    assert (result["reason"], result["state"], result["address"]) == ("timeout", "unknown", "none")


def test_compare_deduplicates_accounts_and_spaces_rounds(site):
    site.pages["second"] = RoomResponse(text=live_room_page("second", "another", room={"status": 4}))
    rows = []
    fallback.compare([KEY, "second", "alias"], 3, rows.append)
    assert [r["sample"] for r in rows if r.get("skipped") == "duplicate"] == [3]
    assert [r["round"] for r in rows if "probe" in r] == [1, 1, 2, 2, 3, 3]
    assert site.calls == [(0, UID), (10, "another"), (60, UID), (70, "another"),
                          (240, UID), (250, "another")]


def test_reference_must_still_belong_to_same_account(site):
    rows = []

    def change_owner(row):
        rows.append(row)
        site.pages[KEY] = RoomResponse(text=live_room_page(KEY, "replacement", room={"status": 2}))

    fallback.compare([KEY], 2, change_owner)
    assert rows[1]["skipped"] == "room_identity_mismatch"
    assert site.calls == [(0, UID)]


def test_empty_profile_still_allows_controlled_observation_without_a_room(site):
    site.profile = FakeResponse(text="")
    site.reply = RoomResponse(text=json.dumps(payload({**LIVE, "web_rid": KEY})))
    rows = []
    fallback.compare([UID], 1, rows.append, profiles=True)
    assert rows[0]["profile"] == "unknown" and "room" not in rows[0]
    assert rows[0]["profile_bytes"] == 0 and rows[0]["profile_reason"] == "empty_response"
    assert rows[0]["probe"]["address"] == "candidate"
    assert site.calls == [(0, UID)] and UID not in repr(rows) and KEY not in repr(rows)
    assert site.profiles == [UID]


@pytest.mark.parametrize("code, reason", [(403, "restricted"), (444, "restricted"), (429, "rate_limited")])
def test_profile_access_control_stops_entire_run(site, code, reason):
    site.profile = FakeResponse(status_code=code)
    rows = []
    fallback.compare([UID, "other"], 3, rows.append, profiles=True)
    assert len(rows) == 1 and rows[0]["skipped"] == reason
    assert site.profiles == [UID] and not site.calls


@pytest.mark.parametrize("data", [
    {"status_code": 1, "status_msg": "请先登录"},
    {"data": {"prompt": "访问过于频繁"}},
    {"message": "captcha required"},
])
def test_json_profile_restriction_stops_before_probe(site, data):
    site.profile = FakeResponse(payload=data)
    rows = []
    fallback.compare([UID, "other"], 3, rows.append, profiles=True)
    assert len(rows) == 1 and rows[0]["skipped"] == "restricted"
    assert site.profiles == [UID] and not site.calls
    assert "captcha" not in repr(rows)


def test_profile_network_failure_skips_current_probe_only(site):
    site.profile = requests.ConnectionError("do_not_print")
    rows = []
    fallback.compare([UID, "other"], 1, rows.append, profiles=True)
    assert [r["skipped"] for r in rows] == ["network", "network"]
    assert site.profiles == [UID, "other"] and not site.calls and "do_not_print" not in repr(rows)


def test_profile_bio_and_room_title_are_not_api_access_messages(site):
    site.profile = FakeResponse(payload={
        "status_code": 0, "user": {**OWNER, "live_status": 1, "signature": "验证码"},
    })
    site.reply = RoomResponse(text=json.dumps(payload({**LIVE, "title": "请完成安全验证"})))
    rows = []
    fallback.compare([UID], 1, rows.append, profiles=True)
    assert rows[0]["profile"] == rows[0]["probe"]["state"] == "live"


def test_profile_cli_reports_both_observations_independently(site, monkeypatch, capsys):
    monkeypatch.setattr(fallback.sys, "stdin", io.StringIO(f"https://www.douyin.com/user/{UID}\n"))
    monkeypatch.setattr(fallback.sys, "argv", ["probe", "--profiles"])
    monkeypatch.setattr(fallback.logging, "disable", lambda level: None)
    fallback.main()
    output = capsys.readouterr()
    row = json.loads(output.out)
    assert row["profile"] == "offline" and row["probe"]["state"] == "live"
    assert site.profiles == [UID] and site.calls == [(0, UID)] and UID not in output.out + output.err


@pytest.mark.parametrize("suffix", ["?token=private", "#private", "/another", "?sec_uid=other"])
def test_profile_input_must_be_a_clean_url(suffix):
    assert not fallback.account_key(f"https://www.douyin.com/user/{UID}{suffix}")


def test_cli_deduplicates_urls_and_redacts_failures(site, monkeypatch, capsys):
    line = f"https://live.douyin.com/{KEY}"
    site.reply = requests.ConnectionError(f"{line}?token=do_not_print")
    monkeypatch.setattr(fallback.sys, "stdin", io.StringIO(f"{line}\n{line}/\n"))
    monkeypatch.setattr(fallback.sys, "argv", ["probe"])
    monkeypatch.setattr(fallback.logging, "disable", lambda level: None)
    fallback.main()
    output = capsys.readouterr()
    assert json.loads(output.out)["probe"]["reason"] == "network"
    assert site.calls == [(0, UID)]
    assert not any(secret in output.out + output.err for secret in (UID, KEY, "do_not_print", "https://"))


@pytest.mark.parametrize("rounds, lines", [
    ("4", [KEY]), ("1", [KEY + "?token=private"]), ("1", [str(i) for i in range(1, 14)]),
])
def test_cli_rejects_over_budget_or_sensitive_input_before_traffic(site, monkeypatch, capsys, rounds, lines):
    urls = "\n".join("https://live.douyin.com/" + key for key in lines)
    monkeypatch.setattr(fallback.sys, "stdin", io.StringIO(urls))
    monkeypatch.setattr(fallback.sys, "argv", ["probe", "--rounds", rounds])
    monkeypatch.setattr(fallback.logging, "disable", lambda level: None)
    with pytest.raises(SystemExit) as caught:
        fallback.main()
    assert caught.value.code == 2 and not site.calls
    assert "private" not in capsys.readouterr().err
