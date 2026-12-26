import sys
from unittest.mock import Mock

import pytest

import monitor
from douyin_monitor import application, windows_integration


def cli_config():
    return {
        **monitor._default_config(),
        "push_url": "https://12345.push.ft07.com/send/example-key.send",
        "streamers": [
            {
                "id": "one",
                "url": "https://www.douyin.com/user/test",
                "label": "测试主播",
                "enabled": True,
            }
        ],
    }


def prepare_cli(monkeypatch, arguments):
    config = cli_config()
    monkeypatch.setattr(sys, "argv", ["monitor.py", *arguments])
    monkeypatch.setattr(monitor, "setup_logging", lambda *args, **kwargs: None)
    monkeypatch.setattr(monitor, "load_config", lambda _path: config)
    monkeypatch.setattr(monitor, "load_monitor_state", lambda: {})
    monkeypatch.setattr(
        application,
        "load_streamer_entries",
        lambda _path, loaded, _state: list(loaded["streamers"]),
    )
    monkeypatch.setattr(monitor, "is_serverchan_configured", lambda _config: True)
    return config


@pytest.mark.parametrize("arguments", [[], ["--once"]])
def test_monitoring_rejects_a_second_monitor_instance(monkeypatch, arguments):
    prepare_cli(monkeypatch, arguments)
    load_config = Mock(side_effect=AssertionError("config must not be loaded"))
    monkeypatch.setattr(monitor, "load_config", load_config)
    monkeypatch.setattr(
        windows_integration.WindowsInstanceGuard,
        "acquire_monitor",
        lambda: None,
    )

    with pytest.raises(SystemExit) as exc:
        monitor.main()

    assert exc.value.code == 3
    load_config.assert_not_called()


def test_douyin_diagnostics_do_not_load_settings_send_or_expose_targets(monkeypatch, capsys):
    prepare_cli(monkeypatch, ["--diagnose-douyin", "https://www.douyin.com/user/example", "--debug"])
    forbidden = Mock(side_effect=AssertionError("diagnostics must not run the monitor"))
    monkeypatch.setattr(monitor, "load_config", forbidden)
    monkeypatch.setattr(application, "create_notifier", forbidden)
    monkeypatch.setattr(windows_integration.WindowsInstanceGuard, "acquire_monitor", forbidden)
    adapter = Mock()
    adapter.resolve.return_value = {"target_id": "private_target"}
    adapter.client.check_live.return_value = {
        "is_live": False, "indeterminate": True, "nickname": "private_name",
        "source_diagnostics": {"api": {"decision": "unknown"}},
    }
    factory = Mock(return_value=adapter)
    monkeypatch.setattr(monitor, "create_platform_client", factory)
    monitor.main()
    factory.assert_called_once_with("douyin", debug=False)
    adapter.client.check_live.assert_called_once_with(sec_uid="private_target", diagnose=True)
    adapter.close.assert_called_once()
    forbidden.assert_not_called()
    output = capsys.readouterr().out
    assert "unknown" in output and "api" in output and "private_" not in output


def test_read_only_observation_uses_normal_checks_and_respects_cooldown(monkeypatch, capsys):
    prepare_cli(monkeypatch, ["--diagnose-douyin", "https://www.douyin.com/user/example",
                              "--observe-minutes", "1"])
    monkeypatch.setattr(monitor, "load_config", Mock(side_effect=AssertionError))
    monkeypatch.setattr(application, "create_notifier", Mock(side_effect=AssertionError))
    elapsed = [0]
    timer = Mock()
    timer.monotonic.side_effect = lambda: elapsed[0]
    timer.sleep.side_effect = lambda delay: elapsed.append(elapsed.pop() + delay)
    monkeypatch.setattr(monitor, "time", timer)
    adapter = Mock()
    adapter.resolve.return_value = {"target_id": "private_user"}
    adapter.client.check_live.side_effect = [
        {"indeterminate": True, "error_kind": "empty_response", "source_diagnostics": {}},
        {"is_live": False, "source_diagnostics": {}, "cooldown": 90},
    ]
    monkeypatch.setattr(monitor, "create_platform_client", Mock(return_value=adapter))
    monitor.main()
    assert elapsed == [60]
    assert [call.args[0] for call in timer.sleep.call_args_list] == [10, 50]
    assert adapter.client.check_live.call_count == 2
    adapter.client.check_live.assert_called_with(sec_uid="private_user", diagnose=False)
    adapter.close.assert_called_once()
    assert "private" not in capsys.readouterr().out


def test_once_releases_the_monitor_lock(monkeypatch):
    prepare_cli(monkeypatch, ["--once"])
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr("builtins.input", Mock(side_effect=AssertionError("unexpected pause")))
    guard = Mock()
    service = Mock()
    service.check_all_once.return_value = {
        "one": {
            "nickname": "测试主播",
            "is_live": False,
            "method": "fake",
        }
    }
    monkeypatch.setattr(
        windows_integration.WindowsInstanceGuard,
        "acquire_monitor",
        lambda: guard,
    )
    monkeypatch.setattr(application, "create_monitor_service", lambda *args, **kwargs: service)

    monitor.main()

    service.check_all_once.assert_called_once_with()
    service.close.assert_called_once_with()
    guard.close.assert_called_once_with()


def test_once_partial_failure_returns_nonzero(monkeypatch):
    config = prepare_cli(monkeypatch, ["--once"])
    config["streamers"].append({**config["streamers"][0], "id": "two"})
    guard = Mock()
    service = Mock()
    service.check_all_once.return_value = {"one": {"is_live": False}}
    monkeypatch.setattr(windows_integration.WindowsInstanceGuard, "acquire_monitor", lambda: guard)
    monkeypatch.setattr(application, "create_monitor_service", lambda *args, **kwargs: service)
    with pytest.raises(SystemExit) as caught:
        monitor.main()
    assert caught.value.code == 1
    service.close.assert_called_once_with()
    guard.close.assert_called_once_with()


def test_configuration_commands_do_not_acquire_the_monitor_lock(monkeypatch, capsys):
    prepare_cli(monkeypatch, ["--list-streamers"])

    def unexpected_lock():
        raise AssertionError("configuration command acquired the monitor lock")

    monkeypatch.setattr(
        windows_integration.WindowsInstanceGuard,
        "acquire_monitor",
        unexpected_lock,
    )

    monitor.main()

    assert "测试主播" in capsys.readouterr().out


@pytest.mark.parametrize("mode", [None, "off", "observe", "recover"])
def test_add_streamer_with_optional_douyin_settings_is_config_only(tmp_path, monkeypatch, mode):
    path = tmp_path / "example.json"
    url = "https://www.douyin.com/user/demo"
    category = "https://live.douyin.com/category/1_2/"
    forbidden = Mock(side_effect=AssertionError("unexpected monitoring"))
    monkeypatch.setattr(monitor, "setup_logging", Mock())
    monkeypatch.setattr(windows_integration.WindowsInstanceGuard, "acquire_monitor", forbidden)
    monkeypatch.setattr(application, "create_monitor_service", forbidden)
    args = ["monitor.py", "--config", str(path), "--add-streamer"]
    extra = ["--douyin-share-mode", mode] if mode else []
    monkeypatch.setattr(sys, "argv", [*args, url, "--douyin-live-category", category, "--label", "主播", *extra])
    monitor.main()
    monkeypatch.setattr(sys, "argv", [*args, url + "_other"])
    monitor.main()
    first, second = monitor.load_config(path)["streamers"]
    assert first["douyin_live_category"] == category and first["label"] == "主播"
    assert first.get("douyin_share_mode") == (mode if mode in ("observe", "recover") else None)
    assert "douyin_live_category" not in second and "douyin_share_mode" not in second
    forbidden.assert_not_called()


@pytest.mark.parametrize("args", [
    ["--list-streamers", "--douyin-live-category", "https://live.douyin.com/category/1"],
    ["--add-streamer", "https://live.bilibili.com/1", "--douyin-live-category", "https://live.douyin.com/category/1"],
    ["--add-streamer", "https://v.douyin.com/demo/", "--douyin-live-category", "https://live.douyin.com/category/1?q"],
    ["--list-streamers", "--douyin-share-mode", "observe"],
    ["--add-streamer", "https://live.bilibili.com/1", "--douyin-share-mode", "off"],
    ["--add-streamer", "https://v.douyin.com/demo/", "--douyin-share-mode", "yes"],
])
def test_invalid_douyin_options_rejected_before_reading_or_writing_config(monkeypatch, args):
    prepare_cli(monkeypatch, args)
    forbidden = Mock(side_effect=AssertionError("unexpected action"))
    monkeypatch.setattr(monitor, "load_config", forbidden)
    monkeypatch.setattr(windows_integration.WindowsInstanceGuard, "acquire_monitor", forbidden)
    with pytest.raises(SystemExit) as caught:
        monitor.main()
    assert caught.value.code == 2
    forbidden.assert_not_called()


@pytest.mark.parametrize("option", [
    "--test-channel", "--add-streamer", "--remove-streamer", "--enable-streamer",
    "--disable-streamer", "--config", "--diagnose-douyin", "--douyin-live-category", "--douyin-share-mode",
])
def test_explicit_empty_option_never_enters_monitor(monkeypatch, option):
    prepare_cli(monkeypatch, [option, ""])
    forbidden = Mock(side_effect=AssertionError("unexpected action"))
    monkeypatch.setattr(windows_integration.WindowsInstanceGuard, "acquire_monitor", forbidden)
    monkeypatch.setattr(monitor, "load_config", forbidden)
    with pytest.raises(SystemExit) as caught:
        monitor.main()
    assert caught.value.code == 2
    forbidden.assert_not_called()


def test_once_empty_config_exits_without_reading_input(monkeypatch):
    prepare_cli(monkeypatch, ["--once"])["streamers"] = []
    guard = Mock()
    monkeypatch.setattr(windows_integration.WindowsInstanceGuard, "acquire_monitor", lambda: guard)
    monkeypatch.setattr("builtins.input", Mock(side_effect=AssertionError("unexpected prompt")))
    with pytest.raises(SystemExit) as caught:
        monitor.main()
    assert caught.value.code == 1
    guard.close.assert_called_once()


@pytest.mark.parametrize("once", [False, True])
def test_signal_callback_does_not_log_or_stop_under_scheduler_lock(monkeypatch, once):
    prepare_cli(monkeypatch, ["--once"] if once else [])
    guard, service = Mock(), Mock()
    handlers = {}
    monkeypatch.setattr(windows_integration.WindowsInstanceGuard, "acquire_monitor", lambda: guard)
    monkeypatch.setattr(application, "create_monitor_service", lambda *a, **kw: service)
    monkeypatch.setattr(monitor.signal, "signal", lambda number, fn: handlers.update({number: fn}))

    def locked():
        for _ in range(2):
            handlers[monitor.signal.SIGINT](monitor.signal.SIGINT, None)
        service.stop.assert_not_called()
        assert service.exit_requested is True
        return {"one": {"is_live": False}} if once else True

    service.run.side_effect = service.check_all_once.side_effect = locked
    monitor.main()
    service.close.assert_called_once()
    guard.close.assert_called_once()


@pytest.mark.parametrize("flag", ["--version", "--help"])
def test_meta_flags_do_not_open_log(monkeypatch, flag):
    monkeypatch.setattr(sys, "argv", ["monitor.py", flag])
    monkeypatch.setattr(monitor, "setup_logging", Mock(side_effect=AssertionError("log opened")))
    with pytest.raises(SystemExit) as result:
        monitor.main()
    assert result.value.code == 0


def test_logging_failure_shows_warning_and_keeps_output(monkeypatch, capsys):
    import logging

    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", logging.WARNING)
    monkeypatch.setattr(monitor.runtime, "RotatingFileHandler", Mock(side_effect=PermissionError()))
    try:
        monitor.setup_logging()
        logging.getLogger("douyin_monitor").error("still visible")
        output = capsys.readouterr().out
        assert "日志" in output and "still visible" in output
    finally:
        for handler in root.handlers:
            handler.close()


def test_quiet_once_keeps_exit_code_and_suppresses_status(monkeypatch, capsys):
    prepare_cli(monkeypatch, ["--quiet", "--once"])
    service = Mock()
    service.check_all_once.return_value = {"one": {"is_live": True}}
    monkeypatch.setattr(windows_integration.WindowsInstanceGuard, "acquire_monitor", Mock(return_value=Mock()))
    monkeypatch.setattr(application, "create_monitor_service", lambda *a, **kw: service)
    monitor.main()
    assert capsys.readouterr().out == ""


def test_unwritable_configuration_reports_failure_and_releases_instance(monkeypatch):
    prepare_cli(monkeypatch, ["--once"])
    guard = Mock()
    monkeypatch.setattr(windows_integration.WindowsInstanceGuard, "acquire_monitor", lambda: guard)
    monkeypatch.setattr(monitor, "load_config", Mock(side_effect=PermissionError("read-only")))
    factory = Mock()
    monkeypatch.setattr(application, "create_monitor_service", factory)
    with pytest.raises(SystemExit) as result:
        monitor.main()
    assert result.value.code == 2
    guard.close.assert_called_once()
    factory.assert_not_called()


@pytest.mark.parametrize("prepare_error", [False, True])
def test_once_waits_for_generated_posts_and_keeps_detection_exit_status(monkeypatch, prepare_error):
    import threading
    from datetime import datetime
    from douyin_monitor.monitor_errors import ProfileLinkError
    from douyin_monitor.platform_clients import DouyinAdapter
    from test_push_dispatcher import config

    loaded = prepare_cli(monkeypatch, ["--once", "--quiet"])
    loaded.pop("push_url", None)
    loaded.update(channels=[config("single")], enable_daily_intimacy_reminder=True)
    guard = Mock()
    monkeypatch.setattr(windows_integration.WindowsInstanceGuard, "acquire_monitor", lambda: guard)
    clock = Mock()
    clock.now.return_value = datetime(2026, 12, 1, 23, 57)
    monkeypatch.setattr("douyin_monitor.monitor_service.datetime", clock)
    if prepare_error:
        monkeypatch.setattr(DouyinAdapter, "resolve", Mock(side_effect=ProfileLinkError("bad target")))
    else:
        monkeypatch.setattr(DouyinAdapter, "resolve", lambda self, url: {"target_id": "one", "url": url})
    monkeypatch.setattr(DouyinAdapter, "check", lambda self, url: {"is_live": True, "live_url": url})
    posts, completed = [], []

    def post(url, **kwargs):
        kind = kwargs["json"]["event_type"]
        posts.append(kind)
        completed.append((not guard.close.called, threading.current_thread().name))
        return Mock(status_code=503)

    monkeypatch.setattr("requests.post", post)
    if prepare_error:
        with pytest.raises(SystemExit) as error:
            monitor.main()
        assert error.value.code == 1
        assert posts == ["monitor_alert"]
    else:
        monitor.main()
        assert sorted(posts) == ["daily_intimacy", "live"]
    assert len(completed) == len(posts)
    assert all(held and thread.startswith("push-channel") for held, thread in completed)
    guard.close.assert_called_once_with()
