"""Regression coverage for preparation recovery and one-shot fault alerts."""

from concurrent.futures import Future, ThreadPoolExecutor
import socket
import threading
from unittest.mock import Mock

import pytest
import requests

import monitor
from douyin_monitor import douyin_client, monitor_service
from douyin_monitor.douyin_client import DouyinClient
from douyin_monitor.monitor_errors import ProfileDNSError
from douyin_monitor.monitor_service import LiveStatusUnknownError, MonitorService
from douyin_monitor.monitor_types import WorkerPreparation
from douyin_monitor.notifier import ServerChanNotifier
from douyin_monitor.platform_clients import PlatformAccessError
from test_monitor_service import FakeWorker, PlatformWorker, platform_streamer, streamer


class AlertNotifier:
    def __init__(self, success=True, unknown=False):
        self.events = []
        self.metadata = []
        self.success = success
        self.delivery_unknown = unknown

    def send_monitor_alert(self, name, reason, duration, retrying, platform="douyin", live_url=""):
        self.events.append(("error" if retrying else "suspended", name, reason, duration))
        self.metadata.append((platform, live_url))
        return self.success

    def send_monitor_recovery(self, name, duration, platform="douyin", live_url=""):
        self.events.append(("recovery", name, duration))
        self.metadata.append((platform, live_url))
        return self.success


@pytest.fixture
def clock(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(monitor_service.time, "monotonic", lambda: now[0])
    return now


def failed_future(exc):
    future = Future()
    future.set_exception(exc)
    return future


def flush_alerts(service):
    with ThreadPoolExecutor(max_workers=1) as executor:
        service._notification_executor = executor
        service._check_fault_notifications()
        for _ in range(10):
            if service._alert_future is not None:
                service._alert_future.result(timeout=2)
            service._check_fault_notifications()
            if not service._pending_alerts and service._alert_future is None:
                break
        else:
            pytest.fail("notification queue did not drain")
    service._notification_executor = None


def test_douyin_offline_confirmation_across_unknowns_and_room_changes():
    client, notifier = Mock(), Mock(delivery_unknown=False)
    live = {"is_live": True, "room_id": "101", "session_id": "101", "nickname": "示例"}
    offline = {"is_live": False, "method": "api", "determined": True}
    unknown = {"is_live": False, "indeterminate": True}
    client.check_live.side_effect = [
        live, offline, live, offline, unknown, offline, requests.Timeout(),
        offline, offline, offline, live, offline, {**live, "room_id": "102", "session_id": "102"},
    ]
    worker = monitor.DouyinLiveMonitor(
        {"enable_daily_intimacy_reminder": False}, target_url="https://www.douyin.com/user/test",
        client=client, notifier=notifier,
    )
    service = MonitorService([streamer("one")], worker_factory=FakeWorker, check_interval=10)
    service.prepare_all()
    try:
        service._record_success("one", worker.check_once())
        notifier.send_live_notification.assert_called_once()
        pending = worker.check_once()
        assert pending["pending_offline"] and worker.state.status == "live"
        assert service._record_success("one", pending) == 10
        runtime = service.snapshot()[0]
        assert runtime["status"] == "confirming" and runtime["room_id"] == "101"
        assert runtime["consecutive_unknowns"] == 0 and not service._faults
        assert worker.check_once()["is_live"]
        notifier.send_live_notification.assert_called_once()
        for exc in (LiveStatusUnknownError, requests.Timeout):
            assert worker.check_once()["pending_offline"]
            with pytest.raises(exc):
                worker.check_once()
        assert worker.check_once()["pending_offline"]
        notifier.send_stream_end_notification.assert_not_called()
        assert not worker.check_once()["is_live"]
        assert worker.state.status == "offline"
        worker.check_once()
        notifier.send_stream_end_notification.assert_called_once()
        assert worker.check_once()["is_live"]
        assert worker.check_once()["pending_offline"]
        assert worker.check_once()["is_live"]
        assert notifier.send_live_notification.call_count == 3
        notifier.send_stream_end_notification.assert_called_once()
    finally:
        worker.close()
        service.close()


def test_other_platforms_do_not_inherit_douyin_confirmation():
    client, notifier = Mock(), Mock(delivery_unknown=False)
    client.check_live.side_effect = [{"is_live": True}, {"is_live": False}]
    worker = monitor.DouyinLiveMonitor(
        {"enable_daily_intimacy_reminder": False}, target_url="https://live.bilibili.com/123",
        client=client, notifier=notifier,
    )
    try:
        worker.check_once()
        assert not worker.check_once()["is_live"]
        notifier.send_stream_end_notification.assert_called_once()
    finally:
        worker.close()


def test_dns_failure_retains_retryable_type_and_safe_reason(monkeypatch):
    def fail(*args, **kwargs):
        raise socket.gaierror(11001, "getaddrinfo failed")
    monkeypatch.setattr(douyin_client.socket, "getaddrinfo", fail)
    with pytest.raises(ProfileDNSError, match="DNS") as caught:
        DouyinClient._validate_redirect_target("https://v.douyin.com/example/")
    assert isinstance(caught.value.__cause__, socket.gaierror)


def test_worker_prepare_propagates_network_error():
    client = Mock()
    client.resolve_short_link.side_effect = ProfileDNSError("DNS")
    worker = monitor.DouyinLiveMonitor(
        monitor._default_config(), "https://v.douyin.com/example/",
        client=client, notifier=Mock(),
    )
    with pytest.raises(ProfileDNSError):
        worker.prepare()
    worker.close()


def test_retry_delays_and_fifteen_minute_deadline_before_next_attempt(clock):
    notifier = AlertNotifier()
    service = MonitorService([streamer("one")], FakeWorker, check_interval=10, service_notifier=notifier)
    delays = []
    for elapsed in (0, 10, 40, 100):
        clock[0] = 100 + elapsed
        delay = service._collect_preparation("one", failed_future(ProfileDNSError("secret")))
        delays.append(delay)
    assert delays == [10, 30, 60, 120]
    assert service.snapshot()[0]["status"] == "retrying"
    assert service.snapshot()[0]["suspended"] is False
    assert service._has_runnable_workers()
    service._next_due["one"] = 1100
    clock[0] = 999
    assert service._seconds_until_next_due() == 1
    flush_alerts(service)
    assert notifier.events == []
    clock[0] = 1000
    flush_alerts(service)
    assert notifier.events == [("error", "未命名主播", "DNS 域名解析失败", 900)]
    flush_alerts(service)
    assert len(notifier.events) == 1


@pytest.mark.parametrize("success,unknown", [(True, False), (False, False), (False, True)])
def test_fault_recovery_and_new_fault_never_replay_alert(clock, success, unknown):
    notifier = AlertNotifier(success, unknown)
    service = MonitorService([streamer("one", "测试主播")], FakeWorker, service_notifier=notifier)
    service.prepare_all()
    service._record_error("one", LiveStatusUnknownError("网络连接失败"))
    clock[0] += 200
    service._record_error("one", LiveStatusUnknownError("其他错误"))
    clock[0] += 700
    flush_alerts(service)
    flush_alerts(service)
    assert len(notifier.events) == 1
    clock[0] += 30
    service._record_success("one", {"is_live": False, "method": "dual_source"})
    service._record_success("one", {"is_live": False})
    flush_alerts(service)
    assert [item[0] for item in notifier.events] == ["error", "recovery"]
    assert notifier.events[-1][-1] == 930
    service._record_error("one", LiveStatusUnknownError("unknown"))
    clock[0] += 900
    flush_alerts(service)
    assert [item[0] for item in notifier.events] == ["error", "recovery", "error"]
    assert service.snapshot()[0]["notification_status"]


def test_recovery_requires_confirmed_status_not_only_profile_resolution(clock):
    notifier = AlertNotifier()
    service = MonitorService([streamer("one")], FakeWorker, service_notifier=notifier)
    service._collect_preparation("one", failed_future(requests.Timeout("private URL")))
    clock[0] += 900
    flush_alerts(service)
    future = Future()
    worker = FakeWorker(streamer("one"))
    future.set_result((worker, WorkerPreparation("sec-test")))
    service._collect_preparation("one", future)
    flush_alerts(service)
    assert [item[0] for item in notifier.events] == ["error"]
    service._record_success("one", worker.result)
    flush_alerts(service)
    assert [item[0] for item in notifier.events] == ["error", "recovery"]


def test_transient_fault_under_threshold_and_successful_fallback_are_silent(clock):
    notifier = AlertNotifier()
    service = MonitorService([streamer("one")], FakeWorker, service_notifier=notifier)
    service._record_error("one", requests.ConnectionError("secret"))
    clock[0] += 899
    service._record_success("one", {"is_live": False, "method": "full_check"})
    clock[0] += 900
    flush_alerts(service)
    assert not notifier.events


def test_permanent_error_and_ten_errors_send_single_suspension(clock):
    notifier = AlertNotifier()
    service = MonitorService([streamer("one"), streamer("two")], FakeWorker, service_notifier=notifier)
    service._collect_preparation("one", failed_future(ValueError("https://private.invalid/token")))
    for _ in range(10):
        service._record_error("two", RuntimeError("private diagnostic"))
    flush_alerts(service)
    assert [item[0] for item in notifier.events] == ["suspended", "suspended"]
    assert "private" not in repr(notifier.events)
    assert not service._has_runnable_workers()


def test_fault_then_suspension_sends_one_additional_event(clock):
    notifier = AlertNotifier()
    service = MonitorService([streamer("one")], FakeWorker, service_notifier=notifier)
    service._record_error("one", LiveStatusUnknownError("unknown"))
    clock[0] += 900
    flush_alerts(service)
    for _ in range(11):
        service._record_error("one", RuntimeError("error"))
    flush_alerts(service)
    assert [item[0] for item in notifier.events] == ["error", "suspended"]


def test_duplicate_after_retry_is_closed_without_fault_alert(clock):
    notifier = AlertNotifier()
    service = MonitorService([streamer("one"), streamer("two")], FakeWorker, service_notifier=notifier)
    service._resolved_users["one"] = ("douyin", "same")
    service._collect_preparation("two", failed_future(ProfileDNSError("DNS")))
    worker = FakeWorker(streamer("two"))
    future = Future()
    future.set_result((worker, WorkerPreparation("same")))
    service._collect_preparation("two", future)
    clock[0] += 1000
    flush_alerts(service)
    assert worker.closed
    assert service.snapshot()[1]["suspended"]
    assert not notifier.events


@pytest.mark.parametrize("stop_all", [False, True])
def test_stopped_preparation_cannot_publish_or_alert(clock, stop_all):
    notifier = AlertNotifier()
    service = MonitorService([streamer("one")], FakeWorker, service_notifier=notifier)
    service.running = True
    if stop_all:
        service.stop()
    else:
        assert service.stop_streamer("one")
    worker = FakeWorker(streamer("one"))
    future = Future()
    future.set_result((worker, WorkerPreparation("sec-test")))
    service._collect_preparation("one", future)
    service._collect_preparation("one", failed_future(ProfileDNSError("DNS")))
    flush_alerts(service)
    assert not service._workers
    assert worker.closed
    assert not notifier.events


def test_failed_candidates_close_and_normal_streamer_keeps_running():
    created = []
    holder = {}

    def factory(entry):
        worker = FakeWorker(entry)
        if entry["id"] == "bad":
            worker.prepare = Mock(side_effect=ProfileDNSError("DNS"))
        created.append(worker)
        return worker

    def on_event(event):
        if event["type"] == "status":
            holder["service"].stop()

    service = MonitorService([streamer("bad"), streamer("good")], factory,
                             check_interval=1, on_event=on_event)
    holder["service"] = service
    assert service.run()
    assert service._runtime["good"]["check_count"] == 1
    assert all(worker.closed for worker in created)


def test_all_permanent_failures_notify_before_service_finishes():
    notifier = AlertNotifier()
    def factory(entry):
        worker = FakeWorker(entry)
        worker.prepare = Mock(side_effect=ValueError("invalid profile"))
        return worker
    service = MonitorService([streamer("one"), streamer("two")], factory,
                             check_interval=1, service_notifier=notifier)
    assert service.run() is False
    assert [item[0] for item in notifier.events] == ["suspended", "suspended"]


def test_running_service_recovers_all_failed_preparations(monkeypatch):
    attempts = [0]
    holder = {}
    def factory(entry):
        attempts[0] += 1
        worker = FakeWorker(entry)
        if attempts[0] == 1:
            worker.prepare = Mock(side_effect=ProfileDNSError("DNS"))
        return worker
    def on_event(event):
        if event["type"] == "status":
            holder["service"].stop()
    service = MonitorService([streamer("one")], factory, check_interval=1, on_event=on_event)
    original = service._collect_preparation
    def collect(streamer_id, future):
        original(streamer_id, future)
        return 0.0
    monkeypatch.setattr(service, "_collect_preparation", collect)
    holder["service"] = service
    thread = threading.Thread(target=service.run)
    thread.start()
    thread.join(3)
    if thread.is_alive():
        service.stop()
        thread.join(3)
        pytest.fail("all failed preparations did not recover")
    assert attempts == [2]
    assert service._runtime["one"]["check_count"] == 1


def test_pending_alerts_remain_bounded(clock):
    service = MonitorService([streamer("one")], FakeWorker)
    for _ in range(100):
        service._start_fault("one", "网络连接失败")
        clock[0] += 900
        service._check_fault_notifications()
        service._record_success("one", {"is_live": False})
    assert len(service._pending_alerts) <= 3


def test_stopping_streamer_cancels_alert_queued_behind_other_notification(clock):
    notifier = AlertNotifier()
    service = MonitorService([streamer("one")], FakeWorker, service_notifier=notifier)
    service._start_fault("one", "DNS 域名解析失败")
    clock[0] += 900
    release = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(release.wait, 3)
        service._notification_executor = executor
        service._check_fault_notifications()
        service.stop_streamer("one")
        release.set()
        service._alert_future.result(timeout=2)
        service._check_fault_notifications()
    assert not notifier.events
    assert "取消" in service.snapshot()[0]["notification_status"]


def test_once_failure_attempts_only_once_and_notifies():
    notifier = AlertNotifier()
    worker = FakeWorker(streamer("one"))
    worker.prepare = Mock(side_effect=ProfileDNSError("DNS"))
    service = MonitorService([streamer("one")], lambda entry: worker, service_notifier=notifier)
    assert service.check_all_once() == {}
    assert worker.prepare.call_count == 1
    assert worker.closed
    assert len(notifier.events) == 1
    assert not service._futures


def test_inflight_preparation_stopped_before_return_closes_worker():
    entered, release = threading.Event(), threading.Event()
    worker = FakeWorker(streamer("one"))
    def prepare():
        entered.set()
        assert release.wait(3)
        return "sec-test"
    worker.prepare = prepare
    service = MonitorService([streamer("one")], lambda entry: worker)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(service._prepare_worker, streamer("one"))
        assert entered.wait(2)
        assert service.stop_streamer("one")
        release.set()
        future.result(timeout=2)
        service._collect_preparation("one", future)
    assert service.snapshot()[0]["status"] == "stopped"
    assert worker.closed
    assert not service._workers


def test_one_inflight_task_per_streamer():
    entered, release = threading.Event(), threading.Event()
    worker = FakeWorker(streamer("one"))
    def prepare():
        entered.set()
        assert release.wait(3)
        return "sec-test"
    worker.prepare = Mock(side_effect=prepare)
    service = MonitorService([streamer("one")], lambda entry: worker)
    service.running = True
    with ThreadPoolExecutor(max_workers=1) as executor:
        service._executor = executor
        service._submit_due_checks()
        assert entered.wait(2)
        service._submit_due_checks()
        assert len(service._futures) == 1
        release.set()
    service.stop()
    service._collect_finished()
    assert worker.prepare.call_count == 1
    assert worker.closed


def test_runtime_request_failures_keep_network_reason(monkeypatch):
    client = DouyinClient()
    monkeypatch.setattr(client, "_ensure_cookies", lambda: True)
    monkeypatch.setattr(client.session, "get", Mock(side_effect=requests.ConnectionError("secret")))
    result = client.check_live(sec_uid="example")
    assert result["indeterminate"]
    assert result["error"] == "网络连接失败"
    client.close()


def test_waiting_retry_ui_exposes_reason_time_and_notification():
    from douyin_monitor.gui_app import MonitorGui, status_text
    gui = object.__new__(MonitorGui)
    gui.runtime_by_id = {"one": {
        "status": "retrying", "last_error": "DNS 域名解析失败",
        "next_retry": "12:05:00", "notification_status": "异常/恢复通知发送失败，不重发",
    }}
    state, *_, detail = gui._streamer_row_values(streamer("one", "测试主播"))
    assert status_text(state) == "等待重试"
    assert "DNS" in detail and "12:05:00" in detail and "通知发送失败" in detail


@pytest.mark.parametrize("outcome", ["success", "rejected", "timeout", "connection", "http500"])
def test_actual_fault_notifier_submits_one_post(monkeypatch, outcome):
    response = Mock(status_code=200)
    response.json.return_value = {"code": 0 if outcome == "success" else 1}
    if outcome == "http500":
        response.status_code = 500
        response.raise_for_status.side_effect = requests.HTTPError(response=response)
    post = Mock(return_value=response)
    if outcome == "timeout":
        post.side_effect = requests.Timeout()
    if outcome == "connection":
        post.side_effect = requests.ConnectionError()
    monkeypatch.setattr(requests, "post", post)
    notifier = ServerChanNotifier(sendkey="example-key", uid="example")
    notifier.send_monitor_alert("测试主播", "DNS 域名解析失败", 300, True)
    assert post.call_count == 1
    assert notifier.delivery_unknown == (outcome in {"timeout", "connection", "http500"})


def test_continuous_preparation_dedup_is_scoped_to_platform(clock):
    entries = [platform_streamer("one", "bilibili"), platform_streamer("two", "huya"),
               platform_streamer("alias", "bilibili")]
    service = MonitorService(entries, PlatformWorker)
    workers = {}
    for entry in entries:
        worker = workers[entry["id"]] = PlatformWorker(entry)
        future = Future()
        future.set_result((worker, WorkerPreparation(platform=entry["platform"], target_id="123")))
        service._collect_preparation(entry["id"], future)
    assert set(service._workers) == {"one", "two"}
    assert workers["alias"].closed
    assert not service._faults and not service._pending_alerts
    service.close()


@pytest.mark.parametrize("kind", ["restricted", "rate_limited", "parse", "network"])
def test_platform_preparation_failure_retries_instead_of_suspending(clock, kind):
    service = MonitorService([platform_streamer("one", "huya")], PlatformWorker)
    delay = service._collect_preparation("one", failed_future(
        PlatformAccessError("https://private.invalid/token", error_kind=kind,
                            cooldown=120 if kind == "rate_limited" else 0)))
    assert delay == (120 if kind == "rate_limited" else 10)
    snapshot = service.snapshot()[0]
    assert snapshot["status"] == "retrying" and not snapshot["suspended"]
    assert snapshot["error_kind"] == kind and "private" not in snapshot["last_error"]
    if kind == "rate_limited":
        assert service._platform_cooldown == {"huya": 220}


@pytest.mark.parametrize("platform", ["douyin", "bilibili", "huya", "douyu", "kuaishou"])
def test_platform_fault_deadline_and_recovery_keep_watch_link(clock, platform):
    entry = platform_streamer("one", platform)
    url = entry["url"] = {
        "douyin": "https://live.douyin.com/123", "bilibili": "https://live.bilibili.com/123",
        "huya": "https://www.huya.com/123", "douyu": "https://www.douyu.com/123",
        "kuaishou": "https://live.kuaishou.com/u/example",
    }[platform]
    notifier = AlertNotifier()
    service = MonitorService([entry], PlatformWorker, service_notifier=notifier)
    service.prepare_all()
    service._record_success("one", {"is_live": True, "live_url": url})
    service._record_success("one", {"is_live": None, "indeterminate": True, "error_kind": "restricted"})
    clock[0] += 899
    flush_alerts(service)
    assert not notifier.events
    clock[0] += 1
    flush_alerts(service)
    assert notifier.events[0][-1] == 900
    service._record_success("one", {"is_live": None, "indeterminate": True})
    clock[0] += 900
    flush_alerts(service)
    assert [item[0] for item in notifier.events] == ["error"]
    service._record_success("one", {"is_live": False, "live_url": url})
    assert "one" not in service._faults
    assert service._runtime["one"]["consecutive_unknowns"] == 0
    service._record_success("one", {"is_live": False, "live_url": url})
    flush_alerts(service)
    assert [item[0] for item in notifier.events] == ["error", "recovery"]
    assert notifier.metadata == [(platform, url)] * 2
    service.close()


@pytest.mark.parametrize("kind", ["invalid_target", "network", "unknown", "restricted", "parse", "rate_limited"])
def test_worker_error_classification_reaches_scheduler_and_preserves_other_tasks(clock, kind):
    entry = platform_streamer("one", "bilibili")
    entry["url"] = "https://live.bilibili.com/123"
    class Adapter:
        def resolve(self, url):
            return {"target_id": "123", "url": url}
        def check(self, url):
            return {"is_live": None, "indeterminate": True, "error_kind": kind,
                    "error": "https://private.invalid/token"}
        def close(self):
            pass
    notifier = AlertNotifier()
    def factory(target):
        if target["id"] != "one":
            return FakeWorker(target)
        return monitor.DouyinLiveMonitor(monitor._default_config(), entry["url"],
                                        client=Adapter(), notifier=Mock(), platform="bilibili")
    service = MonitorService([entry, streamer("other")], factory, service_notifier=notifier)
    assert set(service.check_all_once()) == {"other"}
    snapshot = service.snapshot()[0]
    assert snapshot["error_kind"] == kind
    assert "private" not in snapshot["last_error"]
    assert service.snapshot()[1]["status"] == "offline"
    if kind == "invalid_target":
        assert snapshot["suspended"] and snapshot["consecutive_errors"] == 1
        assert snapshot["consecutive_unknowns"] == 0 and not snapshot["next_retry"]
        assert [item[0] for item in notifier.events] == ["suspended"]
    else:
        assert not snapshot["suspended"] and snapshot["consecutive_errors"] == 0
        assert snapshot["consecutive_unknowns"] == 1 and snapshot["next_retry"]
        assert not notifier.events
    service.close()


def test_new_stream_without_initial_room_id_does_not_replay_notification():
    client, notifier = Mock(), Mock(delivery_unknown=True)
    notifier.send_live_notification.return_value = False
    client.check_live.side_effect = [
        {"is_live": live, "room_id": room, "session_id": room, "nickname": "sample"}
        for live, room in [(True, "101"), (False, ""), (False, ""), (True, ""),
                           (True, "202"), (True, ""), (True, "202"), (True, "303")]
    ]
    worker = monitor.DouyinLiveMonitor({"enable_daily_intimacy_reminder": False},
                                      "https://www.douyin.com/user/test", client=client, notifier=notifier)
    try:
        calls = []
        for _ in range(8):
            worker.check_once()
            calls.append(notifier.send_live_notification.call_count)
        assert calls == [1, 1, 1, 2, 2, 2, 2, 3]
        assert worker.state.stream_room_id == "303"
        assert worker.state.notification_sent
        notifier.send_stream_end_notification.assert_called_once()
    finally:
        worker.close()


@pytest.mark.parametrize("code,kind,delay", [
    (429, "rate_limited", 120), (503, "network", 10), (403, "restricted", 60),
])
def test_short_link_http_error_is_retryable_and_not_cached(monkeypatch, clock, code, kind, delay):
    from douyin_monitor.monitor_errors import ProfileAccessError
    url = "https://v.douyin.com/example/"
    target = "https://www.douyin.com/user/example"
    entry = dict(streamer("one"), url=url)
    service = MonitorService([entry], FakeWorker, check_interval=10)
    client = DouyinClient()
    monkeypatch.setattr(client, "_validate_redirect_target", lambda value: value)
    client.session.head = Mock(side_effect=[
        Mock(status_code=code, is_redirect=False, headers={"Retry-After": "120"}),
        Mock(status_code=302, is_redirect=True, headers={"Location": target}),
        Mock(status_code=200, is_redirect=False),
    ])
    try:
        with pytest.raises(ProfileAccessError) as error:
            client.resolve_short_link(url)
        assert error.value.error_kind == kind
        assert service._collect_preparation("one", failed_future(error.value)) == delay
        assert not service.snapshot()[0].suspended
        assert client.resolve_short_link(url) == target
        assert client.resolve_short_link(url) == target
        assert client.session.head.call_count == 3
    finally:
        client.close()
        service.close()


def test_seven_rounds_profile_candidate_owner_change_and_reopening(tmp_path, monkeypatch):
    from douyin_monitor.application import create_notifier
    from douyin_monitor.platform_clients import DouyinAdapter
    from douyin_monitor.room_cache import RoomCache
    from test_douyin_client import live_room_page

    url = "https://www.douyin.com/user/alice"
    direct = "https://live.douyin.com/101"
    cache = RoomCache(tmp_path / "rooms.json")
    adapter = DouyinAdapter()
    client = adapter.client
    client.room_cache = cache
    client._ensure_cookies = Mock()
    good = live_room_page("101", "alice", room={"status": 2, "id_str": "202"})
    wrong = live_room_page("101", "alice", room={"status": 2, "id_str": "999", "owner": {"sec_uid": "bob"}})
    client._get_live_room_page = Mock(side_effect=[good, wrong, wrong, wrong, wrong, wrong])
    live = {"method": "api", "determined": True, "is_live": True, "web_rid": "101", "nickname": "A"}
    offline = {"method": "api", "determined": True, "is_live": False}
    client.check_live_by_api = Mock(side_effect=[
        live, {"method": "api", "error": "unknown"}, {**live, "room_id": "202"},
        offline, offline, {**live, "room_id": "303"},
    ])
    targets = ["https://example.invalid/phone", "https://example.invalid/group"]
    config = {"channels": [
        {"id": str(i), "type": "webhook", "config": {"url": target}}
        for i, target in enumerate(targets)
    ], "max_repeat_notifications": 0, "enable_daily_intimacy_reminder": False}
    posts = {key: [] for key in targets}

    def post(target, **kwargs):
        posts[target].append(kwargs["json"])
        return Mock(status_code=204)

    monkeypatch.setattr(requests, "post", post)
    worker = monitor.DouyinLiveMonitor(config, url, client=adapter, notifier=create_notifier(config))
    service = MonitorService([{**streamer("a"), "url": url}], worker_factory=lambda _: worker)
    service.prepare_all()
    try:
        for index, count in enumerate([1, 1, 1, 1, 1, 1, 2], 1):
            if index == 3:
                with pytest.raises(LiveStatusUnknownError) as error:
                    worker.check_once()
                service._record_error("a", error.value)
                assert not cache.lookup("alice") and worker.state.status == "live"
                assert worker.state.stream_live_url == service.snapshot()[0]["live_url"] == url
                service._queue_fault_alert("a", "error")
                assert service._pending_alerts["a", "error"]["live_url"] == url
            else:
                result = worker.check_once()
                service._record_success("a", result)
                assert result["live_url"] == (direct if index == 2 else url)
                if index == 1:
                    client._get_live_room_page.assert_not_called()
                if index in (2, 4):
                    assert worker.state.stream_session_id == "202"
                    assert worker.state.notification_sent and worker.state.repeat_notify_count == 0
                if index == 5:
                    assert result["pending_offline"] and worker.state.status == "live"
            for payloads in posts.values():
                assert sum(p["event_type"] == "live" for p in payloads) == count
                assert len(payloads) == count + (index >= 6)
                assert all(p["live_url"] == url and direct not in p["body"] for p in payloads)
                assert "主播主页" in payloads[0]["body"]
    finally:
        service.close()


def test_huya_bad_shape_recovers_in_continuous_mode_and_once_does_not_retry(monkeypatch):
    from douyin_monitor.platform_clients import HuyaAdapter

    bad = {"data": {"profileInfo": [1]}}
    good = {"data": {"profileInfo": {"profileRoom": 101}, "realLiveStatus": "ON"}}
    replies = Mock(side_effect=[bad, good, bad])
    monkeypatch.setattr(HuyaAdapter, "_json", replies)
    entry = {**platform_streamer("one", "huya"), "url": "https://www.huya.com/101"}

    def create(entry):
        return monitor.DouyinLiveMonitor({}, entry["url"], notifier=Mock())

    service = MonitorService([entry], create, service_notifier=AlertNotifier())
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(service._prepare_worker, entry)
        assert service._collect_preparation("one", future) == 10
        assert service.snapshot()[0]["status"] == "retrying"
        assert service._collect_preparation("one", pool.submit(service._prepare_worker, entry)) == 0
        assert service.snapshot()[0]["status"] != "retrying"
    service.close()
    service = MonitorService([entry], create, service_notifier=AlertNotifier())
    assert service.check_all_once() == {}
    assert replies.call_count == 3
    service.close()


def test_slow_post_does_not_delay_same_platform_or_hide_live_status(monkeypatch):
    from douyin_monitor.application import create_monitor_service
    from douyin_monitor.platform_clients import DouyinAdapter

    first_started, release, second_checked = threading.Event(), threading.Event(), threading.Event()
    checked, reports, events = [], [], []

    def check(self, url):
        key = url.rsplit("/", 1)[1]
        checked.append(key)
        if key == "b":
            second_checked.set()
        return {"is_live": key == "a", "live_url": url, "nickname": key}

    def post(url, **kwargs):
        first_started.set()
        assert release.wait(5)
        reports.append(kwargs["json"]["event_type"])
        return Mock(status_code=200)

    monkeypatch.setattr(DouyinAdapter, "resolve", lambda _self, url: {"url": url, "target_id": url})
    monkeypatch.setattr(DouyinAdapter, "check", check)
    monkeypatch.setattr(requests, "post", post)
    service = create_monitor_service(
        {"enable_daily_intimacy_reminder": False, "channels": [
            {"type": "webhook", "id": "phone", "config": {"url": "https://example.invalid/local"}}
        ]}, [streamer("a"), streamer("b")], on_event=events.append)
    service.initial_offsets = lambda count, delay: [0, 0]
    thread = threading.Thread(target=service.run)
    thread.start()
    try:
        assert first_started.wait(2)
        assert second_checked.wait(2)
        row = service.snapshot()[0]
        assert row["status"] == "live" and "等待" in row["notification_status"]
        assert not reports
        release.set()
        assert service.wait_for_deliveries(timeout=3)
        assert reports == ["live"]
        assert "已受理 1/1" in service.snapshot()[0]["notification_status"]
    finally:
        release.set()
        service.stop()
        thread.join(5)
    assert not thread.is_alive() and checked[:2] == ["a", "b"]
    assert [event["type"] for event in events].count("stopped") == 1


@pytest.mark.parametrize("invalidated", ["unknown", "confirming", "reused"])
def test_pending_live_and_fault_downgrade_revoked_direct_link_before_post(monkeypatch, invalidated):
    from douyin_monitor.application import create_monitor_service
    from douyin_monitor.platform_clients import DouyinAdapter
    from test_push_dispatcher import blocked_slots, config

    entry = streamer("a")
    direct = "https://live.douyin.com/101"
    profile = entry["url"]
    live = {"is_live": True, "nickname": "A", "live_url": direct, "room_id": "202"}
    revoke = {"is_live": None if invalidated == "unknown" else False,
              "live_url": profile, "discard_web_rid": True}
    monkeypatch.setattr(DouyinAdapter, "resolve", lambda self, url: {"target_id": "a", "url": url})
    monkeypatch.setattr(DouyinAdapter, "check", Mock(side_effect=[live, revoke, live]))
    post = Mock(return_value=Mock(status_code=204))
    monkeypatch.setattr(requests, "post", post)
    service = create_monitor_service({"channels": [config("phone"), config("group")],
                                      "enable_daily_intimacy_reminder": False}, [entry])
    service.prepare_all()
    worker = service._workers["a"]
    release, _ = blocked_slots(service._push_dispatcher)
    try:
        service._record_success("a", worker.check_once())
        service._start_fault("a", "transient")
        service._queue_fault_alert("a", "error")
        assert service._push_dispatcher.pending_count == 4
        if invalidated == "unknown":
            with pytest.raises(LiveStatusUnknownError) as error:
                worker.check_once()
            service._record_error("a", error.value)
        else:
            service._record_success("a", worker.check_once())
        assert worker.state.stream_live_url == service.snapshot()[0]["live_url"] == profile
        assert worker.state.notification_sent
        if invalidated == "reused":
            worker.check_once()
            assert worker.state.stream_live_url == direct
        for event in release:
            event.set()
        assert service.wait_for_deliveries(timeout=2)
        assert post.call_count == 4
        for call in post.call_args_list:
            data = call.kwargs["json"]
            assert data["live_url"] == profile
            assert direct not in str(data) and "主播主页" in data["body"]
        assert {r.event_type for r in service.delivery_history} == {"live", "monitor_alert"}
        assert all(r.all_accepted and len(r.results) == 2 for r in service.delivery_history)
    finally:
        for event in release:
            event.set()
        service.close()


def test_queued_mixed_result_does_not_replay_first_live_in_next_round(monkeypatch):
    from douyin_monitor.application import create_monitor_service
    from douyin_monitor.platform_clients import DouyinAdapter
    from test_push_dispatcher import config

    urls = []
    seen, release = threading.Event(), threading.Event()

    def post(url, **kwargs):
        key = url.rsplit("/", 1)[1]
        urls.append(key)
        if key == "timeout":
            seen.set()
            assert release.wait(4)
            raise requests.Timeout()
        return Mock(status_code=204 if key == "phone" else 400)

    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(DouyinAdapter, "resolve", lambda self, url: {"target_id": "a", "url": url})
    monkeypatch.setattr(DouyinAdapter, "check", lambda self, url: {
        "is_live": True, "live_url": url, "nickname": "A", "session_id": "same",
    })
    service = create_monitor_service({"channels": [config(n) for n in ("phone", "bad", "timeout")],
                                      "enable_daily_intimacy_reminder": False}, [streamer("a")])
    service.prepare_all()
    worker = service._workers["a"]
    try:
        worker.check_once()
        assert seen.wait(2)
        worker.check_once()
        assert worker.state.notification_sent and not service.delivery_history
        release.set()
        assert service.wait_for_deliveries(timeout=2)
        worker.check_once()
        assert sorted(urls) == ["bad", "phone", "timeout"]
        report, = service.delivery_history
        assert [item.status for item in report.results] == ["accepted", "rejected", "unknown"]
        assert report.streamer_id == "a" and report.run_id and report.sequence == 1
        for item in report.results:
            assert 0 < report.confirmed_at <= report.queued_at <= item.started_at <= item.finished_at
    finally:
        release.set()
        service.close()


def test_pending_post_revoked_while_fallback_profile_is_still_in_flight(monkeypatch):
    from douyin_monitor.application import create_monitor_service
    from douyin_monitor.douyin_client import DouyinClient
    from test_douyin_client import live_room_page
    from test_push_dispatcher import blocked_slots, config

    profile = "https://www.douyin.com/user/alice"
    direct = "https://live.douyin.com/101"
    good = live_room_page("101", "alice", room={"status": 2, "id_str": "202"})
    wrong = live_room_page("101", "bob", room={"status": 2, "id_str": "999"})
    waiting, finished = threading.Event(), threading.Event()

    def fallback(_client, sec_uid):
        waiting.set()
        assert finished.wait(5)
        return {"method": "api", "is_live": True, "determined": True, "web_rid": "101"}

    monkeypatch.setattr(DouyinClient, "_get_live_room_page", Mock(side_effect=[good, good, wrong]))
    monkeypatch.setattr(DouyinClient, "_ensure_cookies", Mock())
    monkeypatch.setattr(DouyinClient, "check_live_by_api", fallback)
    post = Mock(return_value=Mock(status_code=204))
    monkeypatch.setattr(requests, "post", post)
    service = create_monitor_service({"channels": [config("phone"), config("group")]},
                                     [{**streamer("a"), "url": direct}])
    release, _ = blocked_slots(service._push_dispatcher)
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        service.prepare_all()
        worker = service._workers["a"]
        service._record_success("a", worker.check_once())
        assert service.snapshot()[0]["live_url"] == direct
        task = pool.submit(worker.check_once)
        assert waiting.wait(2)
        for event in release:
            event.set()
        assert service.wait_for_deliveries(timeout=2)
        assert not task.done() and post.call_count == 2
        assert all(call.kwargs["json"]["live_url"] == profile for call in post.call_args_list)
        assert worker.state.stream_live_url == service.snapshot()[0]["live_url"] == profile
        finished.set()
        result = task.result(timeout=2)
        assert result["live_url"] == profile and result["discard_web_rid"]
        assert service.wait_for_deliveries(timeout=1) and post.call_count == 2
    finally:
        finished.set()
        for event in release:
            event.set()
        pool.shutdown(wait=True)
        service.close()
