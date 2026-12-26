"""Replay a mixed profile outage against the real dual-source state machine."""

from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from douyin_monitor import douyin_client, monitor_service
from douyin_monitor.douyin_schedule import API, ROOM
from douyin_monitor.monitor_service import LiveStatusUnknownError, MonitorService
from douyin_monitor.notifier import MultiChannelNotifier
from douyin_monitor.platform_clients import DouyinAdapter
from douyin_monitor.worker import DouyinLiveMonitor
from test_douyin_client import FakeResponse, live_room_page
from test_douyin_discovery import DIRECT, KEY, PROFILE, SHORT, UID
from test_douyin_schedule import ControlledIO


# Final outcome of each poll. An empty body can trigger a retry in the same poll.
OUTAGE = ("empty",) * 4 + ("network", "empty") * 3 + ("empty",)


@pytest.fixture
def replay(monkeypatch):
    state = SimpleNamespace(now=100, profile="offline", room="offline", rooms=[], requests=[], events=[])

    def clock():
        return state.now

    monkeypatch.setattr(monitor_service.time, "monotonic", clock)
    monkeypatch.setattr(douyin_client, "discover_profile", Mock(return_value=()))

    def request(session, method, url, **kwargs):
        assert method == "GET" and url.endswith("/user/profile/other/")
        assert kwargs["params"]["sec_user_id"] == UID
        state.requests.append((state.now, state.profile))
        if state.profile == "network":
            raise requests.ConnectionError("synthetic")
        if state.profile == "empty":
            return FakeResponse(text="")
        user = {"sec_uid": UID, "live_status": int(state.profile == "live")}
        return FakeResponse(payload={"status_code": 0, "user": user})

    def room_page(url):
        assert url == DIRECT
        state.rooms.append(state.now)
        if state.room == "network":
            raise requests.ConnectionError("synthetic")
        owner = "different_anchor" if state.room == "wrong" else UID
        live = state.room in ("live", "wrong")
        return live_room_page(KEY, owner, room={"status": 2 if live else 4, "id_str": "201"})

    monkeypatch.setattr(requests.Session, "request", request)
    adapter = DouyinAdapter()
    core = adapter.client
    core.resolve_short_link = Mock(return_value=PROFILE)
    core._ensure_cookies = Mock(return_value=True)
    worker = DouyinLiveMonitor({"max_repeat_notifications": 0, "enable_daily_intimacy_reminder": False},
                               SHORT, client=adapter, notifier=Mock(), clock=clock, quiet=True)
    service = MonitorService([{"id": "one", "url": SHORT}], lambda _: worker,
                             service_notifier=Mock(spec=MultiChannelNotifier), push_dispatcher=Mock(),
                             check_interval=10, quiet=True, enable_daily_intimacy_reminder=False)
    service.submit_notification = lambda key, msg, **kw: state.events.append((msg.event_type, msg.live_url))
    assert service.prepare_all() == ["one"]
    core.enable_continuous(lambda: None, worker._stop_event)
    state.io = core._continuous.schedule.pool = ControlledIO()
    core._continuous.room._get_live_room_page = room_page

    def check(at):
        state.now = at
        future = Future()
        try:
            future.set_result(worker.check_continuous(lambda: None, 10))
        except LiveStatusUnknownError as exc:
            future.set_exception(exc)
        service._futures[future] = "one"
        service._collect_finished()
        service._check_fault_notifications()
        return service.snapshot()[0]

    state.service, state.core, state.check = service, core, check
    try:
        yield state
    finally:
        for finish in state.io.waiting.values():
            finish()
        service.close()


@pytest.mark.parametrize("binding", ["verified", "missing", "wrong"])
def test_eight_empty_three_connections_then_live_recovery(replay, binding):
    s = replay
    if binding != "missing":
        s.core.room_cache.remember(UID, KEY)
    assert s.check(100).status == "offline"
    s.rooms.clear()
    s.requests.clear()
    s.room = "wrong" if binding == "wrong" else "live"
    first_unknown = None
    for i, outcome in enumerate(OUTAGE, 1):
        s.profile = outcome
        api = s.core._continuous.schedule.sources[API]
        while api.failures < i:
            due = s.service._next_due["one"]
            assert s.now < due < 3000
            if first_unknown and s.now < first_unknown + 900 <= due:
                s.now = first_unknown + 899
                s.service._check_fault_notifications()
                assert not s.events
                s.now += 1
                s.service._check_fault_notifications()
                assert [event for event, _ in s.events] == ["monitor_alert"]
            snapshot = s.check(due)
            assert not snapshot.suspended
            if snapshot.status == "error":
                first_unknown = first_unknown or s.now
        assert api.reason == ("empty_response" if outcome == "empty" else "network")
    assert tuple(dict(s.requests).values()) == OUTAGE
    # Six of the eight empty polls retry once. Two fall in the refresh cooldown.
    assert len(s.requests) == len(OUTAGE) + 6
    if binding == "verified":
        assert first_unknown is None
        assert s.rooms == list(range(110, int(s.now) + 1, 10))
        assert s.events == [("live", DIRECT)]
    else:
        assert snapshot.status == "error" and not s.core.room_cache.lookup(UID)
        assert s.rooms == ([110] if binding == "wrong" else [])
        assert [event for event, _ in s.events] == ["monitor_alert"]
    s.profile = "live"
    while api.failures:
        due = s.service._next_due["one"]
        assert s.now < due < 3000
        snapshot = s.check(due)
    assert snapshot.status == "live" and not snapshot.last_error
    if binding == "verified":
        assert s.events == [("live", DIRECT)]
    else:
        assert [event for event, _ in s.events] == ["monitor_alert", "live", "monitor_recovery"]
        assert s.events[1][1] == PROFILE


def test_unknown_breaks_both_offline_confirmations_after_stagger(replay):
    s = replay
    s.core.room_cache.remember(UID, KEY)
    s.profile = s.room = "live"
    assert s.check(100).status == "live"
    s.profile = "offline"
    assert s.check(105).status == "confirming"
    s.profile, s.room = "empty", "network"
    assert s.check(110).status == "confirming"
    assert s.check(115).status == "error"
    s.profile = s.room = "offline"
    assert s.check(120).status == "confirming"
    assert s.check(125).status == "confirming"
    assert s.events == [("live", DIRECT)]
    assert s.check(130).status == "offline"
    assert [event for event, _ in s.events] == ["live", "stream_end"]


@pytest.mark.parametrize("slow", [API, ROOM])
@pytest.mark.parametrize("same_collection", [False, True])
def test_old_live_cannot_overrule_next_period_offline(replay, same_collection, slow):
    s = replay
    s.core.room_cache.remember(UID, KEY)
    if slow == ROOM:
        s.room = "live"
    else:
        s.profile = "live"
    s.io.block.add(slow)
    assert s.check(100).status == "offline"
    if not same_collection:
        assert s.check(110).status == "offline"
    s.io.waiting.pop(slow)()
    assert s.check(111).status == "offline"
    assert not s.events
    s.io.block.clear()
    s.room = s.profile = "live"
    assert s.check(120).status == "live"
    assert s.events == [("live", DIRECT)]
