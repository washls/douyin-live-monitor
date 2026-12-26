from dataclasses import FrozenInstanceError

import pytest

from douyin_monitor.application import create_monitor_service, create_monitor_worker
from monitor import MonitorConfigurationError
from douyin_monitor.monitor_types import (
    MonitorEvent,
    MonitorEventType,
    StreamerSnapshot,
    StreamerStatus,
)


class FakeClient:
    def close(self):
        pass


class FakeNotifier:
    delivery_unknown = False


def config():
    return {
        "check_interval": "30",
        "repeat_notify_interval": "600",
        "max_repeat_notifications": "3",
        "max_concurrent_checks": "2",
        "notify_on_stream_end": True,
        "startup_notify": False,
        "enable_daily_intimacy_reminder": True,
        "streamers": [],
    }


def test_worker_accepts_injected_dependencies_and_clock():
    client = FakeClient()
    notifier = FakeNotifier()
    worker = create_monitor_worker(
        config(),
        {"url": "https://www.douyin.com/user/test"},
        client=client,
        notifier=notifier,
        clock=lambda: 123.0,
    )

    assert worker.client is client
    assert worker.notifier is notifier
    assert worker.state.last_status_change == 123.0


def test_missing_target_raises_domain_error():
    with pytest.raises(MonitorConfigurationError, match="未设置目标"):
        create_monitor_worker(config(), {"url": ""})


def test_douyin_options_are_passed_only_to_the_designated_worker():
    category = "https://live.douyin.com/category/1_2"
    entries = [
        {"id": "one", "url": "https://www.douyin.com/user/first", "douyin_live_category": category},
        {"id": "two", "url": "https://www.douyin.com/user/second", "douyin_share_mode": "observe"},
        {"id": "three", "url": "https://live.bilibili.com/123", "platform": "bilibili"},
        {"id": "four", "url": "https://www.douyin.com/user/fourth", "douyin_live_category": category,
         "douyin_share_mode": "recover"},
    ]
    settings = {**config(), "streamers": entries}
    service = create_monitor_service(settings, entries)
    try:
        assert len(service.streamers) == len(entries)
        for index, original in enumerate(entries):
            worker = service.worker_factory(service.streamers[index])
            try:
                for key in ("douyin_live_category", "douyin_share_mode"):
                    assert worker.config.get(key) == original.get(key)
            finally:
                worker.close()
        assert "douyin_live_category" not in settings and "douyin_share_mode" not in settings
        with pytest.raises(ValueError, match="douyin_live_category"):
            create_monitor_worker(settings, {"url": entries[2]["url"], "douyin_live_category": category})
        with pytest.raises(ValueError, match="douyin_share_mode"):
            create_monitor_worker(settings, {"url": entries[2]["url"], "douyin_share_mode": "recover"})
    finally:
        service.close()


def test_assembly_normalizes_config_and_disables_console_listener_by_default():
    service = create_monitor_service(config(), [])

    assert service.check_interval == 30
    assert service.max_concurrent_checks == 2
    assert service.enable_console_stop is False


def test_workers_share_room_cache_next_to_config(tmp_path):
    service = create_monitor_service(config(), [], config_path=tmp_path / "custom.json")
    first, second = [
        service.worker_factory({"id": name, "url": "https://www.douyin.com/user/" + name})
        for name in ("one", "two")
    ]
    try:
        cache = first.client.client.room_cache
        cache.remember("one", "101")
        assert second.client.client.room_cache is cache
        assert second.client.client.access is first.client.client.access
        assert (tmp_path / ".douyin_room_cache.json").exists()
        assert not (tmp_path / "custom.json").exists()
    finally:
        first.close()
        second.close()
        service.close()


def test_public_event_and_snapshot_are_typed_and_immutable():
    event = MonitorEvent.create("prepared", "one", nickname="主播")
    assert event.type is MonitorEventType.PREPARED
    with pytest.raises(TypeError):
        event.data["nickname"] = "changed"

    snapshot = StreamerSnapshot(
        id="one", url="https://www.douyin.com/user/one", label="",
        nickname="", status=StreamerStatus.PENDING, method="", room_id="", title="",
        last_check="", last_error="", check_count=0, consecutive_errors=0,
        consecutive_unknowns=0, suspended=False, stopped_by_user=False,
    )
    with pytest.raises(FrozenInstanceError):
        snapshot.nickname = "changed"


def test_event_data_factory_is_compatible_with_python_311():
    from dataclasses import fields
    data = next(f for f in fields(MonitorEvent) if f.name == "data")
    assert callable(data.default_factory)
    first, second = MonitorEvent(MonitorEventType.STATUS), MonitorEvent(MonitorEventType.STATUS)
    assert first.data is not second.data
    with pytest.raises(TypeError):
        first.data["event"] = 1


def test_legacy_target_migrates_only_for_old_default_config(tmp_path, monkeypatch):
    import monitor
    from douyin_monitor.streamer_config import save_config_atomic

    default = tmp_path / "config.json"
    monkeypatch.setattr(monitor, "DEFAULT_CONFIG", default)
    monkeypatch.setattr(monitor, "load_monitor_state",
                        lambda: {"target_url": "https://www.douyin.com/user/old"})
    default.write_text("{}", encoding="utf-8")
    assert monitor.load_config(default, persist_migration=False)["streamers"] == []
    assert default.read_text(encoding="utf-8") == "{}"
    config = monitor.load_config(default)
    assert len(config["streamers"]) == 1
    config["streamers"] = []
    save_config_atomic(default, config)
    for path in (default, tmp_path / "custom.json"):
        loaded = monitor.load_config(path)
        assert monitor._load_streamer_entries(path, loaded) == []
        assert monitor.load_config(path)["streamers"] == []


def test_public_worker_and_defaults_stay_compatible_after_package_move():
    import monitor
    from douyin_monitor import config_loader, runtime, worker

    assert monitor.DouyinLiveMonitor is worker.DouyinLiveMonitor
    assert monitor.MonitorConfigurationError is worker.MonitorConfigurationError
    assert monitor._default_config() == config_loader._default_config()
    assert monitor.DEFAULT_CONFIG == runtime.DEFAULT_CONFIG
    assert monitor.APP_VERSION == runtime.APP_VERSION


def test_gui_and_service_do_not_import_cli_in_fresh_process():
    from pathlib import Path
    import subprocess
    import sys

    subprocess.run(
        [sys.executable, "-c",
         "import sys, gui_entry; from douyin_monitor import application, gui_app, worker; "
         "assert 'monitor' not in sys.modules"],
        cwd=Path(__file__).resolve().parents[1], check=True, timeout=30,
    )


def test_shared_dispatcher_lifetime_survives_individual_close(monkeypatch):
    from unittest.mock import Mock
    from douyin_monitor.notifier import MultiChannelNotifier

    entries = [{"id": key, "url": "https://www.douyin.com/user/" + key} for key in ("a", "b")]
    service = create_monitor_service(config(), entries)
    first, second = (service.worker_factory(row) for row in entries)
    pool = first.notifier.dispatcher
    assert pool is second.notifier.dispatcher
    assert isinstance(first.notifier, MultiChannelNotifier) and not first.notifier.owns_dispatcher
    close_client = Mock(wraps=first.client.close)
    close_pool = Mock(wraps=pool.close)
    monkeypatch.setattr(first.client, "close", close_client)
    monkeypatch.setattr(pool, "close", close_pool)
    try:
        first.stop_and_wait()
        first.close()
        close_client.assert_called_once()
        close_pool.assert_not_called()
        assert first.notifier.cancelled()
        assert not second.notifier.cancelled()
        assert not second.notifier.send("empty scope")
    finally:
        second.close()
        service.close()
        service.close()
    assert second.notifier.cancelled()
    close_pool.assert_called_once()


def test_failed_assembly_closes_only_resources_it_created(monkeypatch):
    from unittest.mock import Mock
    from douyin_monitor import application, worker

    shared = Mock()
    monkeypatch.setattr(application, "PushDispatcher", lambda: shared)
    monkeypatch.setattr(application, "MonitorService", Mock(side_effect=ValueError("invalid")))
    with pytest.raises(ValueError):
        create_monitor_service(config(), [])
    shared.close.assert_called_once()
    owned = Mock()
    monkeypatch.setattr(worker, "create_platform_client", lambda *a, **kw: owned)
    monkeypatch.setattr(worker, "create_notifier", Mock(side_effect=ValueError("invalid")))
    row = {"url": "https://www.douyin.com/user/alice"}
    with pytest.raises(ValueError):
        create_monitor_worker(config(), row)
    owned.close.assert_called_once()
    external = Mock()
    with pytest.raises(ValueError):
        create_monitor_worker(config(), row, client=external)
    external.close.assert_not_called()
