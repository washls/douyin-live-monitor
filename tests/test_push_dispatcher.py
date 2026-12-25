"""Bounded broadcast, cancellation and ownership regressions."""

import threading
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from unittest.mock import Mock

import pytest

from douyin_monitor.notifier import MultiChannelNotifier
from douyin_monitor.push_channels import PushChannel, PushDispatcher, PushMessage


def config(identifier="one"):
    return {"id": identifier, "name": identifier, "type": "webhook",
            "config": {"url": "https://example.invalid/" + identifier, "headers": {}}}


class FakeChannel(PushChannel):
    def __init__(self, identifier, send=None):
        super().__init__(config(identifier))
        self.calls = 0
        self.operation = send

    def send(self, message):
        self.calls += 1
        if self.operation is not None:
            return self.operation(self, message)
        return self.result("accepted")


def test_each_target_is_attempted_once_even_when_an_adapter_raises():
    def broken(_channel, _message):
        raise RuntimeError("private URL")

    channels = [FakeChannel(str(index), broken if index == 2 else None) for index in range(7)]
    with PushDispatcher() as dispatcher:
        report = dispatcher.send(PushMessage("live", "event"), channels)
    assert [channel.calls for channel in channels] == [1] * 7
    assert report.accepted_count == 6
    assert report.unknown_count == 1
    assert [item.channel_id for item in report.results] == [str(index) for index in range(7)]
    assert "private" not in repr(report)


def test_global_four_slots_bound_two_simultaneous_broadcasts():
    release = threading.Event()
    four_started = threading.Event()
    lock = threading.Lock()
    active = 0
    maximum = 0
    starts = 0

    def blocked(channel, _message):
        nonlocal active, maximum, starts
        with lock:
            active += 1
            starts += 1
            maximum = max(maximum, active)
            if starts == 4:
                four_started.set()
        assert release.wait(3)
        with lock:
            active -= 1
        return channel.result("accepted")

    channels = [FakeChannel(str(index), blocked) for index in range(7)]
    with PushDispatcher() as dispatcher, ThreadPoolExecutor(max_workers=2) as callers:
        futures = [callers.submit(dispatcher.send, PushMessage("live", "event"), channels) for _ in range(2)]
        try:
            assert four_started.wait(2)
            assert starts == 4
            assert dispatcher._executor._work_queue.qsize() <= 4
        finally:
            release.set()
        assert all(future.result(timeout=3).all_accepted for future in futures)
    assert maximum == 4
    assert [channel.calls for channel in channels] == [2] * 7


@pytest.mark.parametrize("stop_dispatcher", [False, True])
def test_stop_while_waiting_for_slots_cancels_remaining_targets(stop_dispatcher):
    release = threading.Event()
    four_started = threading.Event()
    cancelled = threading.Event()
    lock = threading.Lock()
    starts = 0

    def blocked(channel, _message):
        nonlocal starts
        with lock:
            starts += 1
            if starts == 4:
                four_started.set()
        assert release.wait(3)
        return channel.result("accepted")

    channels = [FakeChannel(str(index), blocked) for index in range(7)]
    with PushDispatcher() as dispatcher, ThreadPoolExecutor(max_workers=1) as caller:
        future = caller.submit(dispatcher.send, PushMessage("live", "event"), channels,
                               cancelled=cancelled.is_set)
        try:
            assert four_started.wait(2)
            dispatcher.stop() if stop_dispatcher else cancelled.set()
        finally:
            release.set()
        report = future.result(timeout=3)
        assert [item.status for item in report.results] == ["accepted"] * 4 + ["cancelled"] * 3
        assert [channel.calls for channel in channels] == [1] * 4 + [0] * 3
        if not stop_dispatcher:
            assert dispatcher.send(PushMessage("live", "another streamer"), [FakeChannel("other")]).all_accepted


def test_stop_before_broadcast_calls_no_adapters_and_close_is_idempotent():
    dispatcher = PushDispatcher()
    channels = [FakeChannel("one")]
    dispatcher.stop()
    assert dispatcher.send(PushMessage("live", "event"), channels).results[0].status == "cancelled"
    dispatcher.close()
    dispatcher.close()
    assert dispatcher.send(PushMessage("live", "after close"), channels).results[0].status == "cancelled"
    assert channels[0].calls == 0


def test_cancellation_callback_can_stop_dispatcher_without_lock_recursion():
    with PushDispatcher() as dispatcher, ThreadPoolExecutor(max_workers=1) as caller:
        calls = 0

        def cancelled():
            nonlocal calls
            calls += 1
            if calls == 2:
                dispatcher.stop()
            return False

        channel = FakeChannel("one")
        report = caller.submit(dispatcher.send, PushMessage("live", "event"), [channel],
                               cancelled=cancelled).result(timeout=2)
        assert report.results[0].status == "cancelled"
        assert channel.calls == 0


def test_failed_cancellation_check_cancels_without_leaking_capacity():
    def broken():
        raise RuntimeError("private cancellation value")

    with PushDispatcher() as dispatcher:
        channel = FakeChannel("one")
        assert dispatcher.send(PushMessage("live", "event"), [channel], cancelled=broken).results[0].status == "cancelled"
        assert dispatcher.send(PushMessage("live", "other"), [channel]).all_accepted


def test_each_channel_task_receives_its_own_copy_of_calling_context():
    context = ContextVar("example_streamer", default="")
    token = context.set("streamer-one")
    seen = []

    def capture(channel, _message):
        seen.append(context.get())
        context.set("changed-inside-channel")
        return channel.result("accepted")

    try:
        with PushDispatcher() as dispatcher:
            assert dispatcher.send(PushMessage("live", "event"), [FakeChannel(str(i), capture) for i in range(7)]).all_accepted
        assert seen == ["streamer-one"] * 7
        assert context.get() == "streamer-one"
    finally:
        context.reset(token)


def test_clone_shares_dispatcher_without_sharing_report_or_ownership():
    with MultiChannelNotifier([config()]) as owner:
        clone = owner.clone()
        owner.channels = (FakeChannel("one"),)
        clone.channels = (FakeChannel("one", lambda channel, _message: channel.result("unknown")),)
        assert clone.dispatcher is owner.dispatcher
        assert owner.owns_dispatcher
        assert not clone.owns_dispatcher
        assert owner.send("owner")
        assert not clone.send("clone")
        assert owner.last_report.accepted_count == 1
        assert not owner.delivery_unknown
        assert clone.delivery_unknown
        clone.close()
        assert owner.send("still works")


@pytest.mark.parametrize("statuses,successful,unknown", [
    (["accepted", "accepted"], True, False),
    (["accepted", "rejected"], True, False),
    (["accepted", "unknown"], True, True),
    (["rejected", "rejected"], False, False),
    (["unknown", "rejected"], False, True),
])
def test_facade_reports_all_results_and_preserves_bool_compatibility(statuses, successful, unknown):
    received = []
    with MultiChannelNotifier([config(str(i)) for i in range(2)], on_report=received.append) as notifier:
        notifier.channels = tuple(FakeChannel(str(i), lambda channel, _message, status=status: channel.result(status))
                                  for i, status in enumerate(statuses))
        assert notifier.send("event") is successful
        assert notifier.delivery_unknown is unknown
        assert received == [notifier.last_report]
        assert [item.status for item in received[0].results] == statuses


def test_empty_selection_publishes_report_without_sending():
    received = []
    with MultiChannelNotifier([], on_report=received.append) as notifier:
        assert not notifier.send("event")
        assert received[0].results == ()
        assert received[0].event_id
        assert "不推送" in received[0].summary
        assert not notifier.verify_connection()


def test_verify_requires_all_targets_and_keeps_callback_failure_out_of_delivery():
    with MultiChannelNotifier([config("a"), config("b")]) as notifier:
        notifier.channels = (FakeChannel("a"), FakeChannel("b", lambda channel, _message: channel.result("unknown")))
        assert not notifier.verify_connection()
        notifier.channels = (FakeChannel("a"),)
        notifier.on_report = Mock(side_effect=RuntimeError("private value"))
        assert notifier.verify_connection()
        assert notifier.last_report.all_accepted


def blocked_slots(dispatcher):
    started = [threading.Event() for _ in range(4)]
    release = [threading.Event() for _ in range(4)]

    def hold(channel, message):
        index = int(channel.channel_id)
        started[index].set()
        assert release[index].wait(6)
        return channel.result("accepted")

    future = dispatcher.submit(PushMessage("repeat", "held", streamer_id="held"),
                               [FakeChannel(str(i), hold) for i in range(4)])
    for event in started:
        assert event.wait(2)
    return release, future


def test_priority_inherits_blocking_end_without_overtaking_same_target():
    order = []
    final = threading.Event()

    def record(channel, message):
        order.append(message.title)
        if message.title == "ordinary":
            final.set()
        return channel.result("accepted")

    with PushDispatcher() as dispatcher:
        release, held = blocked_slots(dispatcher)
        channel = FakeChannel("phone", record)
        try:
            queued = [
                dispatcher.submit(PushMessage(kind, title, streamer_id=owner), [channel])
                for kind, title, owner in [("repeat", "ordinary", "a"), ("offline", "end", "b"),
                                           ("live", "new", "b"), ("live", "other", "c")]
            ]
            assert not order and dispatcher.pending_count == 4
            release[0].set()
            assert final.wait(3)
            assert order == ["other", "end", "new", "ordinary"]
            assert all(job.result(timeout=2).all_accepted for job in queued)
            assert not held.done() and dispatcher.peak_pending == 4
        finally:
            for event in release:
                event.set()
    assert held.result().all_accepted


def test_each_channel_continues_independently_across_sessions():
    started = threading.Event()
    phone_live = threading.Event()
    release = threading.Event()
    seen = []

    def record(channel, message):
        seen.append((channel.channel_id, message.event_type))
        if channel.channel_id == "group" and message.event_type == "end":
            started.set()
            assert release.wait(4)
            return channel.result("unknown", error_code="timeout")
        if channel.channel_id == "phone" and message.event_type == "live":
            phone_live.set()
        return channel.result("accepted")

    channels = [FakeChannel(name, record) for name in ("phone", "group")]
    with PushDispatcher() as dispatcher:
        end = dispatcher.submit(PushMessage("end", "old", streamer_id="a"), channels)
        try:
            assert started.wait(2)
            live = dispatcher.submit(PushMessage("live", "new", streamer_id="a"), channels)
            assert phone_live.wait(2)
            assert ("group", "live") not in seen
        finally:
            release.set()
        assert end.result(timeout=2).unknown_count == 1
        assert live.result(timeout=2).all_accepted
        assert end.result().sequence < live.result().sequence
        assert end.result().event_id != live.result().event_id
    for channel in channels:
        assert [kind for name, kind in seen if name == channel.channel_id] == ["end", "live"]


def test_full_queue_purges_expired_then_reports_overflow_and_cancellation():
    with PushDispatcher(max_pending=2) as dispatcher:
        release, _held = blocked_slots(dispatcher)
        expired = threading.Event()
        channel = FakeChannel("phone")
        try:
            old = dispatcher.submit(PushMessage("daily", "old"), [channel], expired=expired.is_set)
            first = dispatcher.submit(PushMessage("repeat", "first", streamer_id="a"), [channel])
            expired.set()
            other = dispatcher.submit(PushMessage("repeat", "second", streamer_id="b"), [channel])
            assert old.result(timeout=1).results[0].error_code == "expired"
            overflow = dispatcher.submit(PushMessage("live", "overflow"), [channel]).result(timeout=1)
            assert "未提交" in overflow.summary and overflow.results[0].error_code == "queue_full"
            assert dispatcher.pending_count == dispatcher.peak_pending == 2
            dispatcher.cancel_streamer("a")
            assert first.result(timeout=1).results[0].status == "cancelled"
            assert not other.done()
            dispatcher.stop()
            assert other.result(timeout=1).results[0].status == "cancelled"
            assert not channel.calls
        finally:
            for event in release:
                event.set()
    assert dispatcher.wait_idle(timeout=1)
    assert not dispatcher.pending_count and dispatcher.active_count == 0
    assert all(not thread.is_alive() for thread in dispatcher._executor._threads)


@pytest.mark.parametrize("action", ["cancel", "expire", "refresh"])
def test_guard_checks_again_after_preparation_before_post(monkeypatch, action):
    from dataclasses import replace
    from douyin_monitor.push_channels import WebhookChannel

    prepared = threading.Event()
    release = threading.Event()
    original = PushMessage("live", "A", live_url="https://live.douyin.com/101", streamer_id="a")
    profile = replace(original, live_url="https://www.douyin.com/user/a")
    updated = threading.Event()
    expired = threading.Event()
    post = Mock(return_value=Mock(status_code=204))
    monkeypatch.setattr("requests.post", post)

    class PausedWebhook(WebhookChannel):
        def prepare(self, message):
            prepared.set()
            assert release.wait(3)
            return super().prepare(message)

    with PushDispatcher() as dispatcher:
        future = dispatcher.submit(original, [PausedWebhook(config())], expired=expired.is_set,
                                   refresh=lambda: profile if updated.is_set() else original)
        try:
            assert prepared.wait(2)
            if action == "cancel":
                dispatcher.cancel_streamer("a")
            elif action == "expire":
                expired.set()
            else:
                updated.set()
        finally:
            release.set()
        report = future.result(timeout=2)
        assert report.event_id == original.event_id
        if action == "refresh":
            assert post.call_count == 1 and report.all_accepted
            assert post.call_args.kwargs["json"]["live_url"] == profile.live_url
        else:
            post.assert_not_called()
            assert report.results[0].status == "cancelled"
            assert not report.results[0].started_at


def test_verify_uses_its_own_report_when_callback_finishes_another_send():
    with MultiChannelNotifier([config()]) as notifier:
        def finish_another(_report):
            notifier.on_report = None
            notifier.channels = (FakeChannel("one", lambda channel, _message: channel.result("rejected")),)
            assert not notifier.send("other")

        notifier.on_report = finish_another
        notifier.channels = (FakeChannel("one"),)
        assert notifier.verify_connection()
        assert not notifier.last_report.all_accepted
