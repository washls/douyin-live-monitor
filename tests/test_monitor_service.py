from dataclasses import dataclass
from concurrent.futures import Future, ThreadPoolExecutor
import logging
import threading
import time
from unittest.mock import Mock

import pytest

from douyin_monitor.monitor_service import LiveStatusUnknownError, MonitorService
from douyin_monitor.monitor_types import WorkerPreparation
from douyin_monitor.notifier import ServerChanNotifier
from douyin_monitor.streamer_logging import StreamerLogHandler


@dataclass
class FakeState:
    streamer_nickname: str
    status: str = "unknown"


class FakeNotifier:
    def __init__(self):
        self.messages = []
        self.daily_messages = []
        self.delivery_unknown = False

    def send(self, title, desp=""):
        self.messages.append((title, desp))
        return True

    def send_daily_intimacy_reminder_for_streamers(self, streamers, minute):
        self.daily_messages.append((list(streamers), minute))
        return True


class FakeWorker:
    def __init__(self, entry, sec_uid=None, result=None, error=None):
        self.entry = dict(entry)
        self.sec_uid = sec_uid or f"sec-{entry['id']}"
        self.result = result or {
            "nickname": entry.get("label") or entry["id"],
            "is_live": False,
            "method": "fake",
        }
        self.error = error
        self.state = FakeState(entry.get("label") or entry["id"])
        self.notifier = FakeNotifier()
        self.stopped = False
        self.closed = False

    def prepare(self):
        return self.sec_uid

    def check_once(self):
        if self.error:
            raise self.error
        return dict(self.result)

    def stop(self):
        self.stopped = True

    def close(self):
        self.closed = True


def test_console_stop_listener_is_opt_in(monkeypatch):
    calls = []
    service = MonitorService([], worker_factory=lambda entry: FakeWorker(entry))
    monkeypatch.setattr(service, "_start_stop_listener", lambda: calls.append(True))

    assert service.run() is False
    assert calls == []


def test_service_close_releases_prepared_workers():
    created = []
    service = MonitorService(
        [streamer("one")],
        worker_factory=lambda entry: created.append(FakeWorker(entry)) or created[-1],
    )
    service.prepare_all()

    service.close()

    assert created[0].stopped is True
    assert created[0].closed is True


def test_unknown_backoff_sequence_and_success_reset():
    service = MonitorService(
        [streamer("one")],
        worker_factory=lambda entry: FakeWorker(entry),
        check_interval=30,
    )
    service.prepare_all()

    delays = [
        service._record_error("one", LiveStatusUnknownError("unknown"))
        for _ in range(5)
    ]
    service._record_success(
        "one", {"nickname": "one", "is_live": False, "method": "test"}
    )

    assert delays == [60.0, 120.0, 240.0, 300.0, 300.0]
    assert service.snapshot()[0]["consecutive_unknowns"] == 0


@pytest.mark.parametrize("platform,kind,first", [
    ("douyin", "network", 10), ("douyin", "empty_response", 10),
    ("douyin", "restricted", 60), ("douyin", "parse", 60), ("douyu", "network", 60),
])
def test_fast_retry_is_only_for_transient_douyin_failures(platform, kind, first):
    entry = {**streamer("one"), "platform": platform}
    service = MonitorService([entry], worker_factory=FakeWorker, check_interval=10)
    try:
        assert service.snapshot()[0]["platform"] == platform
        exc = LiveStatusUnknownError("unknown")
        exc.error_kind = kind
        expected = [10, 30, 60, 120, 240, 300, 300] if first == 10 else [60, 120, 240, 300]
        assert [service._record_error("one", exc) for _ in expected] == expected
        service._record_success("one", {"is_live": False, "method": "api"})
        assert service._record_error("one", exc) == first
    finally:
        service.close()


def test_unknown_backoff_never_polls_faster_than_long_normal_interval():
    service = MonitorService(
        [streamer("one")],
        worker_factory=lambda entry: FakeWorker(entry),
        check_interval=600,
    )
    service.prepare_all()

    delays = [
        service._record_error("one", LiveStatusUnknownError("unknown"))
        for _ in range(5)
    ]

    assert delays == [600.0] * 5


def streamer(streamer_id, label=""):
    return {
        "id": streamer_id,
        "url": f"https://www.douyin.com/user/{streamer_id}",
        "label": label,
        "enabled": True,
    }


def test_duplicate_resolved_user_is_suspended():
    entries = [streamer("one"), streamer("two")]
    created = {}

    service = MonitorService(
        entries,
        worker_factory=lambda entry: created.setdefault(
            entry["id"], FakeWorker(entry, sec_uid="same-user")
        ),
    )

    assert service.prepare_all() == ["one"]
    snapshot = {item["id"]: item for item in service.snapshot()}
    assert snapshot["one"]["suspended"] is False
    assert snapshot["two"]["suspended"] is True
    assert "指向同一账号" in snapshot["two"]["last_error"]
    assert created["two"].closed is True


def test_one_worker_failure_does_not_block_other_worker():
    entries = [streamer("good", "正常主播"), streamer("bad", "异常主播")]

    def factory(entry):
        if entry["id"] == "bad":
            return FakeWorker(entry, error=RuntimeError("broken"))
        return FakeWorker(
            entry,
            result={"nickname": "正常主播", "is_live": True, "method": "fake"},
        )

    service = MonitorService(entries, worker_factory=factory)
    results = service.check_all_once()

    assert list(results) == ["good"]
    snapshot = {item["id"]: item for item in service.snapshot()}
    assert snapshot["good"]["status"] == "live"
    assert snapshot["bad"]["status"] == "error"
    assert snapshot["bad"]["consecutive_errors"] == 1
    assert snapshot["bad"]["suspended"] is False


def test_four_streamers_recover_one_failed_worker_without_restart():
    entries = [streamer(f"streamer-{index}") for index in range(4)]

    class RecoveringWorker(FakeWorker):
        def __init__(self, entry):
            super().__init__(entry)
            self.calls = 0

        def check_once(self):
            self.calls += 1
            if self.entry["id"] == "streamer-2" and self.calls == 1:
                raise RuntimeError("profile_api_empty_response")
            return {
                "nickname": self.entry["id"],
                "is_live": self.entry["id"] in {"streamer-0", "streamer-2"},
                "method": "api",
            }

    events = []
    service = MonitorService(
        entries,
        worker_factory=RecoveringWorker,
        max_concurrent_checks=2,
        on_event=events.append,
    )

    first = service.check_all_once()
    first_snapshot = {item["id"]: item for item in service.snapshot()}
    second = service.check_all_once()
    second_snapshot = {item["id"]: item for item in service.snapshot()}

    assert set(first) == {"streamer-0", "streamer-1", "streamer-3"}
    assert first_snapshot["streamer-0"]["status"] == "live"
    assert first_snapshot["streamer-2"]["status"] == "error"
    assert first_snapshot["streamer-3"]["status"] == "offline"
    assert set(second) == {entry["id"] for entry in entries}
    assert second_snapshot["streamer-2"]["status"] == "live"
    assert second_snapshot["streamer-2"]["consecutive_errors"] == 0
    assert any(
        event["type"] == "status"
        and event["streamer_id"] == "streamer-2"
        for event in events
    )


def test_worker_logs_receive_the_matching_streamer_context():
    events = []
    handler = StreamerLogHandler(events.append)
    root_logger = logging.getLogger()
    root_logger.addHandler(handler)

    class LoggingWorker(FakeWorker):
        def check_once(self):
            logging.getLogger("worker-test").warning(
                "检测 %s", self.entry["id"]
            )
            return super().check_once()

    try:
        service = MonitorService(
            [streamer("one"), streamer("two")],
            worker_factory=LoggingWorker,
            max_concurrent_checks=2,
        )
        service.check_all_once()
    finally:
        root_logger.removeHandler(handler)

    messages_by_id = {
        event["streamer_id"]: event["message"] for event in events
    }
    assert "检测 one" in messages_by_id["one"]
    assert "检测 two" in messages_by_id["two"]


def test_startup_notification_is_aggregated_into_one_post():
    entries = [streamer("one", "主播甲"), streamer("two", "主播乙")]
    workers = {}
    service_notifier = FakeNotifier()

    def factory(entry):
        worker = FakeWorker(entry)
        workers[entry["id"]] = worker
        return worker

    service = MonitorService(
        entries,
        worker_factory=factory,
        startup_notify=True,
        service_notifier=service_notifier,
    )
    service.prepare_all()
    service._send_startup_notification()

    assert len(service_notifier.messages) == 1
    assert all(not worker.notifier.messages for worker in workers.values())
    title, body = service_notifier.messages[0]
    assert "已启动" in title
    assert "主播甲" in body
    assert "主播乙" in body


def test_daily_intimacy_reminder_is_aggregated_once_per_minute(monkeypatch):
    entries = [
        streamer("one", "主播甲"),
        streamer("two", "主播乙"),
        streamer("offline", "未开播主播"),
    ]
    workers = {}
    service_notifier = FakeNotifier()

    def factory(entry):
        worker = FakeWorker(entry)
        workers[entry["id"]] = worker
        return worker

    service = MonitorService(
        entries,
        worker_factory=factory,
        enable_daily_intimacy_reminder=True,
        service_notifier=service_notifier,
    )
    service.prepare_all()
    service._record_success(
        "one",
        {
            "nickname": "主播甲",
            "is_live": True,
            "method": "api",
            "room_id": "101",
            "title": "甲的直播间",
        },
    )
    service._record_success(
        "two",
        {
            "nickname": "主播乙",
            "is_live": True,
            "method": "api",
            "room_id": "202",
            "title": "乙的直播间",
        },
    )
    service._record_success(
        "offline",
        {"nickname": "未开播主播", "is_live": False, "method": "api"},
    )

    class FixedDateTime:
        @classmethod
        def now(cls):
            return __import__("datetime").datetime(2026, 8, 26, 23, 57, 10)

    monkeypatch.setattr("douyin_monitor.monitor_service.datetime", FixedDateTime)

    service._check_daily_intimacy_reminder()
    service._check_daily_intimacy_reminder()

    all_daily_messages = service_notifier.daily_messages
    assert len(all_daily_messages) == 1
    live_streamers, minute = all_daily_messages[0]
    assert minute == 57
    assert [item["nickname"] for item in live_streamers] == ["主播甲", "主播乙"]
    assert all(item["nickname"] != "未开播主播" for item in live_streamers)


def test_daily_intimacy_reminder_respects_disabled_setting(monkeypatch):
    worker = FakeWorker(streamer("one", "主播甲"))
    service = MonitorService(
        [streamer("one", "主播甲")],
        worker_factory=lambda _entry: worker,
        enable_daily_intimacy_reminder=False,
    )
    service.prepare_all()
    service._record_success(
        "one", {"nickname": "主播甲", "is_live": True, "method": "api"}
    )

    class FixedDateTime:
        @classmethod
        def now(cls):
            return __import__("datetime").datetime(2026, 8, 26, 23, 57, 10)

    monkeypatch.setattr("douyin_monitor.monitor_service.datetime", FixedDateTime)
    service._check_daily_intimacy_reminder()

    assert worker.notifier.daily_messages == []


def test_daily_intimacy_reminder_does_not_block_scheduler(monkeypatch):
    started = threading.Event()
    release = threading.Event()

    class BlockingNotifier(FakeNotifier):
        def send_daily_intimacy_reminder_for_streamers(self, streamers, minute):
            started.set()
            release.wait(timeout=2)
            return super().send_daily_intimacy_reminder_for_streamers(
                streamers, minute
            )

    notifier = BlockingNotifier()
    worker = FakeWorker(streamer("one", "主播甲"))
    service = MonitorService(
        [streamer("one", "主播甲")],
        worker_factory=lambda _entry: worker,
        enable_daily_intimacy_reminder=True,
        service_notifier=notifier,
    )
    service.prepare_all()
    service._record_success(
        "one", {"nickname": "主播甲", "is_live": True, "method": "api"}
    )

    class FixedDateTime:
        @classmethod
        def now(cls):
            return __import__("datetime").datetime(2026, 8, 26, 23, 57, 10)

    monkeypatch.setattr("douyin_monitor.monitor_service.datetime", FixedDateTime)
    service.running = True
    service._notification_executor = ThreadPoolExecutor(max_workers=1)
    try:
        began = time.monotonic()
        service._check_daily_intimacy_reminder()
        elapsed = time.monotonic() - began

        assert elapsed < 0.2
        assert started.wait(timeout=1)
        service._check_daily_intimacy_reminder()
        assert worker.notifier.daily_messages == []
    finally:
        release.set()
        service._notification_executor.shutdown(wait=True)
        service._collect_daily_reminder_result()

    assert len(notifier.daily_messages) == 1


def test_monitor_service_keeps_legacy_on_event_positional_argument():
    events = []
    service = MonitorService(
        [streamer("one")],
        FakeWorker,
        30,
        2,
        False,
        events.append,
    )

    service._emit("prepared", "one")

    assert events[0]["type"] == "prepared"
    assert events[0]["streamer_id"] == "one"
    assert service.enable_daily_intimacy_reminder is True


def test_ten_errors_suspend_only_the_failing_worker():
    entries = [streamer("good"), streamer("bad")]
    service = MonitorService(entries, worker_factory=FakeWorker)
    service.prepare_all()

    for _ in range(10):
        service._record_error("bad", RuntimeError("broken"))

    snapshot = {item["id"]: item for item in service.snapshot()}
    assert snapshot["bad"]["suspended"] is True
    assert snapshot["good"]["suspended"] is False
    assert service._has_runnable_workers() is True


def test_unknown_live_status_never_suspends_and_can_recover():
    events = []
    service = MonitorService(
        [streamer("recovering")],
        worker_factory=FakeWorker,
        on_event=events.append,
    )
    service.prepare_all()

    for _ in range(12):
        service._record_error(
            "recovering",
            LiveStatusUnknownError("profile_api_empty_response"),
        )

    snapshot = service.snapshot()[0]
    assert snapshot["suspended"] is False
    assert snapshot["consecutive_errors"] == 0
    assert snapshot["status"] == "error"
    assert all(event.get("transient") for event in events if event["type"] == "error")

    service._record_success(
        "recovering",
        {"nickname": "恢复主播", "is_live": True, "method": "api"},
    )

    recovered = service.snapshot()[0]
    assert recovered["status"] == "live"
    assert recovered["last_error"] == ""


def test_stop_reaches_every_worker():
    entries = [streamer("one"), streamer("two")]
    workers = {}

    def factory(entry):
        worker = FakeWorker(entry)
        workers[entry["id"]] = worker
        return worker

    service = MonitorService(entries, worker_factory=factory)
    service.prepare_all()
    service.running = True

    service.stop()

    assert service.running is False
    assert all(worker.stopped for worker in workers.values())


def test_stop_streamer_stops_only_selected_worker_and_preserves_status():
    entries = [streamer("one", "主播甲"), streamer("two", "主播乙")]
    workers = {}
    events = []

    def factory(entry):
        worker = FakeWorker(entry)
        workers[entry["id"]] = worker
        return worker

    service = MonitorService(
        entries,
        worker_factory=factory,
        on_event=events.append,
    )
    service.prepare_all()
    service.running = True

    assert service.stop_streamer("one") is True
    assert workers["one"].stopped is True
    assert workers["two"].stopped is False
    assert service._has_runnable_workers() is True

    service._record_success(
        "one", {"nickname": "主播甲", "is_live": True, "method": "late-result"}
    )
    snapshot = {item["id"]: item for item in service.snapshot()}
    assert snapshot["one"]["status"] == "stopped"
    assert snapshot["one"]["stopped_by_user"] is True
    assert snapshot["one"]["suspended"] is True
    assert snapshot["two"]["suspended"] is False
    assert any(
        event["type"] == "streamer_stopped" and event["streamer_id"] == "one"
        for event in events
    )


def test_stop_streamer_rejects_unknown_or_already_stopped_worker():
    service = MonitorService([streamer("one")], worker_factory=FakeWorker)
    service.prepare_all()
    service.running = True

    assert service.stop_streamer("missing") is False
    assert service.stop_streamer("one") is True
    assert service.stop_streamer("one") is False


def test_stop_event_is_emitted_only_once():
    events = []
    service = MonitorService(
        [streamer("one")],
        worker_factory=FakeWorker,
        on_event=events.append,
    )
    service.prepare_all()
    service.running = True

    service.stop()
    service.stop()

    assert [event["type"] for event in events].count("stopped") == 1


def test_initial_checks_are_staggered_and_bounded():
    assert MonitorService.initial_offsets(0, 30) == []
    assert MonitorService.initial_offsets(3, 30) == [0.0, 2.0, 4.0]
    assert MonitorService.initial_offsets(4, 1) == [0.0, 0.25, 0.5, 0.75]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("check_interval", 0),
        ("check_interval", 86401),
        ("max_concurrent_checks", 0),
        ("max_concurrent_checks", 9),
    ],
)
def test_scheduler_rejects_out_of_range_limits(field, value):
    kwargs = {field: value}
    with pytest.raises(ValueError):
        MonitorService([streamer("one")], worker_factory=FakeWorker, **kwargs)


def test_scheduler_checks_all_workers_and_stops_from_event():
    entries = [streamer("one"), streamer("two")]
    status_ids = set()
    holder = {}

    def on_event(event):
        if event["type"] != "status":
            return
        status_ids.add(event["streamer_id"])
        if status_ids == {"one", "two"}:
            holder["service"].stop()

    service = MonitorService(
        entries,
        worker_factory=FakeWorker,
        check_interval=1,
        max_concurrent_checks=2,
        on_event=on_event,
    )
    holder["service"] = service
    run_result = []
    thread = threading.Thread(target=lambda: run_result.append(service.run()))

    thread.start()
    thread.join(timeout=3)

    assert thread.is_alive() is False
    assert status_ids == {"one", "two"}
    assert service.running is False
    assert run_result == [True]


def test_run_reports_failure_when_no_worker_can_prepare():
    created = []

    def factory(entry):
        worker = FakeWorker(entry)
        worker.prepare = lambda: None
        created.append(worker)
        return worker

    service = MonitorService(
        [streamer("bad")],
        worker_factory=factory,
    )

    assert service.run() is False
    assert created[0].closed is True


def platform_streamer(streamer_id, platform):
    return dict(streamer(streamer_id), platform=platform,
                url=f"https://live.example/{streamer_id}")


class PlatformWorker(FakeWorker):
    def prepare(self):
        return WorkerPreparation(platform=self.entry["platform"], target_id=self.sec_uid,
                                 url=self.entry["url"])


def test_platform_identity_keeps_cross_platform_ids_and_drops_aliases():
    entries = [platform_streamer("one", "bilibili"), platform_streamer("two", "huya"),
               platform_streamer("alias", "bilibili")]
    workers = {}
    service = MonitorService(entries, lambda entry: workers.setdefault(
        entry["id"], PlatformWorker(entry, sec_uid="123")))

    assert service.prepare_all() == ["one", "two"]
    assert service._resolved_users == {"one": ("bilibili", "123"), "two": ("huya", "123")}
    assert workers["alias"].closed
    assert service.snapshot()[0]["platform"] == "bilibili"
    service.close()


class RecordingExecutor:
    """Keep admitted tasks unfinished to expose scheduler queue growth."""
    def __init__(self):
        self.submitted = []

    def submit(self, *args):
        future = Future()
        self.submitted.append((future, args))
        return future


def test_hundred_tasks_are_fair_and_never_queue_more_than_capacity(monkeypatch):
    now = 200.0
    monkeypatch.setattr("douyin_monitor.monitor_service.time.monotonic", lambda: now)
    platforms = ["douyin", "bilibili", "huya", "douyu", "kuaishou"]
    entries = [platform_streamer(str(index), platforms[index % 5]) for index in range(100)]
    service = MonitorService(entries, PlatformWorker, max_concurrent_checks=2,
                             enable_daily_intimacy_reminder=False)
    service.running = True
    service._workers = {entry["id"]: PlatformWorker(entry) for entry in entries}
    service._next_due = {entry["id"]: 100 - int(entry["id"]) for entry in entries}
    service._executor = RecordingExecutor()
    checked = []
    for _ in range(50):
        service._submit_due_checks()
        assert len(service._futures) == 2
        assert len({service._platform(item) for item in service._futures.values()}) == 2
        submitted = len(service._executor.submitted)
        service._submit_due_checks()
        assert len(service._executor.submitted) == submitted
        assert service._seconds_until_next_due() == 1.0
        for future, streamer_id in service._futures.items():
            checked.append(streamer_id)
            future.set_result(service._workers[streamer_id].result)
        service._collect_finished()
    assert checked == [str(index) for index in reversed(range(100))]
    assert all(runtime["check_count"] == 1 for runtime in service._runtime.values())
    assert not service._futures
    service.close()


def test_preparation_and_checks_share_platform_slot(monkeypatch):
    monkeypatch.setattr("douyin_monitor.monitor_service.time.monotonic", lambda: 100.0)
    entries = [platform_streamer("prepared", "huya"), platform_streamer("pending", "huya"),
               platform_streamer("other", "douyu")]
    service = MonitorService(entries, PlatformWorker, max_concurrent_checks=8)
    service.running = True
    service._executor = RecordingExecutor()
    service._workers["prepared"] = PlatformWorker(entries[0])
    service._submit_due_checks()
    assert set(service._futures.values()) == {"prepared", "other"}
    assert len(service._preparation_futures) == 1
    assert service._seconds_until_next_due() == 1.0
    service.stop()


@pytest.mark.parametrize("platform,expected", [("douyin", 1), ("bilibili", 30), ("huya", 30),
                                                ("douyu", 30), ("kuaishou", 60)])
def test_platform_minimum_interval(platform, expected):
    service = MonitorService([platform_streamer("one", platform)], PlatformWorker, check_interval=1)
    assert service._check_delay("one") == expected
    service.check_interval = 600
    assert service._check_delay("one") == 600


def test_unknown_result_cools_only_its_platform_and_preserves_live_metadata(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("douyin_monitor.monitor_service.time.monotonic", lambda: now[0])
    entries = [platform_streamer("limited", "huya"), platform_streamer("same", "huya"),
               platform_streamer("other", "douyu")]
    service = MonitorService(entries, PlatformWorker, max_concurrent_checks=2)
    service._record_success("limited", {"is_live": True, "room_id": "123", "title": "直播",
                                         "session_id": "session", "live_url": entries[0]["url"]})
    delay = service._record_success("limited", {"indeterminate": True, "is_live": False,
                                                "error_kind": "rate_limited", "cooldown": 120,
                                                "error": "https://private.invalid/token"})
    snapshot = service.snapshot()[0]
    assert delay == 120
    assert snapshot["room_id"] == "123" and snapshot["session_id"] == "session"
    assert snapshot["status"] == "error" and snapshot["check_count"] == 1
    assert snapshot["error_kind"] == "rate_limited"
    assert "private" not in snapshot["last_error"]
    service.running = True
    service._executor = RecordingExecutor()
    service._next_due = {entry["id"]: 100.0 for entry in entries}
    service._submit_due_checks()
    assert list(service._futures.values()) == ["other"]
    assert service._seconds_until_next_due() == 30.0
    now[0] = 220.0
    service._submit_due_checks()
    assert set(service._futures.values()) == {"other", "limited"}
    service.stop()


def test_once_omits_indeterminate_result_for_partial_failure():
    entries = [streamer("unknown"), streamer("good")]
    def factory(entry):
        return FakeWorker(entry, result={"indeterminate": True, "is_live": False}) if entry["id"] == "unknown" else FakeWorker(entry)
    service = MonitorService(entries, factory)
    assert set(service.check_all_once()) == {"good"}
    assert service.snapshot()[0]["status"] == "error"
    service.close()


def test_daily_reminder_only_includes_douyin_with_watch_link(monkeypatch):
    entries = [platform_streamer("douyin", "douyin"), platform_streamer("bili", "bilibili")]
    notifier = FakeNotifier()
    service = MonitorService(entries, PlatformWorker, service_notifier=notifier)
    service.prepare_all()
    for entry in entries:
        service._record_success(entry["id"], {"is_live": True, "live_url": entry["url"]})
    class FixedDateTime:
        @classmethod
        def now(cls):
            return __import__("datetime").datetime(2026, 10, 2, 23, 57, 10)
    monkeypatch.setattr("douyin_monitor.monitor_service.datetime", FixedDateTime)
    service._check_daily_intimacy_reminder()
    assert len(notifier.daily_messages) == 1
    payload = notifier.daily_messages[0][0]
    assert len(payload) == 1 and payload[0]["platform"] == "douyin"
    assert payload[0]["live_url"] == entries[0]["url"]
    service.close()


def test_once_rate_limit_skips_remaining_platform_requests_without_blocking_others():
    entries = [platform_streamer("limited", "huya"), platform_streamer("same", "huya"),
               platform_streamer("other", "douyu")]
    workers = {}
    def factory(entry):
        worker = workers[entry["id"]] = PlatformWorker(entry)
        worker.calls = 0
        def check():
            worker.calls += 1
            if entry["id"] == "limited":
                return {"is_live": None, "indeterminate": True,
                        "error_kind": "rate_limited", "cooldown": 60}
            return worker.result
        worker.check_once = check
        return worker
    service = MonitorService(entries, factory)
    assert set(service.check_all_once()) == {"other"}
    assert workers["limited"].calls == 1 and workers["same"].calls == 0
    assert workers["other"].calls == 1
    assert service.snapshot()[1]["error_kind"] == "rate_limited"
    service.close()


def test_queued_daily_and_startup_notifications_honor_stop(monkeypatch):
    entry = streamer("one")
    notifier = FakeNotifier()
    service = MonitorService([entry], FakeWorker, startup_notify=True, service_notifier=notifier)
    service.prepare_all()
    service.stop_streamer("one")
    assert service._send_daily_intimacy_reminder(notifier, "2026-01-01", 57) == (False, False)
    service._send_startup_notification()
    assert not notifier.messages and not notifier.daily_messages
    service.close()


def test_once_skipped_request_keeps_original_cooldown_deadline(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("douyin_monitor.monitor_service.time.monotonic", lambda: now[0])
    entry = platform_streamer("one", "huya")
    service = MonitorService([entry], PlatformWorker)
    service.prepare_all()
    service._platform_cooldown["huya"] = 160.0
    now[0] = 150.0
    assert service.check_all_once() == {}
    assert service._platform_cooldown["huya"] == 160.0
    service.close()


def test_authoritative_success_still_respects_metadata_rate_limit(monkeypatch):
    monkeypatch.setattr("douyin_monitor.monitor_service.time.monotonic", lambda: 100.0)
    entries = [platform_streamer("one", "bilibili"), platform_streamer("same", "bilibili"),
               platform_streamer("other", "huya")]
    service = MonitorService(entries, PlatformWorker)
    service._record_success("one", {"is_live": True, "room_id": "123", "session_id": "session-a",
                                    "error_kind": "rate_limited", "cooldown": 120})
    snapshot = service.snapshot()[0]
    assert snapshot["status"] == "live" and snapshot["session_id"] == "session-a"
    assert not snapshot["last_error"] and not service._faults
    assert service._platform_cooldown == {"bilibili": 220.0}
    service.running = True
    service._executor = RecordingExecutor()
    service._submit_due_checks()
    assert list(service._futures.values()) == ["other"]
    service.stop()


@pytest.mark.parametrize("asynchronous", [False, True])
def test_daily_rejected_notification_is_submitted_once_per_minute(monkeypatch, asynchronous):
    response = Mock(status_code=200)
    response.json.return_value = {"code": 1}
    post = Mock(return_value=response)
    monkeypatch.setattr("requests.post", post)
    class FixedDateTime:
        @classmethod
        def now(cls):
            return __import__("datetime").datetime(2026, 10, 2, 23, 57, 10)
    monkeypatch.setattr("douyin_monitor.monitor_service.datetime", FixedDateTime)
    notifier = ServerChanNotifier(sendkey="example-key", uid="example-uid")
    service = MonitorService([streamer("one")], FakeWorker, service_notifier=notifier)
    service.prepare_all()
    service._runtime["one"].update(status="live", room_id="123")
    with ThreadPoolExecutor(max_workers=1) as executor:
        service.running = asynchronous
        service._notification_executor = executor if asynchronous else None
        service._check_daily_intimacy_reminder()
        if service._daily_reminder_future is not None:
            service._daily_reminder_future.result(timeout=2)
            service._collect_daily_reminder_result()
        service._check_daily_intimacy_reminder()
    assert post.call_count == 1
    assert service._daily_reminder_minutes_sent == {57}
    service.close()


def test_daily_deadline_wakes_scheduler_without_finished_checks(monkeypatch):
    from datetime import datetime

    clock = Mock()
    monkeypatch.setattr("douyin_monitor.monitor_service.datetime", clock)
    notifier = FakeNotifier()
    service = MonitorService([streamer("one")], FakeWorker, service_notifier=notifier, check_interval=600)
    service.prepare_all()
    service._runtime["one"].update(status="live")
    service._next_due["one"] = time.monotonic() + 600
    clock.now.return_value = datetime(2026, 12, 19, 23, 56, 30)
    assert service._seconds_until_next_due() == pytest.approx(30, abs=0.05)
    for day, minute in [(19, 57), (19, 58), (19, 59), (20, 57)]:
        clock.now.return_value = datetime(2026, 12, day, 23, minute)
        service._collect_finished()
        service._collect_finished()
    assert [minute for _, minute in notifier.daily_messages] == [57, 58, 59, 57]
    service.close()


def test_stop_before_run_is_not_lost():
    factory = Mock(side_effect=AssertionError("unexpected preparation"))
    service = MonitorService([streamer("one")], factory)
    service.stop()
    assert service.run()
    factory.assert_not_called()


def test_deferred_startup_after_all_initial_preparations_failed():
    notifier = FakeNotifier()
    service = MonitorService([streamer("one")], FakeWorker,
                             service_notifier=notifier, startup_notify=True)
    service._initial_attempts.add("one")
    with ThreadPoolExecutor(max_workers=1) as executor:
        service._notification_executor = executor
        service._check_startup_notification()
        assert not service._startup_sent
        service.prepare_all()
        service._check_startup_notification()
        service._check_startup_notification()
    assert len(notifier.messages) == 1
    service.close()


@pytest.mark.parametrize("url,expected", [
    ("https://www.douyin.com/user/example?track=PRIVATE#fragment", "https://www.douyin.com/user/example"),
    ("https://v.douyin.com/PRIVATE/", ""),
    ("https://www.douyin.com/?sec_uid=PRIVATE", ""),
])
def test_fault_link_excludes_tracking_and_unresolved_short_links(url, expected):
    service = MonitorService([dict(streamer("one"), url=url)], FakeWorker)
    service._start_fault("one", "网络故障")
    service._queue_fault_alert("one", "error")
    assert service._pending_alerts["one", "error"]["live_url"] == expected
    service.close()


def test_bad_console_keeps_reporting_success(monkeypatch):
    events = []
    service = MonitorService([streamer("a")], worker_factory=FakeWorker, on_event=events.append)
    monkeypatch.setattr("builtins.print", Mock(side_effect=OSError("closed pipe")))
    service._record_success("a", {"is_live": True})
    assert service.snapshot()[0]["status"] == "live"
    assert events[-1]["type"] == "status"


@pytest.mark.parametrize("once", [True, False])
def test_exit_intent_interrupts_single_check_and_long_wait(monkeypatch, once):
    worker = FakeWorker(streamer("one"))
    entered = threading.Event()
    released = threading.Event()
    events = []

    def check():
        entered.set()
        if once:
            assert released.wait(4)
        return worker.result

    worker.check_once = check
    worker.stop = released.set
    service = MonitorService([worker.entry], worker_factory=lambda _: worker, check_interval=86400,
                             on_event=events.append, enable_console_stop=True)
    monkeypatch.setattr(service, "_start_stop_listener", lambda: None)
    thread = threading.Thread(target=service.check_all_once if once else service.run)
    thread.start()
    try:
        assert entered.wait(2)
        with service._lock:
            service.exit_requested = True
            service.exit_requested = True
        thread.join(2)
        assert not thread.is_alive() and released.is_set()
    finally:
        released.set()
        service.close()
        thread.join(3)
    assert [event["type"] for event in events].count("stopped") == 1


@pytest.mark.parametrize("change", ["new_minute", "new_date", "offline", "disabled", "stop", "subset"])
def test_daily_revalidates_date_minute_and_current_list_on_dispatch(monkeypatch, change):
    from datetime import datetime

    clock = Mock()
    now = datetime(2026, 12, 1, 23, 57)
    clock.now.return_value = now
    monkeypatch.setattr("douyin_monitor.monitor_service.datetime", clock)
    notifier = FakeNotifier()
    service = MonitorService([streamer("a"), streamer("b")], FakeWorker, service_notifier=notifier)
    service.prepare_all()
    for key in ("a", "b"):
        service._record_success(key, {"is_live": True, "nickname": key})
    executor = Mock()
    service.running = True
    service._notification_executor = executor
    service._check_daily_intimacy_reminder()
    task, *args = executor.submit.call_args.args
    if change == "new_minute":
        clock.now.return_value = now.replace(minute=58)
    elif change == "new_date":
        clock.now.return_value = now.replace(day=2)
    elif change == "disabled":
        service.enable_daily_intimacy_reminder = False
    elif change == "stop":
        service.stop()
    else:
        service._record_success("a", {"is_live": False})
        service._record_success("b", {"is_live": change == "subset", "nickname": "updated"})
    task(*args)
    if change == "subset":
        assert [s["nickname"] for s in notifier.daily_messages[0][0]] == ["updated"]
    else:
        assert not notifier.daily_messages and not service._daily_reminder_minutes_sent
    service._daily_reminder_future = service._notification_executor = None
    if change in ("new_minute", "new_date"):
        service._check_daily_intimacy_reminder()
        assert len(notifier.daily_messages) == 1
        assert notifier.daily_messages[0][1] == clock.now().minute
    service.close()


@pytest.mark.parametrize("change", ["new_minute", "new_date", "offline", "disabled", "stop", "subset"])
def test_queued_daily_checks_fresh_members_and_slot_per_target(monkeypatch, change):
    from datetime import datetime
    from douyin_monitor.notifier import MultiChannelNotifier
    from test_push_dispatcher import blocked_slots, config

    clock = Mock()
    now = datetime(2026, 12, 1, 23, 57)
    clock.now.return_value = now
    monkeypatch.setattr("douyin_monitor.monitor_service.datetime", clock)
    payloads = []

    def post(url, **kwargs):
        payloads.append(kwargs["json"])
        return Mock(status_code=204)

    monkeypatch.setattr("requests.post", post)
    notifier = MultiChannelNotifier([config("first"), config("second")])
    dispatcher = notifier.dispatcher
    service = MonitorService([streamer("a"), streamer("b")], FakeWorker, service_notifier=notifier,
                             push_dispatcher=dispatcher, startup_notify=True)
    service.prepare_all()
    for key in ("a", "b"):
        service._record_success(key, {"is_live": True, "nickname": f"initial_{key}"})
    release, _ = blocked_slots(dispatcher)
    try:
        service._check_daily_intimacy_reminder()
        service._check_daily_intimacy_reminder()
        assert dispatcher.pending_count == 2
        if change == "new_minute":
            clock.now.return_value = now.replace(minute=58)
        elif change == "new_date":
            clock.now.return_value = now.replace(day=2)
        elif change == "disabled":
            service.enable_daily_intimacy_reminder = False
        elif change == "stop":
            service.stop()
        elif change == "subset":
            service._send_startup_notification()
            assert service.stop_streamer("a")
            service._record_success("b", {"is_live": True, "nickname": "current_b"})
        else:
            for key in ("a", "b"):
                service._record_success(key, {"is_live": False})
        if change in ("new_minute", "new_date"):
            service._check_daily_intimacy_reminder()
        for event in release:
            event.set()
        assert service.wait_for_deliveries(timeout=2)
        if change == "subset":
            assert sorted(p["event_type"] for p in payloads) == ["daily_intimacy"] * 2 + ["startup"] * 2
            assert all("current_b" in p["body"] and "initial_" not in p["body"] for p in payloads)
        elif change in ("new_minute", "new_date"):
            assert len(payloads) == 2
            assert all(f"还剩 {60 - clock.now().minute} 分钟" in p["body"] for p in payloads)
            oldest = min(service.delivery_history, key=lambda r: r.sequence)
            assert all(not target.started_at and target.error_code == "expired" for target in oldest.results)
            assert sum(r.all_accepted for r in service.delivery_history) == 1
            assert len(service.delivery_history) == 2
        else:
            assert not payloads
            assert all(r.status == "cancelled" for r in service.delivery_history[0].results)
    finally:
        for event in release:
            event.set()
        service.close()


def test_single_stop_cancels_only_that_owner_and_full_stop_reclaims_workers(monkeypatch):
    from douyin_monitor.notifier import MultiChannelNotifier
    from douyin_monitor.push_channels import PushDispatcher, PushMessage
    from test_push_dispatcher import blocked_slots, config

    post = Mock(return_value=Mock(status_code=200))
    monkeypatch.setattr("requests.post", post)
    dispatcher = PushDispatcher(max_pending=2)
    notifier = MultiChannelNotifier([config()], dispatcher=dispatcher)
    events = []
    service = MonitorService([streamer("a"), streamer("b")], FakeWorker, service_notifier=notifier,
                             push_dispatcher=dispatcher, on_event=events.append)
    service.prepare_all()
    release, _ = blocked_slots(dispatcher)
    try:
        first = service.submit_notification("a", PushMessage("live", "A"))
        second = service.submit_notification("b", PushMessage("live", "B"))
        assert not first.done() and not second.done()
        assert service.stop_streamer("a")
        assert first.result(timeout=1).results[0].error_code == "stopped"
        assert not second.done()
        release[0].set()
        assert second.result(timeout=2).all_accepted
        assert post.call_count == 1 and post.call_args.kwargs["json"]["title"] == "B"
        assert not service.submit_notification("a", PushMessage("live", "late")).result(timeout=1).all_accepted
        service.stop()
        assert not service.wait_for_deliveries(timeout=0)
    finally:
        for event in release:
            event.set()
        service.close()
        service.close()
    assert post.call_count == 1
    assert sum(e["type"] == "stopped" for e in events) == 1
    assert dispatcher.wait_idle(timeout=1)
    assert all(not thread.is_alive() for thread in dispatcher._executor._threads)


@pytest.mark.parametrize("kind", ["startup", "daily"])
def test_empty_aggregate_does_not_consume_last_pending_slot(monkeypatch, kind):
    from datetime import datetime
    from douyin_monitor.notifier import MultiChannelNotifier
    from douyin_monitor.push_channels import PushDispatcher, PushMessage
    from test_push_dispatcher import blocked_slots, config

    clock = Mock()
    clock.now.return_value = datetime(2026, 12, 1, 23, 57)
    monkeypatch.setattr("douyin_monitor.monitor_service.datetime", clock)
    post = Mock(return_value=Mock(status_code=204))
    monkeypatch.setattr("requests.post", post)
    dispatcher = PushDispatcher(max_pending=1)
    notifier = MultiChannelNotifier([config()], dispatcher=dispatcher)
    service = MonitorService([streamer("a")], FakeWorker, service_notifier=notifier,
                             push_dispatcher=dispatcher, startup_notify=True)
    service.prepare_all()
    release, _ = blocked_slots(dispatcher)
    try:
        service._record_success("a", {"is_live": True})
        if kind == "startup":
            service._send_startup_notification()
        else:
            service._check_daily_intimacy_reminder()
        assert dispatcher.pending_count == 1
        service.stop_streamer("a")
        next_job = dispatcher.submit(PushMessage("live", "next", streamer_id="b"), notifier.channels)
        assert not next_job.done()
        assert service.delivery_history[0].results[0].error_code == "expired"
        for event in release:
            event.set()
        assert next_job.result(timeout=2).all_accepted
        assert post.call_count == 1
    finally:
        for event in release:
            event.set()
        service.close()
