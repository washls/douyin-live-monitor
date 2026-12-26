"""Synthetic public pages only. No web, real profiles or real push channels."""

from concurrent.futures import Future, ThreadPoolExecutor
import json
import threading
import time
from unittest.mock import MagicMock, Mock

import pytest

from douyin_monitor import douyin_client, douyin_discovery
from douyin_monitor.douyin_client import DouyinClient
from douyin_monitor.douyin_discovery import rendered_hints
from douyin_monitor.douyin_evidence import profile_room_hints, room_number, web_room_key
from douyin_monitor.monitor_service import LiveStatusUnknownError, MonitorService
from douyin_monitor.platform_clients import DouyinAdapter, public_watch_url, validate_platform_url
from douyin_monitor.room_cache import RoomCache
from douyin_monitor.worker import DouyinLiveMonitor
from test_douyin_client import FakeResponse, live_room_page


UID = "example_author"
SHORT = "https://v.douyin.com/example/"
SHARE = f"https://www.iesdouyin.com/share/user/{UID}"
PROFILE = f"https://www.douyin.com/user/{UID}"
KEY = "demo822"
DIRECT = "https://live.douyin.com/" + KEY


def rendered_page():
    frame = ["$", "$L1", None, {
        "user": {"user": {"secUid": UID, "uniqueId": KEY, "shortId": "0"}},
        "tccConfig": {"entry": {"web_rid": "777"}},
        "recommend": {"secUid": "someone_else", "uniqueId": "other"},
    }]
    event = [1, "7:" + json.dumps(frame)]
    return "<script>self.__pace_f.push(" + json.dumps(event) + ");</script>"


def test_profile_needs_explicit_matching_owner_even_for_rendered_hints():
    assert rendered_hints(rendered_page(), UID) == (KEY,)
    assert not rendered_hints(rendered_page(), "not_here")
    assert not rendered_hints("<title>安全验证</title>" + rendered_page(), UID)
    assert not rendered_hints(f"{UID} 抖音号:demo999 直播中 " + DIRECT, UID)
    assert not profile_room_hints({"unique_id": KEY}, UID)
    assert not profile_room_hints({"sec_uid": UID, "secUid": "other", "uniqueId": KEY}, UID)
    assert profile_room_hints({
        "sec_uid": UID, "room": {"status": 4}, "unique_id": KEY, "short_id": "101",
        "room_data": json.dumps({"owner": {"sec_uid": UID, "web_rid": "999"}}),
    }, UID) == ("999", KEY, "101")
    assert not profile_room_hints({
        "sec_uid": UID, "room_id": "987", "room": {"owner": {"sec_uid": "other", "web_rid": "101"}}
    }, UID)


@pytest.mark.parametrize("bad", ["", "0", "00", "a/b", "..", "%2f", "login", "a?b", "a#b",
                                 "a\\b", "a;b", "x" * 33, "中文", "abc@host", "a..b"])
def test_room_path_rejects_non_identifiers(bad):
    assert not web_room_key(bad)
    with pytest.raises(ValueError):
        validate_platform_url("https://live.douyin.com/" + bad.replace("?", "%3F").replace("#", "%23"))


def test_alphanumeric_direct_room_keeps_numeric_session_and_reloads(tmp_path):
    cache = tmp_path / "rooms.json"
    adapter = DouyinAdapter(room_cache=RoomCache(cache))
    client = adapter.client
    page = live_room_page(KEY, UID, room={"status": 2, "id_str": "201"})
    client._get_live_room_page = Mock(return_value=page)
    try:
        assert public_watch_url(DIRECT + "?token=sensitive", "douyin") == DIRECT
        assert not room_number(KEY)
        assert adapter.resolve(DIRECT)["target_id"] == UID
        assert RoomCache(cache).lookup(UID) == KEY
        assert UID not in cache.read_text()
        result = adapter.check(PROFILE)
        assert result["is_live"] and result["session_id"] == "201"
        assert result["live_url"] == DIRECT
    finally:
        adapter.close()


def profile(live=False):
    return {"method": "api", "is_live": live, "determined": True, "room_id": "201" if live else ""}


def unavailable():
    return {"method": "api", "error_kind": "empty_response", "error": "profile_api_empty_response"}


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    def no_external_io(*args, **kw):
        raise AssertionError("unexpected network or browser access")

    monkeypatch.setattr(douyin_client, "discover_profile", no_external_io)
    monkeypatch.setattr(douyin_client.requests.Session, "request", no_external_io)
    client = DouyinAdapter(room_cache=RoomCache(tmp_path / "cache.json"))
    worker = DouyinLiveMonitor({"max_repeat_notifications": 0}, SHORT, client=client, notifier=Mock(), quiet=True)
    core = client.client
    core._ensure_cookies = Mock(return_value=True)
    core.resolve_short_link = Mock(return_value=SHARE)
    core.check_live_by_api = Mock(return_value=profile())
    worker.prepare()
    notify = Mock()
    worker.bind_notifications(notify)
    wake = threading.Event()
    core.enable_continuous(wake.set, worker._stop_event)
    try:
        yield worker, core, core._continuous.room, notify, wake
    finally:
        worker.stop_and_wait()


def test_api_supplies_offline_alias_no_browser_needed(monitor):
    worker, core, room, notify, wake = monitor
    core.check_live_by_api = DouyinClient.check_live_by_api.__get__(core)
    core.session.get = Mock(return_value=FakeResponse(payload={
        "status_code": 0, "user": {"sec_uid": UID, "unique_id": KEY, "live_status": 0},
    }))
    room._get_live_room_page = Mock(return_value=live_room_page(KEY, UID, room={"status": 4}))
    assert worker.check_continuous(wake.set)["live_url"] == PROFILE
    assert wake.is_set() and not core.room_cache.lookup(UID)
    assert worker.check_continuous(wake.set)["live_url"] == DIRECT
    assert RoomCache(core.room_cache._path).lookup(UID) == KEY
    assert core._continuous.render is None
    core.resolve_short_link.assert_called_once_with(SHORT)
    core.session.get.assert_called_once()
    notify.assert_not_called()


def test_slow_render_never_holds_first_push_or_replays_it(monitor, monkeypatch):
    worker, core, room, notify, wake = monitor
    release, entered = threading.Event(), threading.Event()

    def render(uid, stopped, paused):
        entered.set()
        assert release.wait(5)
        return rendered_hints(rendered_page(), uid)

    monkeypatch.setattr(douyin_client, "discover_profile", render)
    core.check_live_by_api.return_value = profile(True)
    room._get_live_room_page = Mock(return_value=live_room_page(KEY, UID, room={"status": 2, "id_str": "201"}))
    with ThreadPoolExecutor(1) as executor:
        check = executor.submit(worker.check_continuous, wake.set)
        try:
            assert entered.wait(2)
            assert check.result(timeout=1)["is_live"]
            assert notify.call_args.args[0].live_url == PROFILE
        finally:
            release.set()
    assert wake.wait(2)
    core.check_live_by_api.return_value = unavailable()
    assert worker.check_continuous(wake.set)["live_url"] == DIRECT
    assert core.room_cache.lookup(UID) == KEY
    assert notify.call_count == 1


@pytest.mark.parametrize("first", ["api", "room_page"])
def test_fast_live_does_not_wait_for_other_source_or_disk(monitor, first):
    worker, core, room, notify, wake = monitor
    core.room_cache.remember(UID, KEY)
    release, entered, submitted = threading.Event(), threading.Event(), threading.Event()
    notify.side_effect = lambda *a, **kw: submitted.set()

    def check(source):
        if source != first:
            entered.set()
            assert release.wait(5)
        else:
            assert entered.wait(3)
        return {**profile(True), "method": source}

    core.check_live_by_api.side_effect = lambda uid: check("api")
    room.check_live_by_room_page = lambda *a, **kw: check("room_page")
    core.room_cache.remember = Mock(side_effect=lambda *a: release.wait(5))
    with ThreadPoolExecutor(1) as executor:
        check_future = executor.submit(worker.check_continuous, wake.set)
        try:
            assert entered.wait(2)
            assert submitted.wait(1)
            assert notify.call_args.args[0].live_url == (DIRECT if first == "room_page" else PROFILE)
        finally:
            release.set()
        assert check_future.result(timeout=2)["is_live"]
    assert worker.check_continuous(wake.set)["is_live"]
    assert notify.call_count == 1


def test_wrong_owner_is_revoked_without_false_live(monitor):
    worker, core, room, notify, wake = monitor
    core.room_cache.remember(UID, KEY)
    room._get_live_room_page = Mock(return_value=live_room_page(KEY, "other", room={"status": 2}))
    core.check_live_by_api.return_value = unavailable()
    with pytest.raises(LiveStatusUnknownError):
        worker.check_continuous(wake.set)
    assert not RoomCache(core.room_cache._path).lookup(UID)
    notify.assert_not_called()


def test_missing_cached_room_does_not_mask_an_updated_alias(monitor):
    worker, core, room, notify, wake = monitor
    core.room_cache.remember(UID, "old_room")
    room._get_live_room_page = Mock(side_effect=["<html></html>", live_room_page(KEY, UID, room={"status": 4})])
    core.check_live_by_api.return_value = {**profile(), "room_hints": (KEY,)}
    assert worker.check_continuous(wake.set)["live_url"] == PROFILE
    assert wake.is_set()
    assert worker.check_continuous(wake.set)["live_url"] == DIRECT
    assert RoomCache(core.room_cache._path).lookup(UID) == KEY
    notify.assert_not_called()


def test_regular_profile_poll_continues_when_room_is_stably_offline(monitor):
    worker, core, room, notify, wake = monitor
    core.room_cache.remember(UID, KEY)
    room._get_live_room_page = Mock(return_value=live_room_page(KEY, UID, room={"status": 4}))
    for _ in range(2):
        assert not worker.check_continuous(wake.set)["is_live"]
    core.check_live_by_api.return_value = profile(True)
    assert worker.check_continuous(wake.set)["is_live"]
    assert core.check_live_by_api.call_count == 3
    assert notify.call_count == 1
    assert notify.call_args.args[0].live_url == DIRECT


@pytest.mark.parametrize("late", ["owner", "mismatch", "rate_limit"])
def test_late_room_only_updates_ownership_or_cooldown(monitor, monkeypatch, late):
    worker, core, room, notify, wake = monitor
    core.room_cache.remember(UID, KEY)
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(douyin_client, "discover_profile", lambda *_: ())

    def slow_room(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        if late == "mismatch":
            return {"method": "room_page", "error": "room_identity_mismatch"}
        if late == "rate_limit":
            return {"method": "room_page", "error": "limited", "cooldown": 90, "error_kind": "rate_limited"}
        return {**profile(True), "method": "room_page", "room_id": "202"}

    room.check_live_by_room_page = slow_room
    core.check_live_by_api.side_effect = lambda uid: entered.wait(2) and profile(True)
    try:
        assert worker.check_continuous(wake.set)["live_url"] == PROFILE
        pending = core._continuous.pending["room_page"]
    finally:
        release.set()
    pending.result(timeout=2)
    core.check_live_by_api.side_effect = None
    room.check_live_by_room_page = Mock(return_value={"method": "room_page", "error": "unavailable"})
    if late == "rate_limit":
        with pytest.raises(LiveStatusUnknownError) as error:
            worker.check_continuous(wake.set)
        assert 0 < error.value.cooldown <= 90
        assert core.check_live_by_api.call_count == 1
        room.check_live_by_room_page.assert_not_called()
    else:
        result = worker.check_continuous(wake.set)
        assert result["pending_offline"]
        assert result["live_url"] == (DIRECT if late == "owner" else PROFILE)
        assert core.room_cache.lookup(UID) == (KEY if late == "owner" else "")
    assert notify.call_count == 1


@pytest.mark.parametrize("kind", ["restricted", "rate_limited", "network"])
def test_no_browser_on_restricted_or_failed_requests(monitor, monkeypatch, kind):
    worker, core, room, notify, wake = monitor
    browser = Mock(return_value=(KEY,))
    monkeypatch.setattr(douyin_client, "discover_profile", browser)
    core.check_live_by_api.return_value = {**unavailable(), "error_kind": kind}
    with pytest.raises(LiveStatusUnknownError):
        worker.check_continuous(wake.set)
    assert core._continuous.render is None
    browser.assert_not_called()
    notify.assert_not_called()


def test_no_scheduler_wake_after_stop(monitor, monkeypatch):
    worker, core, room, notify, wake = monitor

    def render(uid, stopped, paused):
        assert stopped.wait(3)
        return (KEY,)

    monkeypatch.setattr(douyin_client, "discover_profile", render)
    assert not worker.check_continuous(wake.set)["is_live"]
    worker.stop_and_wait()
    assert not wake.is_set()
    notify.assert_not_called()


@pytest.mark.parametrize("limited_source", [None, "api", "room_page"])
def test_queued_discovery_rechecks_shared_cooldown_and_resumes(monkeypatch, limited_source):
    now = 100
    wake = threading.Event()
    core = DouyinClient()
    core._monotonic = lambda: now
    core.enable_continuous(wake.set, threading.Event())
    poll = core._continuous
    slot = Mock()
    retry = now + (60 if limited_source else 90)

    def acquire(timeout):
        if slot.acquire.call_count == 1:
            if limited_source:
                core.access.observe(limited_source, now, restricted=True, verified=False)
            else:
                core.access.rate_limit(now, 90)  # A peer got 429 while waiting for this slot.
        return True

    slot.acquire.side_effect = acquire
    launch = MagicMock()
    process = launch.return_value.__enter__.return_value
    process.communicate.return_value = rendered_page().encode(), b""
    process.returncode = 0
    monkeypatch.setattr(douyin_discovery, "_RENDER_SLOT", slot)
    monkeypatch.setattr(douyin_discovery, "_browser", lambda: "browser.exe")
    monkeypatch.setattr(douyin_discovery.tempfile, "TemporaryDirectory", MagicMock())
    monkeypatch.setattr(douyin_discovery.subprocess, "Popen", launch)
    try:
        poll.discover(UID, now)
        poll.render.result(timeout=2)
        slot.release.assert_called_once()
        launch.assert_not_called()
        assert not wake.is_set() and not poll.candidate(now)
        now = retry - 1
        poll.discover(UID, now)
        assert poll.render is None
        now = retry
        poll.discover(UID, now)
        assert wake.wait(2)
        assert poll.candidate(now) == KEY
        launch.assert_called_once()
        assert slot.release.call_count == 2
    finally:
        core.close()


def test_early_verification_does_not_move_next_regular_poll():
    service = MonitorService([{"id": "one", "url": SHORT}], Mock(), check_interval=600, quiet=True,
                             enable_daily_intimacy_reminder=False)
    future = Future()
    future.set_result({"is_live": False})
    service._record_success = Mock(return_value=None)
    service._futures[future] = "one"
    original = time.monotonic() + 15
    service._next_due["one"] = original
    service._collect_finished()
    assert service._next_due["one"] == original


def test_discovery_wakes_backoff_and_verified_room_starts_notification(tmp_path, monkeypatch):
    adapter = DouyinAdapter(room_cache=RoomCache(tmp_path / "cache.json"))
    adapter.client.resolve_short_link = Mock(return_value=SHARE)
    adapter.client._ensure_cookies = Mock()
    adapter.client.check_live_by_api = Mock(return_value=unavailable())
    monkeypatch.setattr(douyin_client, "discover_profile", lambda uid, stop, paused: (KEY,))
    monkeypatch.setattr(DouyinClient, "_get_live_room_page", lambda self, url:
                        live_room_page(KEY, UID, room={"status": 2, "id_str": "201"}))
    notifier = Mock()
    worker = DouyinLiveMonitor({}, SHORT, client=adapter, notifier=notifier, quiet=True)
    started = threading.Event()

    def event(data):
        if data["type"] == "status" and data["result"].get("is_live"):
            started.set()
            service.stop()

    service = MonitorService([{"id": "one", "url": SHORT}], lambda entry: worker,
                             check_interval=600, quiet=True, on_event=event,
                             enable_daily_intimacy_reminder=False)
    with ThreadPoolExecutor(1) as executor:
        future = executor.submit(service.run)
        try:
            assert started.wait(3)
        finally:
            service.stop()
        assert future.result(timeout=3)
    assert notifier.send_live_notification.call_count == 1
    assert notifier.send_live_notification.call_args.kwargs["live_url"] == DIRECT
