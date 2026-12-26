"""Virtual-clock integration tests. All profile, browser and push I/O is synthetic."""

from concurrent.futures import Future, ThreadPoolExecutor
from types import SimpleNamespace
import threading
from unittest.mock import Mock

import pytest

from douyin_monitor import douyin_client
from douyin_monitor.douyin_schedule import API, ROOM, next_tick
from douyin_monitor.monitor_service import LiveStatusUnknownError, MonitorService
from douyin_monitor.platform_clients import DouyinAdapter
from douyin_monitor.room_cache import RoomCache
from douyin_monitor.worker import DouyinLiveMonitor
from test_douyin_discovery import DIRECT, KEY, PROFILE, SHARE, SHORT, UID, profile, unavailable


class ControlledIO:
    """Run selected source calls late, without sleeps or requests."""

    def __init__(self):
        self.block = set()
        self.waiting = {}

    def submit(self, run, task):
        future = Future()
        name = API if task.__name__ == "probe_profile" else ROOM
        if name in self.block:
            assert name not in self.waiting
            self.waiting[name] = lambda: future.set_result(run(task))
        else:
            future.set_result(run(task))
        return future


@pytest.fixture
def session(monkeypatch):
    adapter = DouyinAdapter()
    worker = DouyinLiveMonitor({"max_repeat_notifications": 0}, SHORT, client=adapter, notifier=Mock(), quiet=True)
    core = adapter.client
    wake = threading.Event()
    state = SimpleNamespace(now=100, io=ControlledIO(), core=core, worker=worker, wake=wake, notify=Mock(),
                            room_live=False, profile=profile(), calls=[], room_error="", key=KEY)
    monkeypatch.setattr(douyin_client.requests.Session, "request", Mock(side_effect=AssertionError("network")))
    monkeypatch.setattr(douyin_client, "discover_profile", Mock(return_value=()))
    core.resolve_short_link = Mock(return_value=SHARE)
    core._monotonic = lambda: state.now
    core._ensure_cookies = Mock()
    worker.prepare()
    worker.bind_notifications(state.notify)
    core.room_cache.remember(UID, KEY)
    core.enable_continuous(wake.set, worker._stop_event)
    poll = core._continuous
    state.schedule = poll.schedule
    state.schedule.pool = state.io

    def api(uid):
        assert uid == UID
        state.calls.append((state.now, API))
        return dict(state.profile)

    def room(key, expected_sec_uid):
        assert expected_sec_uid == UID
        assert key == state.key
        state.calls.append((state.now, ROOM))
        if state.room_error:
            return {"method": ROOM, "error": state.room_error}
        return {**profile(state.room_live), "method": ROOM}

    core.check_live_by_api = api
    poll.room.check_live_by_room_page = room

    def check(at):
        state.now = at
        wake.clear()
        return worker.check_continuous(wake.set, 60)

    state.check = check
    try:
        yield state
    finally:
        for finish in state.io.waiting.values():
            finish()
        worker.stop_and_wait()


@pytest.mark.parametrize("elapsed,expect", [(0, 60), (8, 60), (15, 60), (61, 120), (155, 180)])
def test_fixed_phase_skips_missed_periods(elapsed, expect):
    assert next_tick(100, 100 + elapsed, 60) == 100 + expect


def test_staggered_after_two_proofs_is_fixed_and_does_not_replay(session):
    s = session
    assert not s.check(100)["is_live"]
    due, rows = s.worker.poll_timing
    assert due == 130 and "错峰" in rows[0] and "已核验" in rows[0]
    assert "ms" in rows[1] and "ms" in rows[2]
    assert s.check(129)["poll_pending"]
    s.profile = profile(True)
    assert s.check(130)["is_live"]
    assert s.notify.call_count == 1
    assert s.notify.call_args.args[0].live_url == DIRECT
    s.room_live = True
    for tick in [160, 190, 220]:
        assert s.check(tick)["is_live"]
    assert s.calls == [(100, ROOM), (100, API), (130, API), (160, ROOM), (190, API), (220, ROOM)]
    assert s.notify.call_count == 1


@pytest.mark.parametrize("slow", [ROOM, API])
def test_slow_source_cannot_block_next_start_or_replay_offline(session, slow):
    s = session
    s.io.block.add(slow)
    assert not s.check(100)["is_live"]
    assert s.worker.poll_timing[0] == 160
    s.room_live = slow == API
    s.profile = profile(slow == ROOM)
    assert s.check(160)["is_live"]
    assert s.notify.call_count == 1
    assert s.notify.call_args.args[0].live_url == (PROFILE if slow == ROOM else DIRECT)
    s.wake.clear()
    s.io.waiting.pop(slow)()
    assert s.wake.is_set()
    assert s.check(163)["poll_pending"]
    assert not s.worker._pending_offline
    assert s.notify.call_count == 1
    assert s.worker.state.stream_live_url == DIRECT


def test_late_live_still_wakes_immediately_after_fast_offline(session):
    s = session
    s.io.block.add(ROOM)
    s.room_live = True
    assert not s.check(100)["is_live"]
    s.io.waiting.pop(ROOM)()
    assert s.check(108)["is_live"]
    assert s.worker.poll_timing[0] <= 160
    assert s.notify.call_count == 1


@pytest.mark.parametrize("mismatch", [False, True])
def test_new_profile_hint_cannot_relabel_an_inflight_room_proof(session, mismatch):
    s = session
    s.core.room_cache.forget(UID)
    poll = s.core._continuous
    poll.hints = (KEY,)
    s.io.block.add(ROOM)
    s.room_live = True
    s.profile = {**profile(), "room_hints": ("new_demo",)}
    assert not s.check(100)["is_live"]
    assert poll.hints[0] == "new_demo"
    assert not s.check(101).get("verified_web_rid")
    if mismatch:
        s.room_error = "room_identity_mismatch"
    s.io.waiting.pop(ROOM)()
    result = s.check(102)
    if mismatch:
        assert not s.notify.called and not s.core.room_cache.lookup(UID)
        assert KEY in poll.rejected and "new_demo" not in poll.rejected
        s.key, s.room_error = "new_demo", ""
        s.io.block.clear()
        assert s.check(103)["live_url"].endswith("/new_demo")
        assert s.core.room_cache.lookup(UID) == "new_demo"
    else:
        assert result["is_live"] and result["live_url"] == DIRECT
        assert s.core.room_cache.lookup(UID) == KEY
        assert s.notify.call_args.args[0].live_url == DIRECT
    assert s.notify.call_count == 1


@pytest.mark.parametrize("interval", [0, 60])
def test_new_verified_binding_supersedes_unconsumed_room_result(session, interval):
    s = session
    s.io.block.add(ROOM)
    s.room_live = True
    assert not s.check(100)["is_live"]
    s.io.waiting.pop(ROOM)()
    s.io.block.clear()
    s.key, s.room_live = "new_demo", False
    s.core.room_cache.remember(UID, s.key)
    s.now = 101
    result = s.worker.check_continuous(s.wake.set, interval)
    assert not result["is_live"] and result["live_url"].endswith("/new_demo")
    assert (101, ROOM) in s.calls
    assert s.core.room_cache.lookup(UID) == s.key
    s.notify.assert_not_called()


def test_revoked_room_cannot_be_restored_by_its_late_result(session):
    s = session
    s.io.block.add(ROOM)
    s.room_live = True
    assert not s.check(100)["is_live"]
    s.core.room_cache.forget(UID)
    s.core._continuous.rejected[KEY] = 300
    s.io.waiting.pop(ROOM)()
    assert s.check(101)["poll_pending"]
    assert not s.core.room_cache.lookup(UID)
    assert not s.core._resolved_web_room[1]
    s.notify.assert_not_called()


def test_failed_profile_retries_without_changing_room_frequency(session):
    s = session
    s.profile = unavailable()
    assert not s.check(100)["is_live"]
    assert not s.check(160)["is_live"]
    assert "重试" in s.worker.poll_timing[1][2]
    s.room_live = True
    assert s.check(220)["is_live"]
    assert s.calls.count((220, API)) == 0
    assert s.notify.call_count == 1
    s.profile = profile(True)
    s.check(280)
    assert s.schedule.staggered
    assert s.notify.call_count == 1


def test_late_mismatch_revokes_before_next_live_and_learns_new_owner_bound_link(session):
    s = session
    s.io.block.add(ROOM)
    s.profile = {**profile(True), "room_hints": ("new_demo",)}
    assert s.check(100)["is_live"]
    s.room_error = "room_identity_mismatch"
    s.io.waiting.pop(ROOM)()
    assert s.check(101)["poll_pending"]
    assert not s.core.room_cache.lookup(UID)
    assert s.worker.state.stream_live_url == PROFILE
    s.key, s.room_error, s.room_live = "new_demo", "", True
    s.io.block.clear()
    assert s.check(102)["live_url"].endswith("/new_demo")
    assert s.core.room_cache.lookup(UID) == "new_demo"
    assert s.notify.call_count == 1


def test_rate_limit_defers_all_sources_even_with_early_wake(session):
    s = session
    s.profile = {**unavailable(), "error_kind": "rate_limited", "cooldown": 90}
    assert not s.check(100)["is_live"]
    assert s.worker.poll_timing[0] == 190
    assert s.check(161)["poll_pending"]
    assert len(s.calls) == 2
    s.profile = profile(True)
    assert s.check(190)["is_live"]


@pytest.mark.parametrize("boundary", [
    "profile_empty", "room_redirect", "cookie_redirect", "cookie_429", "refresh_429",
])
def test_in_flight_requests_honor_shared_cooldown_and_recover(monkeypatch, boundary):
    """Observe actual HTTP sends, including automatic cookie redirects and fresh sessions."""
    now = 100
    sent = []
    before_pause = 2 if boundary == "refresh_429" else 1
    core = douyin_client.DouyinClient()
    core._monotonic = lambda: now
    core.enable_continuous(lambda: None, threading.Event())
    room = core._continuous.room
    room._validate_redirect_target = Mock(side_effect=lambda url: url)

    def send(adapter, request, **kwargs):
        sent.append(request.url)
        response = douyin_client.requests.Response()
        response.url = request.url
        response.request = request
        response.status_code = 200
        response._content_consumed = True
        response._content = b'{"status_code":0,"user":{"sec_uid":"example_author","live_status":1}}'
        if len(sent) < before_pause:
            response._content = b""  # Trigger auth refresh before the 429.
        elif len(sent) == before_pause:
            if boundary.endswith("_429"):
                response.status_code = 429
                response.headers["Retry-After"] = "90"
            else:
                # A peer received 429 after this request went out.
                core.access.rate_limit(now, 90)
                if boundary == "profile_empty":
                    response._content = b""
                else:
                    response.status_code = 302
                    response.headers["Location"] = "/redirect"
        return response

    monkeypatch.setattr(douyin_client.HTTPAdapter, "send", send)
    try:
        if boundary.startswith("cookie"):
            core._ensure_cookies()
        if boundary == "room_redirect":
            result = room.check_live_by_room_page(KEY, UID)
            assert room._validate_redirect_target.call_count == 1
        else:
            result = core.check_live_by_api(UID)
        assert len(sent) == before_pause
        assert result["error_kind"] == "rate_limited" and result["cooldown"] == 90
        now = 189
        assert core.check_live_by_api(UID)["cooldown"] == 1
        assert len(sent) == before_pause
        now = 190
        if boundary.startswith(("cookie", "refresh")):
            core._ensure_cookies()
            assert len(sent) == before_pause + 2
        resumed = len(sent)
        assert core.check_live_by_api(UID)["is_live"]
        assert len(sent) == resumed + 1
    finally:
        core.close()


@pytest.mark.parametrize("source", ["profile", "cookie", "room"])
def test_stop_during_request_blocks_retries_and_redirects(monkeypatch, source):
    stopped = threading.Event()
    core = douyin_client.DouyinClient()
    core.enable_continuous(lambda: None, stopped)
    room = core._continuous.room
    room._validate_redirect_target = Mock(side_effect=lambda url: url)
    sent = []

    def send(adapter, request, **kwargs):
        sent.append(request.url)
        stopped.set()
        response = douyin_client.requests.Response()
        response.url, response.request = request.url, request
        response._content_consumed, response._content = True, b""
        response.status_code = 200
        if len(sent) == 1 and source != "profile":
            response.status_code = 302
            response.headers["Location"] = "/redirect"
        return response

    monkeypatch.setattr(douyin_client.HTTPAdapter, "send", send)
    try:
        if source == "room":
            result = room.check_live_by_room_page(KEY, UID)
            assert room._validate_redirect_target.call_count == 1
        else:
            if source == "cookie":
                core._ensure_cookies()
            result = core.check_live_by_api(UID)
        assert len(sent) == 1
        assert result["error_kind"] == "cancelled" and not result.get("cooldown")
        assert not core.access.rate_limit(core._monotonic())
    finally:
        core.close()


@pytest.fixture
def scheduled(session, monkeypatch):
    """Drive the real service submission and collection gates on the fixture clock."""
    s = session
    monkeypatch.setattr("douyin_monitor.monitor_service.time.monotonic", lambda: s.now)
    service = MonitorService([{"id": "one", "url": SHORT}], Mock(), check_interval=60,
                             enable_daily_intimacy_reminder=False, quiet=True)
    service._workers["one"] = s.worker
    service._next_due["one"] = s.now
    s.schedule.wake = lambda: service._room_discovered("one")
    service.running = True

    def tick(at, *, dispatched=True):
        s.now = at
        service._submit_due_checks()
        assert len(service._futures) == int(dispatched)
        for future in service._futures:
            future.exception(timeout=2)
        service._collect_finished()
        return service.snapshot()[0]

    with ThreadPoolExecutor(1) as executor:
        service._executor = executor
        yield s, service, tick


@pytest.mark.parametrize("slow", [ROOM, API])
def test_cooldown_collects_late_live_without_starting_another_request(scheduled, slow):
    s, service, tick = scheduled
    first = API if slow == ROOM else ROOM
    limited = {"method": first, "error": "limited", "error_kind": "rate_limited", "cooldown": 90}
    s.io.block.update((ROOM, API))
    s.profile = limited if first == API else profile(True)
    s.room_live = True
    if first == ROOM:
        s.core._continuous.room.check_live_by_room_page = Mock(return_value=limited)
    tick(100)
    s.io.waiting.pop(first)()
    assert tick(101).error_kind == "rate_limited"
    assert service._platform_cooldown["douyin"] == 191
    service._room_discovered("one")
    tick(102, dispatched=False)  # A wake by itself is not a completed HTTP result.
    s.io.waiting.pop(slow)()
    assert tick(103).status == "live"
    assert s.notify.call_count == 1
    assert service._platform_cooldown["douyin"] == 191
    service._room_discovered("one")
    tick(160, dispatched=False)
    assert service._seconds_until_next_due() == 31
    assert not s.io.waiting


def test_service_only_cooldown_suppresses_due_http_until_resumption(scheduled):
    s, service, tick = scheduled
    s.io.block.add(ROOM)
    s.room_live = True
    assert tick(100).status == "offline"
    service._platform_cooldown["douyin"] = 300
    s.io.waiting.pop(ROOM)()
    s.io.block.clear()
    assert tick(161).status == "live"
    assert s.calls == [(100, API), (100, ROOM)]
    assert s.notify.call_count == 1
    tick(299, dispatched=False)
    assert tick(300).status == "live"
    assert s.calls[-2:] == [(300, ROOM), (300, API)]
    assert s.notify.call_count == 1


def test_cooldown_from_another_worker_blocks_browser_discovery(scheduled):
    s, service, tick = scheduled
    s.core.room_cache.forget(UID)
    s.io.block.add(API)
    s.core._continuous.discover = Mock()
    tick(100)
    service._platform_cooldown["douyin"] = 300
    s.profile = unavailable()
    s.io.waiting.pop(API)()
    assert tick(101).error_kind == "empty_response"
    s.core._continuous.discover.assert_not_called()
    assert s.calls == [(100, API)]
    s.notify.assert_not_called()


@pytest.mark.parametrize("platform", ["douyin", "bilibili"])
def test_cooldown_never_wakes_unprepared_or_unrelated_workers(scheduled, platform):
    s, service, tick = scheduled
    s.io.block.add(ROOM)
    tick(100)
    s.io.waiting.pop(ROOM)()
    service._platform_cooldown[platform] = 300
    service._runtime["one"]["platform"] = platform
    if platform == "douyin":
        service._workers.clear()
    tick(101, dispatched=False)
    assert s.schedule.pending[ROOM].done()


def test_two_closed_sources_report_unknown_without_changing_live_state(session):
    s = session
    s.profile = unavailable()
    s.room_error = "network"
    with pytest.raises(LiveStatusUnknownError):
        s.check(100)
    assert s.worker.poll_timing[0] == 160
    s.notify.assert_not_called()


def test_service_keeps_health_updates_out_of_live_status(session):
    service = MonitorService([{"id": "one", "url": SHORT}], Mock(), check_interval=60,
                             enable_daily_intimacy_reminder=False)
    service._workers["one"] = session.worker
    session.io.block.update([ROOM, API])
    future = Future()
    future.set_result(session.check(100))
    service._futures[future] = "one"
    service._collect_finished()
    snapshot = service.snapshot()[0]
    assert "检测中" in snapshot.source_health[1]
    assert snapshot.check_count == 0 and not snapshot.last_error
    assert session.notify.call_count == 0


def test_staggered_offline_observations_do_not_end_a_stream_in_half_a_period(session):
    s = session
    s.profile, s.room_live = profile(True), True
    assert s.check(100)["is_live"]
    s.profile, s.room_live = profile(), False
    assert s.check(130)["pending_offline"]
    assert s.check(160)["poll_pending"]
    assert s.worker._pending_offline
    assert not s.check(190)["is_live"]
    assert s.worker.state.status == s.worker.state.OFFLINE


def test_repeated_missing_owner_forgets_disk_hint_but_network_error_keeps_it(session):
    s = session
    s.room_error = "network"
    s.check(100)
    assert s.core.room_cache.lookup(UID) == KEY
    s.room_error = "room_identity_missing"
    s.check(160)
    assert s.core.room_cache.lookup(UID) == KEY
    s.check(220)
    s.check(461)
    assert not s.core.room_cache.lookup(UID)


def test_source_exception_does_not_hide_live_from_other_source(session):
    s = session
    s.core._continuous.room.check_live_by_room_page = Mock(side_effect=RuntimeError("connection lost"))
    s.profile = profile(True)
    assert s.check(100)["is_live"]
    assert s.notify.call_count == 1
    assert "网络异常" in s.worker.poll_timing[1][1]


@pytest.mark.parametrize("slow", [API, ROOM])
def test_real_service_pushes_before_slow_request_returns(slow, monkeypatch):
    adapter = DouyinAdapter()
    core = adapter.client
    core.resolve_short_link = Mock(return_value=SHARE)
    core._ensure_cookies = Mock()
    core.room_cache.remember(UID, KEY)
    entered, release, notified = threading.Event(), threading.Event(), threading.Event()

    def check(name):
        if name == slow:
            entered.set()
            assert release.wait(5)
        else:
            assert entered.wait(2)
        return {**profile(name != slow), "method": name}

    core.check_live_by_api = lambda uid: check(API)
    monkeypatch.setattr(douyin_client.DouyinClient, "check_live_by_room_page",
                        lambda *a, **kw: check(ROOM))
    notifier = Mock()
    notifier.send_live_notification.side_effect = lambda *a, **kw: notified.set()
    worker = DouyinLiveMonitor({}, SHORT, client=adapter, notifier=notifier, quiet=True)
    service = MonitorService([{"id": "demo", "url": SHORT}], lambda _: worker, check_interval=600,
                             quiet=True, enable_daily_intimacy_reminder=False)
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(service.run)
        try:
            assert entered.wait(2)
            assert notified.wait(1)
        finally:
            service.stop()
            release.set()
        assert running.result(timeout=3)
    assert notifier.send_live_notification.call_count == 1


def test_first_lookup_runs_while_profile_is_still_waiting(session, monkeypatch):
    s = session
    s.core.room_cache.forget(UID)
    s.io.block.add(API)
    s.room_live = True
    monkeypatch.setattr(douyin_client, "discover_profile", lambda uid, stopped, paused: (KEY,))
    assert s.check(100)["poll_pending"]
    assert s.worker.poll_timing[0] == 100.4
    assert s.check(100.5)["poll_pending"]
    assert s.wake.wait(2)
    assert s.check(101)["is_live"]
    assert s.notify.call_count == 1
    assert s.notify.call_args.args[0].live_url == DIRECT


def test_slow_cache_cannot_delay_a_live_profile_or_resurrect_a_revoked_room(session, tmp_path):
    s = session
    cache = s.core.room_cache = RoomCache(tmp_path / "isolated.json")
    s.core._continuous.hints = (KEY,)
    release, started = threading.Event(), threading.Event()
    original = cache._write

    def write(entries):
        started.set()
        assert release.wait(4)
        original(entries)

    cache._write = write
    s.io.block.add(API)
    s.profile = profile(True)
    try:
        assert not s.check(100)["is_live"]
        assert started.wait(1)
        s.io.waiting.pop(API)()
        assert s.check(101)["is_live"]
        assert s.notify.call_count == 1 and cache.lookup(UID) == KEY
        s.room_error = "room_identity_mismatch"
        s.check(160)
        assert not cache.lookup(UID)
    finally:
        release.set()
        s.worker.stop_and_wait()
    assert not RoomCache(cache._path).lookup(UID)
