from __future__ import annotations

from pathlib import Path
from typing import Any, Optional
import json
from unittest.mock import Mock

import requests
import pytest

from douyin_monitor import douyin_client
from douyin_monitor.douyin_client import DouyinClient, compact_log_preview
from douyin_monitor.platform_clients import DouyinAdapter


PROJECT_ROOT = Path(__file__).resolve().parent.parent
SOURCES = {
    "api": "check_live_by_api",
    "webcast_info_by_user": "check_live_by_webcast_info_by_user",
    "html": "check_live_by_html",
    "ies_api": "check_live_by_iesdouyin_api",
    "webcast_api": "check_live_by_webcast_api",
    "ies_share": "check_live_by_iesdouyin_share_page",
    "room_page": "check_live_by_room_page",
}


def test_source_runtime_files_stay_at_project_root():
    assert Path(douyin_client.RUNTIME_DIR) == PROJECT_ROOT


class FakeResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        text: str = "",
        payload: Any = None,
        url: str = "https://www.douyin.com/",
        headers: Optional[dict[str, str]] = None,
    ):
        self.status_code = status_code
        self.text = text
        self._payload = payload
        self.url = url
        self.headers = headers or {}
        self.is_redirect = status_code in {301, 302, 303, 307, 308}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        if self._payload is None:
            raise requests.JSONDecodeError("empty response", self.text, 0)
        return self._payload


class FakeSession:
    def __init__(self, api_responses):
        self.headers = {}
        self.proxies = {}
        self.trust_env = True
        self.cookies = requests.cookies.RequestsCookieJar()
        self.api_responses = list(api_responses)
        self.closed = False
        self.mounts = []

    def mount(self, prefix, adapter) -> None:
        self.mounts.append((prefix, adapter))

    def close(self) -> None:
        self.closed = True

    def get(self, url, **_kwargs):
        if url == "https://live.douyin.com":
            self.cookies.set("ttwid", "fresh-cookie", domain=".douyin.com")
            return FakeResponse(url=url, text="ok")
        if url.endswith("/aweme/v1/web/user/profile/other/"):
            return self.api_responses.pop(0)
        return FakeResponse(url=url, text="ok")


def build_client_with_stale_session(monkeypatch, replacement_session):
    client = DouyinClient()
    stale_session = FakeSession([FakeResponse(text="")])
    stale_session.cookies.set("ttwid", "stale-cookie", domain=".douyin.com")
    client.session.close()
    client.session = stale_session
    client._cookies_initialized = True
    monkeypatch.setattr(
        douyin_client.requests,
        "Session",
        lambda: replacement_session,
    )
    return client, stale_session


def test_profile_poll_preserves_session_and_uses_only_required_query_fields():
    client = DouyinClient()
    client.session.cookies.set("msToken", "server-value", domain=".douyin.com")
    client.session.get = Mock(return_value=FakeResponse(payload={
        "status_code": 0, "user": {"sec_uid": "example", "live_status": 0},
    }))
    try:
        for _ in range(2):
            result = client.check_live_by_api("example")
            assert result["determined"] and not result["is_live"]
        assert client.session.get.call_count == 2
        for request in client.session.get.call_args_list:
            assert request.kwargs["params"] == {
                "device_platform": "webapp", "aid": "6383", "sec_user_id": "example",
            }
            assert request.kwargs["allow_redirects"] is False
        assert client.session.cookies.get("msToken") == "server-value"
    finally:
        client.close()


def test_profile_redirect_does_not_confirm_status_or_start_fresh_session():
    client = DouyinClient()
    client.session.get = Mock(return_value=FakeResponse(status_code=302, headers={
        "Location": "https://www.douyin.com/passport/verify",
    }))
    client._refresh_auth_session = Mock(side_effect=AssertionError)
    try:
        result = client.check_live_by_api("example")
        assert not result["determined"] and result["error_kind"] == "restricted"
        client.session.get.assert_called_once()
    finally:
        client.close()


def test_empty_profile_api_response_rebuilds_session_and_retries_once(monkeypatch):
    replacement = FakeSession(
        [
            FakeResponse(
                payload={
                    "status_code": 0,
                    "user": {
                        "nickname": "恢复主播",
                        "sec_uid": "sec-test",
                        "live_status": 1,
                        "room_id": "123456",
                    },
                }
            )
        ]
    )
    client, stale_session = build_client_with_stale_session(
        monkeypatch, replacement
    )

    result = client.check_live_by_api("sec-test")
    assert not replacement.api_responses
    assert result["retries"] == 1
    assert result["is_live"] is True
    assert result["nickname"] == "恢复主播"
    assert result["determined"] is True
    assert client.session is replacement
    assert stale_session.closed is True


def test_repeated_empty_profile_api_response_stays_indeterminate(monkeypatch):
    replacement = FakeSession([FakeResponse(text="")])
    client, _stale_session = build_client_with_stale_session(
        monkeypatch, replacement
    )

    result = client.check_live_by_api("sec-test")

    assert result["is_live"] is False
    assert result["determined"] is False
    assert result["error"] == "profile_api_empty_response"
    assert not replacement.api_responses
    assert result["retries"] == 1


def test_log_preview_is_single_line_and_bounded():
    preview = compact_log_preview("<style>\n  color: red;\n</style>", limit=20)

    assert preview == "<style> color: red;"
    assert "\n" not in preview
    assert len(preview) <= 20


def test_unavailable_primary_api_does_not_become_confirmed_offline(monkeypatch):
    client = DouyinClient()
    unavailable = {
        "is_live": False,
        "room_id": "",
        "title": "",
        "nickname": "",
        "method": "api",
        "determined": False,
        "error": "profile_api_empty_response",
    }

    monkeypatch.setattr(client, "_ensure_cookies", lambda: True)
    monkeypatch.setattr(client, "check_live_by_api", lambda _uid: unavailable)

    def offline(method):
        return {
            "is_live": False,
            "room_id": "",
            "title": "",
            "nickname": "",
            "method": method,
        }

    monkeypatch.setattr(
        client,
        "check_live_by_webcast_info_by_user",
        lambda _uid: offline("webcast_info_by_user"),
    )
    monkeypatch.setattr(
        client,
        "check_live_by_profile_live_link",
        lambda _uid: offline("profile_live_link"),
    )
    monkeypatch.setattr(
        client, "check_live_by_html", lambda _uid: offline("html")
    )
    monkeypatch.setattr(
        client,
        "check_live_by_iesdouyin_api",
        lambda _uid: offline("ies_api"),
    )
    monkeypatch.setattr(
        client,
        "check_live_by_webcast_api",
        lambda _uid: offline("webcast_api"),
    )
    monkeypatch.setattr(
        client,
        "check_live_by_iesdouyin_share_page",
        lambda _uid: offline("ies_share"),
    )

    result = client.check_live(sec_uid="sec-test")

    assert result["is_live"] is False
    assert result["indeterminate"] is True
    assert result["error"] == "profile_api_empty_response"


def test_unverified_share_link_is_indeterminate(monkeypatch):
    client = DouyinClient()
    monkeypatch.setattr(client, "_ensure_cookies", lambda: True)
    monkeypatch.setattr(client.session, "get", Mock(side_effect=requests.Timeout()))
    def resolve(_url):
        client._cached_room_id = "123"
        return "https://webcast.amemv.com/reflow/123"

    monkeypatch.setattr(client, "resolve_short_link", resolve)
    monkeypatch.setattr(client, "extract_sec_uid", lambda _url: "sec-test")
    monkeypatch.setattr(
        client,
        "check_live_by_iesdouyin_api",
        lambda _uid: {"is_live": False, "nickname": "仅昵称", "method": "ies_api"},
    )

    result = client.check_live(target_url="https://v.douyin.com/a/")

    assert result["is_live"] is False
    assert result["indeterminate"] is True
    assert result["methods_tried"] == ["api"]
    assert result["source_diagnostics"]["room_page"]["reason"] == "no_web_rid"
    assert result["room_id"] == "123"


def test_redirect_rejects_private_or_untrusted_targets(monkeypatch):
    monkeypatch.setattr(
        douyin_client.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [(None, None, None, None, ("127.0.0.1", 443))],
    )
    with pytest.raises(ValueError, match="非公网"):
        DouyinClient._validate_redirect_target("https://v.douyin.com/a/")
    with pytest.raises(ValueError, match="不受信任"):
        DouyinClient._validate_redirect_target("https://example.com/a/")


def test_client_close_releases_session():
    client = DouyinClient()
    session = client.session

    client.close()

    assert client.session is None
    assert session is not None


def _offline(method):
    return {
        "is_live": False,
        "room_id": "",
        "title": "",
        "nickname": "主播",
        "method": method,
        "determined": True,
    }


def _configure_detection_stubs(monkeypatch, client, calls):
    monkeypatch.setattr(client, "_ensure_cookies", lambda: True)
    for name, method in (
        ("check_live_by_api", "api"),
        ("check_live_by_webcast_info_by_user", "webcast_info_by_user"),
        ("check_live_by_profile_live_link", "profile_live_link"),
        ("check_live_by_html", "html"),
        ("check_live_by_iesdouyin_api", "ies_api"),
        ("check_live_by_webcast_api", "webcast_api"),
        ("check_live_by_iesdouyin_share_page", "ies_share"),
    ):
        monkeypatch.setattr(
            client,
            name,
            lambda _uid, method=method: calls.append(method) or _offline(method),
        )


def test_profile_only_ordinary_poll(monkeypatch):
    client = DouyinClient()
    calls = []
    _configure_detection_stubs(monkeypatch, client, calls)
    client._monotonic = lambda: 101.0

    result = client.check_live(sec_uid="sec-test")

    assert result["method"] == "api"
    assert result["determined"] and not result["is_live"]
    assert calls == ["api"]


@pytest.mark.parametrize("votes,expected", [
    ("L??????", True), ("O??????", False), ("O?????L", True),
    ("?OOOOOL", True), ("OLLLLLO", False), ("?LLLLL?", None),
    ("??????O", False), ("???????", None), ("LOOOOOO", True),
])
def test_only_validated_sources_decide_in_diagnostic_round(monkeypatch, votes, expected):
    client = DouyinClient()
    monkeypatch.setattr(client, "_ensure_cookies", lambda: True)
    calls = []

    def check(arg, *, name, expected_sec_uid=None):
        calls.append(name)
        if name == "room_page":
            assert (arg, expected_sec_uid) == ("101", "test")
        vote = votes[list(SOURCES).index(name)]
        return {**_offline(name), "is_live": vote == "L", "determined": vote != "?",
                "error": "unavailable" if vote == "?" else "",
                "room_id": "202", "web_rid": "101", "title": name if vote == "L" else ""}

    for name, attr in SOURCES.items():
        monkeypatch.setattr(client, attr, lambda arg, name=name, **kw: check(arg, name=name, **kw))
    try:
        result = client.check_live(sec_uid="test", diagnose=True)
        assert len(calls) == 7 and set(calls) == set(SOURCES)
        assert result["methods_tried"] == calls
        if expected is None:
            assert result["indeterminate"] and result["error"] and not result["is_live"]
        else:
            assert result["is_live"] is expected and result["determined"]
            assert not result.get("indeterminate") and not result.get("error")
            if expected:
                assert result["title"] == ("api" if votes[0] == "L" else "room_page")
    finally:
        client.close()


@pytest.mark.parametrize("room_id,web_rid", [("", ""), ("", "101"), ("202", ""), ("0", "101")])
def test_only_web_number_is_needed_for_bound_room_check(monkeypatch, room_id, web_rid):
    client = DouyinClient()
    monkeypatch.setattr(client, "_ensure_cookies", lambda: True)
    for name, attr in SOURCES.items():
        result = {**_offline(name), "determined": name == "room_page",
                  "room_id": room_id, "web_rid": web_rid}
        monkeypatch.setattr(client, attr, Mock(return_value=result))
    try:
        result = client.check_live(sec_uid="test")
        if web_rid:
            assert result["determined"] and not result["is_live"]
            client.check_live_by_room_page.assert_called_once_with(web_rid, expected_sec_uid="test")
        else:
            assert result["indeterminate"]
            assert "room_page" not in result["methods_tried"]
            client.check_live_by_room_page.assert_not_called()
    finally:
        client.close()


@pytest.mark.parametrize("name", SOURCES)
@pytest.mark.parametrize("state", ["live", "offline", "missing", "invalid", "wrong_user", "failed"])
def test_strategy_evidence_is_bound_to_explicit_status(monkeypatch, name, state):
    client = DouyinClient()
    uid = "other" if state == "wrong_user" else "test"
    user = {"sec_uid": uid, "nickname": "示例主播"}
    room = {"owner": user, "id_str": "202"}
    if state != "missing":
        user["live_status"] = {"offline": "0", "invalid": "bad"}.get(state, 1)
        room["status"] = {"offline": 4, "invalid": True}.get(state, 2)
    payload = {
        "api": {"status_code": 0, "user": user},
        "webcast_info_by_user": {"status_code": 0, "data": {"room": room}},
        "ies_api": {"status_code": 0, "user_info": user},
        "webcast_api": {"status_code": 0, "data": user},
    }.get(name)
    data = json.dumps({"user": user})
    page = (f'<script id="RENDER_DATA">{data}</script>' if name == "html"
            else f"<script>window.__INITIAL_STATE__ = {data};</script>") + "x" * 6000
    url = ("https://www.douyin.com/user/test" if name == "html"
           else "https://www.iesdouyin.com/share/user/test")
    response = FakeResponse(payload=payload, text=page, url=url)
    get = Mock(return_value=response)
    read_room = Mock(return_value=live_room_page(sec_uid=uid, room=room))
    if state == "failed":
        get.side_effect = read_room.side_effect = requests.Timeout()
    monkeypatch.setattr(client.session, "get", get)
    monkeypatch.setattr(client, "_get_live_room_page", read_room)
    try:
        if name == "room_page":
            result = client.check_live_by_room_page("100000001", expected_sec_uid="test")
            assert read_room.call_count == 1
        else:
            result = getattr(client, SOURCES[name])("test")
            assert get.call_count == 1
        expected = state if state in {"live", "offline"} else "unknown"
        assert client._evidence(result).decision.value == expected
    finally:
        client.close()


@pytest.mark.parametrize("name", ["html", "ies_share"])
@pytest.mark.parametrize("html", [
    '直播中 <a href="https://live.douyin.com/101">正在直播</a>',
    '<script id="RENDER_DATA">{"recommend":{"live_status":1}}</script>',
    '<title>安全验证</title><script>window.__INITIAL_STATE__={"user":{"live_status":1}};</script>',
    '<script>window.__INITIAL_STATE__={"user":{"live_status":1}BROKEN;</script>',
])
def test_page_text_recommendations_and_challenges_do_not_vote(name, html):
    client = DouyinClient()
    url = ("https://www.douyin.com/user/test" if name == "html"
           else "https://www.iesdouyin.com/share/user/test")
    client.session.get = Mock(return_value=FakeResponse(url=url, text=html + "x" * 6000))
    try:
        result = getattr(client, SOURCES[name])("test")
        assert client._evidence(result).decision.value == "unknown"
    finally:
        client.close()


@pytest.mark.parametrize("response", [
    FakeResponse(status_code=404), FakeResponse(payload={"data": None}),
    FakeResponse(payload={"data": {}}), FakeResponse(payload={"data": []}),
    FakeResponse(payload={"status_code": 1, "data": {"room": {"status": 2}}}),
])
def test_info_by_user_unusable_response_does_not_vote(response):
    client = DouyinClient()
    client.session.get = Mock(return_value=response)
    try:
        assert client._evidence(client.check_live_by_webcast_info_by_user("test")).decision.value == "unknown"
    finally:
        client.close()


@pytest.mark.parametrize("ticks,reviews", [
    (range(0, 100, 10), [0, 50]),
    ([0, 119, 120, 200, 240], [0, 120, 240]),
])
def test_stable_offline_checks_only_two_sources(monkeypatch, ticks, reviews):
    client = DouyinClient()
    calls = []
    _configure_detection_stubs(monkeypatch, client, calls)
    client._resolved_web_room = ("test", "101")
    client.check_live_by_room_page = Mock(return_value=_offline("room_page"))
    try:
        checked = []
        for tick in ticks:
            client._monotonic = lambda: tick
            result = client.check_live(sec_uid="test")
            assert result["method"] == "room_page"
            if "api" in result["methods_tried"]:
                checked.append(tick)
        assert client.check_live_by_room_page.call_count == len(ticks)
        assert checked == reviews and calls == ["api"] * len(reviews)
    finally:
        client.close()


def test_recheck_both_until_confirmed_offline_and_after_conflict(monkeypatch):
    client = DouyinClient()
    monkeypatch.setattr(client, "_ensure_cookies", lambda: True)
    client._resolved_web_room = ("test", "101")

    def evidence(name, votes):
        return [{**_offline(name), "determined": v != "?", "is_live": v == "L"} for v in votes]

    client.check_live_by_room_page = Mock(side_effect=evidence("room_page", "LO?OOLOOO"))
    client.check_live_by_api = Mock(side_effect=evidence("api", "O?OLLOO"))
    try:
        results = [client.check_live(sec_uid="test") for _ in range(9)]
        assert [len(r["methods_tried"]) for r in results] == [1, 2, 2, 2, 2, 2, 2, 2, 1]
        assert results[2]["indeterminate"]
        assert results[4]["is_live"] and results[4]["conflict"]
    finally:
        client.close()


@pytest.mark.parametrize("status,expected", [(None, "unknown"), (4, "offline"), (2, "live")])
def test_adapter_checks_bound_room_even_when_profile_fails(monkeypatch, status, expected):
    adapter = DouyinAdapter()
    client = adapter.client
    url = "https://www.douyin.com/user/synthetic_user"
    monkeypatch.setattr(client, "resolve_short_link", lambda target: target)
    monkeypatch.setattr(client, "_ensure_cookies", lambda: True)
    monkeypatch.setattr(client, "_validate_redirect_target", lambda target: target)
    monkeypatch.setattr(client, "_refresh_auth_session", Mock(return_value=True))
    client._resolved_web_room = adapter._web_room = ("synthetic_user", "100000001")
    page = RoomResponse(text=live_room_page(room={"status": status}))
    responses = [page, FakeResponse(text=""), FakeResponse(text=""),
                 FakeResponse(payload={"data": {"room": {"status": 2}}}),
                 FakeResponse(url=url, text='x' * 6000),
                 FakeResponse(payload={"status_code": 0, "user_info": {"nickname": "示例"}}),
                 FakeResponse(payload={"status_code": 1}), FakeResponse(status_code=403)]
    get = Mock(side_effect=responses)
    monkeypatch.setattr(client.session, "get", get)
    try:
        result = adapter.check(url)
        assert result["status"] == expected
        assert result["indeterminate"] is (expected == "unknown")
        assert bool(result.get("error")) is (expected == "unknown")
        assert result["session_id"] == ("" if status is None else "200000001")
        assert result["live_url"] == "https://live.douyin.com/100000001"
        assert get.call_count == (1 if status == 2 else 3)
        if status != 2:
            assert result["source_diagnostics"]["api"]["retries"] == 1
            assert result["methods_tried"] == ["room_page", "api"]
        assert page.closed
    finally:
        adapter.close()


@pytest.mark.parametrize("status", [False, "1", 3])
def test_wrongly_typed_or_unknown_room_status_does_not_create_live_vote(status):
    client = DouyinClient()
    client.session.get = Mock(return_value=FakeResponse(payload={"data": {"room": {"status": status}}}))
    try:
        result = client.check_live_by_webcast_info_by_user("test")
        assert client._evidence(result).decision.value == ("offline" if status == 3 else "unknown")
    finally:
        client.close()


def test_untrusted_optional_room_redirect_is_an_unknown_vote(monkeypatch):
    response = RoomResponse(status_code=302, headers={"Location": "https://untrusted.invalid/101"})
    client, calls = room_client(monkeypatch, [response])
    try:
        result = client.check_live_by_room_page("101", expected_sec_uid="test")
        assert client._evidence(result).decision.value == "unknown"
        assert response.closed and len(calls) == 1
    finally:
        client.close()


def test_direct_room_resolution_supplies_web_number_only_for_matching_user(monkeypatch):
    client, calls = room_client(monkeypatch, [
        RoomResponse(text=live_room_page()),
        RoomResponse(text=live_room_page(room={"status": 4})),
    ])
    _configure_detection_stubs(monkeypatch, client, [])
    monkeypatch.setattr(client, "check_live_by_api", lambda _uid: {
        **_offline("api"), "room_id": "200000001", "determined": False,
    })
    try:
        client.resolve_live_room_url("https://live.douyin.com/100000001")
        client.check_live(sec_uid="synthetic_user")
        assert [call[0] for call in calls] == ["https://live.douyin.com/100000001"] * 2
        client.check_live(sec_uid="other")
        assert len(calls) == 2
    finally:
        client.close()


def test_slow_profile_does_not_trigger_diagnostics(monkeypatch):
    client = DouyinClient()
    calls = []
    _configure_detection_stubs(monkeypatch, client, calls)
    monkeypatch.setattr(
        client,
        "check_live_by_api",
        lambda _uid: calls.append("api") or {
            **_offline("api"), "determined": False, "error": "unavailable"
        },
    )
    ticks = iter(range(0, 1000, 46))
    client._monotonic = lambda: next(ticks)

    result = client.check_live(sec_uid="sec-test")

    assert result["indeterminate"] and not result["is_live"]
    assert calls == result["methods_tried"] == ["api"]


def test_profile_page_is_fetched_once_and_captcha_is_not_decisive(monkeypatch):
    client = DouyinClient()
    response = FakeResponse(
        text=("直播中 " * 1000),
        url="https://www.douyin.com/verify/captcha",
    )
    client.session.get = lambda *_args, **_kwargs: response

    profile = client.check_live_by_profile_live_link("sec-test")
    html = client.check_live_by_html("sec-test")

    assert profile["is_live"] is False
    assert html["is_live"] is False
    assert profile["determined"] is False
    assert len(client._profile_html_cache) == 1


@pytest.mark.parametrize(
    "body",
    [
        "<script id=\"RENDER_DATA\">{broken</script>" + "x" * 6000,
        "live.douyin.com/111 live.douyin.com/222 " + "x" * 6000,
    ],
)
def test_malformed_or_multi_room_profile_is_not_decisive(body):
    client = DouyinClient()
    response = FakeResponse(text=body, url="https://www.douyin.com/user/test")
    client.session.get = lambda *_args, **_kwargs: response

    assert client.check_live_by_profile_live_link("test")["is_live"] is False
    assert client.check_live_by_html("test")["is_live"] is False


def test_empty_webcast_json_is_unknown():
    client = DouyinClient()
    client.session.get = lambda *_args, **_kwargs: FakeResponse(payload={})

    result = client.check_live_by_webcast_info_by_user("sec-test")

    assert result["is_live"] is False
    assert result["determined"] is False


def live_room_page(web_rid="100000001", sec_uid="synthetic_user", **room_values):
    room = {"web_rid": web_rid, "roomId": "200000001",
            "anchor": {"sec_uid": sec_uid, "nickname": "示例主播"}, **room_values}
    payload = ["$", "$L12", None, {"state": {"roomStore": {"roomInfo": room}}}]
    event = [1, "d:" + json.dumps(payload)]
    return "<script>self.__pace_f.push(" + json.dumps(event) + ");</script>"


class RoomResponse(FakeResponse):
    def __init__(self, *, chunks=None, **kwargs):
        super().__init__(**kwargs)
        self.chunks = chunks
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.closed = True

    def iter_content(self, chunk_size):
        yield from self.chunks if self.chunks is not None else [self.text.encode()]


def room_client(monkeypatch, responses):
    monkeypatch.setattr(douyin_client.socket, "getaddrinfo", lambda *_a, **_kw: [
        (2, 1, 6, "", ("8.8.8.8", 443)),
    ])
    client = DouyinClient()
    calls = []
    pending = iter(responses)

    def get(url, **kwargs):
        calls.append((url, kwargs))
        return next(pending)

    client.session.get = get
    return client, calls


def test_live_room_url_resolves_only_matching_structured_anchor(monkeypatch):
    response = RoomResponse(text=live_room_page() +
                            '<a href="https://www.douyin.com/user/recommended_user">推荐</a>')
    client, calls = room_client(monkeypatch, [response])
    try:
        result = client.resolve_live_room_url("https://live.douyin.com/100000001")
        assert result == {"sec_uid": "synthetic_user", "nickname": "示例主播",
                          "web_rid": "100000001", "url": "https://www.douyin.com/user/synthetic_user"}
        assert calls[0][1]["allow_redirects"] is False
        assert calls[0][1]["stream"] is True
        assert response.closed
    finally:
        client.close()


@pytest.mark.parametrize("page", [
    live_room_page(web_rid="100000002"),
    live_room_page(sec_uid=""),
    live_room_page() + live_room_page(sec_uid="another_user"),
    '<a href="https://www.douyin.com/user/recommended_user">直播中</a>',
    '<script>self.__pace_f.push([1,"broken"]);</script>',
])
def test_room_identity_missing_or_ambiguous_is_retryable(monkeypatch, page):
    client, _calls = room_client(monkeypatch, [RoomResponse(text=page)])
    try:
        with pytest.raises(RuntimeError) as caught:
            client.resolve_live_room_url("https://live.douyin.com/100000001")
        assert caught.value.error_kind == "parse"
    finally:
        client.close()


@pytest.mark.parametrize("response,kind", [
    (RoomResponse(status_code=403), "restricted"),
    (RoomResponse(status_code=429, headers={"Retry-After": "90"}), "rate_limited"),
    (RoomResponse(text="<title>安全验证</title>"), "restricted"),
    (RoomResponse(status_code=302, headers={"Location": "/verify/captcha"}), "restricted"),
    (RoomResponse(status_code=404), "parse"),
    (RoomResponse(status_code=500), "network"),
])
def test_room_access_failures_keep_safe_retryable_classification(monkeypatch, response, kind):
    client, _calls = room_client(monkeypatch, [response])
    try:
        with pytest.raises(RuntimeError) as caught:
            client.resolve_live_room_url("https://live.douyin.com/100000001")
        assert caught.value.error_kind == kind
        assert response.closed
        if kind == "rate_limited":
            assert caught.value.cooldown == 90
    finally:
        client.close()


def test_room_redirect_private_dns_and_size_limits(monkeypatch):
    first = RoomResponse(status_code=302, headers={"Location": "https://example.com/100000001"})
    client, calls = room_client(monkeypatch, [first])
    try:
        with pytest.raises(ValueError, match="不受信任"):
            client.resolve_live_room_url("https://live.douyin.com/100000001")
        assert len(calls) == 1
        assert first.closed
        monkeypatch.setattr(douyin_client.socket, "getaddrinfo", lambda *_a, **_kw: [
            (2, 1, 6, "", ("127.0.0.1", 443)),
        ])
        with pytest.raises(ValueError, match="非公网"):
            client.resolve_live_room_url("https://live.douyin.com/100000001")
        assert len(calls) == 1
    finally:
        client.close()
    large = RoomResponse(chunks=[b"x" * (4 * 1024 * 1024 + 1)])
    client, _calls = room_client(monkeypatch, [large])
    try:
        with pytest.raises(RuntimeError) as caught:
            client.resolve_live_room_url("https://live.douyin.com/100000001")
        assert caught.value.error_kind == "parse"
        assert large.closed
    finally:
        client.close()


def test_profile_api_keeps_internal_and_web_room_ids_separate(monkeypatch):
    client = DouyinClient()
    monkeypatch.setattr(client, "_ensure_cookies", lambda: True)
    client.session.get = lambda *_a, **_kw: FakeResponse(payload={
        "status_code": 0, "user": {"sec_uid": "synthetic_user", "nickname": "示例主播",
                                   "live_status": 1, "room_id": "200000001",
                                   "web_rid": "100000001"},
    })
    try:
        result = client.check_live_by_api("synthetic_user")
        assert result["room_id"] == "200000001"
        assert result["web_rid"] == "100000001"
    finally:
        client.close()


def test_serialized_profile_room_is_reused_only_for_its_own_anchor(monkeypatch):
    client = DouyinClient()
    monkeypatch.setattr(client, "_ensure_cookies", lambda: True)
    profile = {"sec_uid": "test", "live_status": 1, "room_id_str": "202",
               "room_data": json.dumps({"status": 2, "owner": {"web_rid": "101"}})}
    client.session.get = Mock(return_value=FakeResponse(payload={"status_code": 0, "user": profile}))
    matched = Mock(return_value={**_offline("room_page"), "is_live": True, "room_id": "202"})
    monkeypatch.setattr(client, "check_live_by_room_page", matched)
    try:
        result = client.check_live(sec_uid="test")
        assert result["web_rid"] == "101" and result["room_id"] == "202"
        assert client.check_live(sec_uid="test")["is_live"]
        matched.assert_called_once_with("101", expected_sec_uid="test")
        assert client.check_live(sec_uid="other")["indeterminate"]
        assert matched.call_count == 1
    finally:
        client.close()


def test_profile_link_distinguishes_web_and_internal_room_ids(monkeypatch):
    client = DouyinClient()
    page = '<a href="https://live.douyin.com/100000001">直播中</a>' \
           '<a href="https://webcast.amemv.com/reflow/200000001">分享</a>' + "x" * 6000
    client.session.get = lambda *_a, **_kw: FakeResponse(text=page, url="https://www.douyin.com/user/test")
    try:
        result = client.check_live_by_profile_live_link("test")
        assert result["is_live"] is True
        assert "web_rid" not in result  # An unbound page link is not anchor metadata.
        assert result["room_id"] == "200000001"
    finally:
        client.close()


@pytest.mark.parametrize("user", [
    {"live_status": 1}, {"sec_uid": "elsewhere", "live_status": 1},
    {"sec_uid": "test", "room_id": 0}, {"sec_uid": "test", "live_status": False},
    {"sec_uid": "test", "live_status": 0, "room": {"status": 2}},
    {"sec_uid": "test", "live_status": 1, "room": {"owner": {"sec_uid": "other"}}},
])
def test_profile_needs_explicit_consistent_status_and_identity(monkeypatch, user):
    client = DouyinClient()
    client.session.get = Mock(return_value=FakeResponse(payload={"status_code": 0, "user": user}))
    try:
        assert client._evidence(client.check_live_by_api("test")).decision.value == "unknown"
    finally:
        client.close()


def test_profile_fast_live_does_not_wait_for_diagnostic_sources(monkeypatch, caplog):
    client = DouyinClient()
    uid = "private_profile_marker"
    monkeypatch.setattr(client, "_ensure_cookies", lambda: True)
    client.session.get = Mock(return_value=FakeResponse(text="private_body", payload={
        "status_code": 0, "user": {"sec_uid": uid, "live_status": 1, "room_id": "200000001"},
    }))
    try:
        with caplog.at_level("DEBUG", logger=douyin_client.__name__):
            result = client.check_live(sec_uid=uid)
        assert result["is_live"] and result["methods_tried"] == ["api"]
        assert result["source_diagnostics"]["api"]["fields"] == ["live_status"]
        assert "private_body" not in caplog.text and uid not in caplog.text
        assert "HTTP=200" in caplog.text and "跳过" in caplog.text
        client.session.get.assert_called_once()
    finally:
        client.close()


def test_canonical_profile_needs_no_head_and_never_reuses_another_identity():
    adapter = DouyinAdapter()
    adapter.client.session.head = Mock(side_effect=AssertionError)
    adapter.client.session.get = Mock(side_effect=AssertionError)
    try:
        for user in ("first", "second"):
            url = "https://www.douyin.com/user/" + user
            assert adapter.resolve(url)["target_id"] == user
        assert not adapter.client.extract_sec_uid("https://v.douyin.com/synthetic/")
        adapter.client.session.head.assert_not_called()
        adapter.client.session.get.assert_not_called()
    finally:
        adapter.close()


def test_profile_challenge_does_not_refresh_or_request_diagnostic_sources(monkeypatch):
    client = DouyinClient()
    monkeypatch.setattr(client, "_ensure_cookies", lambda: True)
    client._refresh_auth_session = Mock(side_effect=AssertionError)
    client.session.get = Mock(return_value=FakeResponse(text="<title>安全验证</title>"))
    try:
        result = client.check_live(sec_uid="test")
        assert result["indeterminate"] and result["error_kind"] == "restricted"
        client.session.get.assert_called_once()
        client._refresh_auth_session.assert_not_called()
    finally:
        client.close()


def test_room_challenge_pauses_only_this_source_even_after_profile_success(monkeypatch):
    first, second = DouyinClient(), DouyinClient()
    second.access = first.access
    now = 100
    for client in (first, second):
        monkeypatch.setattr(client, "_ensure_cookies", lambda: True)
        client._monotonic = lambda: now
        client._resolved_web_room = ("test", "101")
        client.check_live_by_api = Mock(return_value=_offline("api"))
        client.check_live_by_room_page = Mock(return_value={
            "method": "room_page", "error": "challenge", "error_kind": "restricted",
        })
    try:
        for now, worker in ((100, first), (110, second), (160, first), (279, second)):
            result = worker.check_live(sec_uid="test")
            assert result["determined"] and not result["is_live"]
            if worker is second:
                assert result["methods_tried"] == ["api"]
                assert result["source_diagnostics"]["room_page"]["reason"] == "restricted"
        assert first.check_live_by_room_page.call_count == 2
        second.check_live_by_room_page.assert_not_called()
        now = 280
        second.check_live_by_room_page.return_value = _offline("room_page")
        assert second.check_live(sec_uid="test")["method"] == "room_page"
        now = 290
        assert first.check_live(sec_uid="test")["method"] == "api"
        now = 350
        assert second.check_live(sec_uid="test")["method"] == "room_page"
    finally:
        first.close()
        second.close()


def test_blocked_profile_does_not_trigger_session_refresh_or_false_offline(monkeypatch):
    client = DouyinClient()
    client._monotonic = lambda: 100
    client._ensure_cookies = Mock()
    client.check_live_by_api = Mock(return_value={"error": "challenge", "error_kind": "restricted"})
    try:
        assert client.check_live(sec_uid="test")["indeterminate"]
        result = client.check_live(sec_uid="test")
        assert result["indeterminate"] and result["error_kind"] == "restricted"
        assert result["methods_tried"] == []
        client._ensure_cookies.assert_called_once()
        client.check_live_by_api.assert_called_once()
    finally:
        client.close()


def test_profile_rate_limit_skips_refresh_and_diagnostics(monkeypatch):
    client = DouyinClient()
    monkeypatch.setattr(client, "_ensure_cookies", lambda: True)
    client.session.get = Mock(return_value=FakeResponse(status_code=429, headers={"Retry-After": "90"}))
    try:
        result = client.check_live(sec_uid="test")
        assert result["indeterminate"] and result["error_kind"] == "rate_limited"
        assert result["cooldown"] == 90
        client.session.get.assert_called_once()
    finally:
        client.close()


def test_full_chain_does_not_use_internal_id_as_web_room(monkeypatch):
    client = DouyinClient()
    calls = []
    _configure_detection_stubs(monkeypatch, client, calls)
    monkeypatch.setattr(client, "check_live_by_api", lambda _uid: {
        **_offline("api"), "room_id": "200000001",
    })
    room_check = Mock(return_value={"is_live": False})
    monkeypatch.setattr(client, "check_live_by_room_page", room_check)
    try:
        result = client.check_live(sec_uid="test")
        assert result["room_id"] == "200000001"
        room_check.assert_not_called()
    finally:
        client.close()


def test_room_page_uses_structured_status_and_internal_session_id(monkeypatch):
    response = RoomResponse(text=live_room_page(room={"id_str": "200000001", "status": 2,
                                                    "title": "示例直播"}))
    client, _calls = room_client(monkeypatch, [response])
    try:
        result = client.check_live_by_room_page("100000001")
        assert result["is_live"] is True
        assert result["room_id"] == "200000001"
        assert result["web_rid"] == "100000001"
        assert response.closed
    finally:
        client.close()


def test_room_page_recommendation_cannot_confirm_target_live(monkeypatch):
    response = RoomResponse(text=live_room_page(web_rid="100000002", room={"status": 2}) + "正在直播")
    client, _calls = room_client(monkeypatch, [response])
    try:
        result = client.check_live_by_room_page("100000001")
        assert result["is_live"] is False
        assert result["determined"] is False
        assert response.closed
    finally:
        client.close()


@pytest.mark.parametrize("anchor_uid,expected_live", [
    ("synthetic_user", True), ("another_user", False), ("", False),
])
def test_room_page_requires_requested_anchor_identity(monkeypatch, anchor_uid, expected_live):
    response = RoomResponse(text=live_room_page(sec_uid=anchor_uid, room={"status": 2}))
    client, _calls = room_client(monkeypatch, [response])
    try:
        result = client.check_live_by_room_page("100000001", expected_sec_uid="synthetic_user")
        assert result["is_live"] is expected_live
        assert result["determined"] is expected_live
        if not expected_live:
            assert result["nickname"] == result["room_id"] == ""
    finally:
        client.close()


def test_full_chain_binds_room_page_to_requested_anchor(monkeypatch):
    response = RoomResponse(text=live_room_page(sec_uid="another_user", room={"status": 2}))
    client, _calls = room_client(monkeypatch, [response])
    _configure_detection_stubs(monkeypatch, client, [])
    monkeypatch.setattr(client, "check_live_by_api", lambda _uid: {
        **_offline("api"), "determined": False, "web_rid": "100000001", "room_id": "200000001",
    })
    # Auxiliary sources cannot validate a different anchor.
    for name in ("iesdouyin_api", "webcast_api", "iesdouyin_share_page"):
        monkeypatch.setattr(client, "check_live_by_" + name, lambda _uid: {"is_live": False})
    try:
        result = client.check_live(sec_uid="synthetic_user")
        assert response.closed
        assert result["is_live"] is False
        assert result["indeterminate"] is True
        assert result["nickname"] != "other"
    finally:
        client.close()


@pytest.mark.parametrize("response,kind,cooldown", [
    (RoomResponse(status_code=403), "restricted", 0),
    (RoomResponse(status_code=429, headers={"Retry-After": "90"}), "rate_limited", 90),
    (RoomResponse(status_code=500), "network", 0),
])
@pytest.mark.parametrize("confirmed_offline", [False, True])
def test_full_chain_retains_room_access_classification_and_offline_evidence(
    monkeypatch, response, kind, cooldown, confirmed_offline,
):
    client, _calls = room_client(monkeypatch, [response])
    _configure_detection_stubs(monkeypatch, client, [])
    monkeypatch.setattr(client, "check_live_by_api", lambda _uid: {
        **_offline("api"), "determined": confirmed_offline, "web_rid": "100000001",
        "room_id": "200000001",
    })
    # Only the validated profile can rescue this room failure.
    for name in ("iesdouyin_api", "webcast_api", "iesdouyin_share_page"):
        monkeypatch.setattr(client, "check_live_by_" + name, lambda _uid: {"is_live": False})
    try:
        result = client.check_live(sec_uid="synthetic_user")
        assert result["is_live"] is False
        assert result["error_kind"] == kind
        assert result.get("cooldown", 0) == cooldown
        assert response.closed
        if confirmed_offline:
            assert result["determined"] is True
            assert not result.get("indeterminate")
            assert not result.get("error")
        else:
            assert result["indeterminate"] is True
            assert result.get("error")
    finally:
        client.close()


@pytest.mark.parametrize("format", ["render", "event", "payload"])
def test_deep_room_json_is_retryable_parse_failure(monkeypatch, format):
    deeply_nested = "[" * 5000 + "{}" + "]" * 5000
    if format == "render":
        page = '<script id="RENDER_DATA">' + deeply_nested + '</script>'
    elif format == "event":
        page = '<script>self.__pace_f.push(' + deeply_nested + ');</script>'
    else:
        page = '<script>self.__pace_f.push(' + json.dumps([1, 'd:' + deeply_nested]) + ');</script>'
    client, _calls = room_client(monkeypatch, [RoomResponse(text=page)])
    try:
        with pytest.raises(RuntimeError) as caught:
            client.resolve_live_room_url("https://live.douyin.com/100000001")
        assert getattr(caught.value, "error_kind", "") == "parse"
    finally:
        client.close()


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("final_url,internal_room", [
    ("https://live.douyin.com/100000001?source=webcast&sec_uid=synthetic_user", ""),
    ("https://webcast.amemv.com/reflow/200000001?sec_uid=synthetic_user", "200000001"),
])
def test_short_link_room_cache_contains_only_internal_reflow_id(monkeypatch, cached, final_url, internal_room):
    client = DouyinClient()
    source = "https://v.douyin.com/synthetic/"
    if cached:
        client._resolved_url_cache[source] = final_url
    monkeypatch.setattr(client, "_validate_redirect_target", lambda url: url)
    head = Mock(side_effect=[FakeResponse(status_code=302, headers={"Location": final_url}), FakeResponse()])
    client.session.head = head
    try:
        assert client.resolve_short_link(source) == final_url
        assert client._cached_room_id == internal_room
        assert head.call_count == (0 if cached else 2)
    finally:
        client.close()


@pytest.mark.parametrize("share_link,internal_room", [
    ("", ""),
    ('<a href="https://webcast.amemv.com/reflow/200000001">分享</a>', "200000001"),
])
def test_html_live_link_fallback_never_uses_web_number_as_session(monkeypatch, share_link, internal_room):
    client = DouyinClient()
    page = ('<script id="RENDER_DATA">{"user":{"sec_uid":"test","live_status":1}}</script>'
            '<a href="https://live.douyin.com/100000001">直播中</a>' + share_link + "x" * 6000)
    client.session.get = lambda *_a, **_kw: FakeResponse(text=page, url="https://www.douyin.com/user/test")
    try:
        result = client.check_live_by_html("test")
        assert result["is_live"] is True
        assert result["room_id"] == internal_room
        assert "web_rid" not in result
    finally:
        client.close()


@pytest.mark.parametrize("role", ["owner", "anchor"])
def test_conflicting_inner_room_identity_is_rejected_on_resolution_and_poll(monkeypatch, role):
    client = DouyinClient()
    page = live_room_page("101", "alice", room={"status": 2, "title": "wrong", role: {"sec_uid": "bob"}})
    monkeypatch.setattr(client, "_get_live_room_page", lambda _url: page)
    try:
        result = client.check_live_by_room_page("101", expected_sec_uid="alice")
        assert not result["determined"] and result["error"] == "room_identity_mismatch"
        assert not result["title"] and not result["room_id"]
        with pytest.raises(douyin_client.ProfileAccessError):
            client.resolve_live_room_url("https://live.douyin.com/101")
        assert not client.room_cache.lookup("alice")
    finally:
        client.close()


@pytest.mark.parametrize("target,expected", [
    ("https://www.douyin.com/user/alice?next=/user/bob", "alice"),
    ("https://www.douyin.com/?next=/user/bob&sec_user_id=alice", "alice"),
    ("https://www.douyin.com/?next=/user/bob", ""),
    ("https://www.douyin.com/user/alice?sec_uid=bob", ""),
    ("https://www.douyin.com/?sec_uid=alice&sec_user_id=bob", ""),
    ("https://www.douyin.com/?sec_uid=alice&sec_uid=bob", ""),
    ("https://www.douyin.com/user/alice/?sec_uid=alice", "alice"),
    ("https://example.invalid/user/bob", ""),
    ("https://www.douyin.com/user/alice/other", ""),
])
def test_identity_cannot_be_injected_by_query_content(target, expected):
    client = DouyinClient()
    try:
        assert client.extract_sec_uid(target) == DouyinAdapter._profile_sec_uid(target) == expected
    finally:
        client.close()


def test_user_and_room_placeholder_ids_cannot_mask_valid_session_fields(monkeypatch):
    from douyin_monitor.douyin_evidence import read_user

    result = {}
    read_user(result, {"sec_uid": "alice", "live_status": 1, "room_id": "0",
                       "room_id_str": "202", "web_rid": "0", "room": {"web_rid": "101"}}, "alice")
    assert result["room_id"] == "202" and result["web_rid"] == "101"
    client = DouyinClient()
    monkeypatch.setattr(client, "_get_live_room_page", lambda _: live_room_page(
        "101", "alice", room={"id_str": "0", "id": 202, "status": 2}))
    try:
        assert client.check_live_by_room_page("101", "alice")["room_id"] == "202"
    finally:
        client.close()


def test_one_conflicting_copy_in_duplicate_room_state_revokes_cached_link(monkeypatch):
    client = DouyinClient()
    direct = "https://live.douyin.com/101"
    good = live_room_page("101", "alice", room={"status": 2, "title": "first"})
    wrong = live_room_page("101", "bob", room={"status": 2, "title": "wrong"})
    monkeypatch.setattr(client, "_get_live_room_page", Mock(side_effect=[good, good + wrong]))
    monkeypatch.setattr(client, "_ensure_cookies", Mock())
    monkeypatch.setattr(client, "check_live_by_api", Mock(return_value={
        "method": "api", "determined": True, "is_live": True, "nickname": "A", "web_rid": "101",
    }))
    try:
        prepared = client.resolve_live_room_url(direct)
        result = client.check_live(target_url=prepared["url"])
        assert result["is_live"] and result["method"] == "api"
        assert result.get("discard_web_rid") and not result.get("verified_web_rid")
        assert not result.get("title") and not client.room_cache.lookup("alice")
    finally:
        client.close()
