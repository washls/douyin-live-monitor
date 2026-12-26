"""Exercise the production worker, scheduler, and notification boundary without I/O."""

from concurrent.futures import Future
from types import SimpleNamespace
import threading
from unittest.mock import Mock

import pytest
import requests

from douyin_monitor import douyin_client, douyin_session
from douyin_monitor.douyin_client import DouyinAccess
from douyin_monitor.douyin_schedule import API, ROOM
from douyin_monitor.douyin_session import ShareGate
from douyin_monitor.monitor_service import LiveStatusUnknownError
from douyin_monitor.platform_clients import DouyinAdapter
from douyin_monitor.worker import DouyinLiveMonitor
from test_douyin_discovery import profile, unavailable
from test_douyin_client import live_room_page
from test_probe_douyin_share import CATEGORY, MOBILE, NOW, PROFILE, RID, SESSION, UID, card, listing, page
from test_probe_douyin_share import record as record  # re-use the synthetic share page fixture


class InlinePool:
    def __init__(self):
        self.defer = False
        self.finish = None

    def submit(self, run, task, *args):
        future = Future()

        def finish():
            future.set_result(run(task, *args))

        if self.defer and task.__name__ == "_read":
            self.finish = finish
        else:
            finish()
        return future


@pytest.fixture
def simulation(monkeypatch, request):
    s = SimpleNamespace(now=100, pool=InlinePool(), wake=threading.Event(), events=[], calls=[],
                        main=unavailable(), room=None, html=listing(card()),
                        page=request.getfixturevalue("record"), failure=None)
    adapter = DouyinAdapter(access=DouyinAccess())
    worker = DouyinLiveMonitor({"max_repeat_notifications": 0, "douyin_live_category": CATEGORY,
                                "douyin_share_mode": "recover",
                                "enable_daily_intimacy_reminder": False}, PROFILE, client=adapter,
                               notifier=Mock(), quiet=True)
    core = adapter.client
    monkeypatch.setattr(requests.Session, "request", Mock(side_effect=AssertionError("unexpected HTTP")))
    monkeypatch.setattr(douyin_client, "discover_profile", lambda *args: ())
    core._ensure_cookies = Mock()
    core._monotonic = lambda: s.now
    core.check_live_by_api = lambda _: dict(s.main)
    worker.prepare()
    worker.bind_notifications(lambda event, **kwargs: s.events.append(event.event_type))
    core.enable_continuous(s.wake.set, worker._stop_event)
    poll = core._continuous
    poll.schedule.pool = s.pool

    def room(key, expected_sec_uid):
        assert key == RID and expected_sec_uid == UID
        return dict(s.room or {"error": "room_status_unknown"}, method=ROOM)

    def fetch(client, url, **kw):
        assert client not in (core, poll.room)
        s.calls.append((s.now, url))
        if s.failure:
            return None, None, s.failure
        assert url in (CATEGORY, MOBILE, douyin_session.SHARE + "4567")
        return (s.html if url == CATEGORY else page(s.page)), NOW, {"http": 200}

    poll.room.check_live_by_room_page = room
    monkeypatch.setattr(douyin_session, "fetch_page", fetch)

    def at(now):
        s.now = now
        s.wake.clear()
        try:
            return worker.check_continuous(s.wake.set, 10)
        except LiveStatusUnknownError:
            return {"unknown": True}

    s.worker, s.core, s.poll, s.at = worker, core, poll, at
    try:
        yield s
    finally:
        worker.stop_and_wait()


@pytest.mark.parametrize("mode", [None, "off", "unknown"])
def test_discovery_requires_opt_in_even_with_a_category_and_session(simulation, mode):
    s = simulation
    if mode is None:
        del s.worker.config["douyin_share_mode"]
    else:
        s.worker.config["douyin_share_mode"] = mode
    s.main = {"method": "api", "error": "profile_status_missing", "room_id": SESSION}
    for t in (100, 110, 110, 130, 170):
        s.at(t)
    assert not s.calls and not s.poll.hints and not s.events
    assert "移动分享" not in "".join(s.worker.poll_timing[1])


def test_observation_records_address_and_heartbeat_without_scheduling_room(simulation):
    s = simulation
    s.worker.config["douyin_share_mode"] = "observe"
    s.room = dict(profile(True), room_id=SESSION)
    for t in (100, 110, 110, 110, 120, 120, 130, 170, 170):
        s.at(t)
    assert s.calls == [(110, CATEGORY), (120, MOBILE)]
    assert s.poll.mobile.session == SESSION and s.poll.mobile.ping
    assert "仅对照" in "".join(s.worker.poll_timing[1])
    assert not s.poll.hints and not s.events and not s.core.room_cache.lookup(UID)


@pytest.mark.parametrize("mode", ["off", "observe"])
def test_downgrade_invalidates_a_completed_lookup(simulation, mode):
    s = simulation
    s.at(100)
    s.at(110)
    assert s.poll.mobile.job[0].done()
    s.worker.config["douyin_share_mode"] = mode
    for t in (111, 120, 130):
        s.at(t)
    assert not s.poll.mobile.session and not s.poll.hints and not s.events
    assert not s.core.room_cache.lookup(UID)


def test_automatic_category_recovery_must_check_room_before_first_push(simulation):
    s = simulation
    assert s.at(100)["unknown"] and not s.calls
    assert s.at(110)["unknown"] and s.calls == [(110, CATEGORY)]
    assert s.at(110)["poll_pending"]
    assert s.poll.mobile.session == SESSION and s.wake.is_set()
    assert not s.events and not s.core.room_cache.lookup(UID)
    s.room = dict(profile(True), room_id=SESSION)
    first = s.at(110)
    assert first["is_live"] and first["live_url"].endswith(RID)
    assert s.events == ["live"]
    for now in (120, 130, 140):
        s.at(now)
    assert s.events == ["live"] and len(s.calls) == 1


def test_healthy_primary_learns_session_without_extra_get_and_rescues_address(simulation):
    s = simulation
    s.worker.config.pop("douyin_live_category")
    s.main = dict(profile(True), room_id=SESSION)
    assert s.at(100)["is_live"] and not s.calls
    assert s.poll.mobile.session == SESSION
    s.main = unavailable()
    s.at(110)
    assert not s.calls
    s.at(120)
    assert s.calls == [(120, MOBILE)]
    s.at(120)
    assert RID in s.poll.hints and "在播" in s.poll.mobile.note
    assert not s.core.room_cache.lookup(UID)
    s.room = dict(profile(True), room_id=SESSION)
    assert s.at(120)["is_live"] and s.events == ["live"]


def test_single_session_ending_cannot_send_offline_or_block_new_session(simulation):
    s = simulation
    s.main = dict(profile(True), room_id=SESSION)
    s.at(100)
    s.page["data"]["room"]["status"] = 4
    s.main = unavailable()
    for t in (110, 120, 120):
        s.at(t)
    assert not s.poll.mobile.session and s.poll.mobile.retired == SESSION
    assert s.events == ["live"] and not s.worker._pending_offline
    s.main = dict(profile(True), room_id="12345")
    assert s.at(140)["is_live"]
    assert s.poll.mobile.session == "12345" and s.events == ["live", "live"]
    s.main = profile(False)
    assert s.at(150)["pending_offline"]
    assert not s.at(160)["is_live"] and s.events == ["live", "live", "stream_end"]


@pytest.mark.parametrize("kind", ["network", "restricted", "rate_limited"])
def test_network_or_challenge_breaks_empty_streak(simulation, kind):
    s = simulation
    s.at(100)
    s.main = dict(unavailable(), error_kind=kind)
    s.at(110)
    assert not s.calls and not s.poll.mobile.failures


def test_primary_recovery_discards_completed_card(simulation):
    s = simulation
    s.at(100)
    s.pool.defer = True
    s.at(110)
    assert not s.calls and s.poll.mobile.job
    s.main = profile(False)
    assert not s.at(130)["is_live"]
    s.pool.finish()
    s.at(131)
    assert not s.poll.hints and not s.events and not s.poll.mobile.session


def test_third_source_limit_applies_even_to_late_results(simulation):
    s = simulation
    s.failure = {"reason": "rate_limited", "cooldown": 180}
    s.at(100)
    s.at(110)
    assert s.core.access.rate_limit(110) == 180
    s.at(111)
    assert not s.poll.hints and not s.events and len(s.calls) == 1


def test_limited_shared_slot_independent_directory_and_per_owner_deadlines():
    gate = ShareGate()
    assert gate.reserve("one", 100, CATEGORY) is None
    assert gate.reserve("two", 101, CATEGORY) == 102
    assert gate.reserve("one", 110) > 110
    gate.release()
    assert gate.reserve("two", 111, CATEGORY) == 160
    assert gate.reserve("one", 111) is None
    gate.release()
    assert gate.reserve("one", 118) == 171
    assert gate.reserve("two", 119) == 121
    assert gate.reserve("two", 121) is None
    gate.release()
    for i in range(30):
        assert gate.reserve("one", 171 + i * 60) is None
        gate.release()
    gate.release()


def test_room_without_status_can_seed_mobile_only_after_real_owner_check(simulation):
    s = simulation
    s.worker.config.pop("douyin_live_category")
    s.core.room_cache.remember(UID, RID)
    room = s.poll.room
    del room.check_live_by_room_page
    room._get_live_room_page = Mock(return_value=live_room_page(RID, UID, room={"id_str": SESSION}))
    s.at(100)
    assert s.poll.mobile.session == SESSION
    s.at(110)
    assert s.calls == [(110, MOBILE)]
    s.at(110)
    assert not s.events and s.core.room_cache.lookup(UID) == RID


def test_missing_profile_flag_and_two_heartbeats_do_not_bypass_verification(simulation):
    s = simulation
    s.main = {"method": "api", "error": "profile_status_missing", "room_id": SESSION}
    for t in (100, 110, 110, 110, 120, 130, 150):
        s.at(t)
    assert s.calls == [(110, MOBILE)]
    assert "在播" in s.poll.mobile.note
    s.page["data"]["room"]["lastPingTime"] += 10
    s.at(170)
    s.at(170)
    assert s.calls[-1] == (170, MOBILE)
    assert "心跳推进" in s.poll.mobile.note and not s.events
    s.now = 300
    assert "已过期" in s.poll.mobile.snapshot((400, ("end",)))[1][0]


def test_starting_from_account_bound_mobile_share_retains_session(monkeypatch):
    monkeypatch.setattr(requests.Session, "request", Mock(side_effect=AssertionError("network")))
    adapter = DouyinAdapter()
    try:
        entry = adapter.resolve(MOBILE + "?sec_uid=" + UID)
        assert entry["url"] == PROFILE
        adapter.client.enable_continuous(lambda: None, threading.Event())
        mobile = adapter.client._continuous.mobile
        assert mobile.session == SESSION and mobile.uid == UID
    finally:
        adapter.close()


def test_heartbeat_cannot_be_replayed_or_carried_over_to_different_session(simulation):
    s = simulation
    s.main = {"method": "api", "error": "profile_status_missing", "room_id": SESSION}
    for t in (100, 110, 110, 110, 120, 130, 150, 170, 170):
        s.at(t)
    assert s.poll.mobile.note == "心跳未更新"
    s.main["room_id"] = "4567"
    s.at(s.poll.schedule._due("api"))
    assert s.poll.mobile.session == "4567"
    assert not s.poll.mobile.note and not s.poll.mobile.ping
    assert not s.events


def test_superseded_card_cannot_delay_new_session_check(simulation):
    s = simulation
    s.at(100)
    s.pool.defer = True
    s.at(110)
    s.poll.hints = (RID,)
    s.room = {"error": "room_status_unknown", "verified_web_rid": RID, "room_id": SESSION}
    s.at(111)
    s.pool.finish()
    s.pool.defer = False
    s.at(112)
    assert s.poll.mobile.due == 120
    assert s.poll.mobile.session == SESSION
    s.at(120)
    assert s.calls == [(111, CATEGORY), (120, MOBILE)]


def test_share_challenge_is_not_retried_before_resume(simulation):
    s = simulation
    s.failure = {"reason": "challenge"}
    s.at(100)
    s.at(110)
    s.at(110)
    assert s.poll.mobile.due == 170
    s.at(169)
    assert len(s.calls) == 1
    s.failure = None
    s.at(170)
    assert s.calls[-1] == (170, CATEGORY)


def test_cannot_promote_a_waiting_result_after_stop(simulation):
    s = simulation
    s.at(100)
    s.pool.defer = True
    s.at(110)
    s.worker._stop_event.set()
    s.wake.clear()
    s.pool.finish()
    assert not s.wake.is_set()
    assert not s.events and not s.poll.hints


def test_directory_search_does_not_consume_first_session_check(simulation):
    s = simulation
    s.worker.config["douyin_share_mode"] = "observe"
    s.html = listing(card("other"))
    for t in (100, 110, 110, 130, 170, 170):
        s.at(t)
    s.html = listing(card())
    for t in (250, 290, 290, 300, 300):
        s.at(t)
    assert s.calls == [(110, CATEGORY), (170, CATEGORY), (290, CATEGORY), (300, MOBILE)]
    assert s.poll.mobile.ping and not s.events and not s.poll.hints


def test_ended_session_prompts_account_review_without_counting_as_offline(simulation):
    s = simulation
    s.main = dict(profile(True), room_id=SESSION)
    s.at(100)
    s.page["data"]["room"]["status"] = 4
    s.main = unavailable()
    for t in (110, 120, 120):
        s.at(t)
    assert s.events == ["live"] and not s.worker._pending_offline
    assert s.poll.schedule._due("api") == 130
    s.main = profile(False)
    assert s.at(130)["pending_offline"] and s.events == ["live"]
    assert not s.at(140)["is_live"] and s.events == ["live", "stream_end"]
    s.at(150)
    assert s.events == ["live", "stream_end"]


def test_live_pulse_advances_bound_room_review_but_only_room_can_alert(simulation):
    s = simulation
    s.core.room_cache.remember(UID, RID)
    s.room = {"error": "room_status_unknown", "verified_web_rid": RID, "room_id": SESSION}
    for t in (100, 110, 110):
        s.at(t)
    assert s.poll.schedule._due(ROOM) == 120 and not s.events
    s.room = dict(profile(True), room_id=SESSION)
    s.at(120)
    s.at(130)
    assert s.events == ["live"]


def test_heartbeat_expiring_before_collection_cannot_create_a_hint(simulation):
    s = simulation
    s.page["data"]["room"]["lastPingTime"] = NOW - 119
    s.main = {"method": "api", "error": "profile_status_missing", "room_id": SESSION}
    for t in (100, 110, 112):
        s.at(t)
    assert not s.poll.hints and not s.poll.mobile.ping


def test_waiting_owners_rotate_fairly_under_load():
    gate = ShareGate()
    due = [0] * 12
    starts = []
    for t in range(360):
        for n, deadline in enumerate(due):
            if t < deadline:
                continue
            ready = gate.reserve(str(n), t)
            if ready is None:
                starts.append((t, n))
                gate.release()
                ready = t + 60
            due[n] = ready
    assert all(right[0] - left[0] >= 10 for left, right in zip(starts, starts[1:]))
    assert {n for _, n in starts[:12]} == set(range(12))
    assert all(sum(i == n for _, i in starts) >= 2 for n in range(12))


def test_same_category_is_shared_without_reusing_another_owners_hint(simulation):
    s = simulation
    s.html = listing(card(), card("other"))
    for t in (100, 110, 110):
        s.at(t)
    gate = s.core.access.share_gate
    other = douyin_session.SessionDiscovery(s.poll.schedule, s.poll.mobile.client)
    other.configure("recover", CATEGORY.rstrip("/"))
    other.uid = "other"
    assert other._submit(111) == "otherRoom"
    assert other.session == "1234" and s.poll.mobile.session == SESSION
    assert s.calls == [(110, CATEGORY)]
    assert gate.cached(CATEGORY.rstrip("/"), 140) is None
    assert gate.cached(CATEGORY + "2", 111) is None


def test_observe_mode_cannot_advance_offline_confirmation(simulation):
    s = simulation
    s.worker.config["douyin_share_mode"] = "observe"
    s.main = dict(profile(True), room_id=SESSION)
    s.at(100)
    s.main = unavailable()
    s.page["data"]["room"]["status"] = 4
    for t in (110, 120, 120):
        s.at(t)
    assert s.poll.schedule._due("api") == 140
    assert s.events == ["live"] and not s.worker._pending_offline


def test_stalled_primary_only_delays_due_mobile_by_a_short_grace(simulation):
    s = simulation
    s.at(100)
    pending = Future()
    s.poll.schedule.sources[ROOM].started = 110
    s.poll.schedule.pending[ROOM] = pending
    s.at(110)
    assert not s.calls and s.poll.mobile.due == 111
    s.at(111)
    assert s.calls == [(111, CATEGORY)]
    pending.cancel()


def test_content_errors_back_off_and_healthy_observation_resets(simulation):
    s = simulation
    s.worker.config["douyin_share_mode"] = "observe"
    s.main = {"method": "api", "error": "profile_status_missing", "room_id": SESSION}
    s.failure = {"reason": "empty"}
    s.at(100)
    for at, wait in [(110, 60), (170, 180), (350, 600), (950, 1800)]:
        s.at(at)
        s.at(at)
        assert s.poll.mobile.due == at + wait
        s.at(at + wait - 1)
        assert s.calls[-1] == (at, MOBILE)
    s.failure = None
    s.at(2750)
    s.at(2750)
    assert s.poll.mobile.due == 2810 and not s.poll.mobile.errors


def test_review_does_not_compress_two_offlines_at_a_tick_boundary(simulation):
    s = simulation
    s.main = dict(profile(True), room_id=SESSION)
    s.at(100)
    s.main = unavailable()
    s.page["data"]["room"]["status"] = 4
    # The mobile request expires. A later review starts a second before
    # the original tick and must still allow a full confirmation interval.
    s.at(110)
    s.at(120)
    s.at(126)
    s.now = 139
    assert s.poll.schedule.request_review(API)
    s.main = profile(False)
    assert s.at(139)["pending_offline"]
    s.at(140)
    assert s.events == ["live"] and s.worker._pending_offline
    s.at(149)
    assert s.events == ["live", "stream_end"]


@pytest.mark.parametrize("outcome", ["empty", "network", "recovered", "cooldown", "late"])
def test_ended_session_during_pending_profile_respects_the_actual_outcome(simulation, outcome):
    s = simulation
    s.worker.config.pop("douyin_live_category")
    s.main = dict(profile(True), room_id=SESSION)
    s.at(100)
    s.main = unavailable()
    s.page["data"]["room"]["status"] = 4
    s.at(110)
    s.at(120)
    sched = s.poll.schedule
    pending = sched.pending[API] = Future()
    s.at(121)
    assert s.poll.mobile.retired == SESSION and s.poll.mobile.waiting_review
    assert API not in s.poll.mobile.last_review
    if outcome == "network":
        s.main = dict(unavailable(), error_kind="network")
    elif outcome == "recovered":
        s.main = dict(profile(True), room_id=SESSION)
    elif outcome == "cooldown":
        s.core.access.rate_limit(122, 60)
    pending.set_result((s.core._evidence(s.main), {"decision": "unknown", "ms": 80}))
    s.at(137 if outcome == "late" else 122)
    assert not s.poll.mobile.waiting_review
    assert sched.sources[API].review is (outcome == "empty")
    if outcome == "empty":
        assert sched._due(API) == 130
    assert s.events == ["live"] and not s.worker._pending_offline


def test_repeated_healthy_heartbeats_do_not_run_extra_primary_checks(simulation):
    s = simulation
    s.core.room_cache.remember(UID, RID)
    s.room = {"error": "room_status_unknown", "verified_web_rid": RID, "room_id": SESSION}
    for t in (100, 110, 110, 120, 130, 160):
        s.at(t)
    sched = s.poll.schedule
    before = sched._due(ROOM)
    s.page["data"]["room"]["lastPingTime"] += 20
    s.at(170)
    s.at(170)
    assert "心跳推进" in s.poll.mobile.note
    assert sched._due(ROOM) == before
    assert not s.events
