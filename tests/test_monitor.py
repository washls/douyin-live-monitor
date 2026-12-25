import unittest
from unittest.mock import Mock, patch
import requests
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from datetime import datetime

from monitor import (
    DouyinLiveMonitor,
    MonitorState,
    _configure_console_output,
    _confirm_remove,
    _load_streamer_entries,
    is_serverchan_configured,
)
from douyin_monitor.notifier import ServerChanNotifier
from douyin_monitor.douyin_client import DouyinClient
from douyin_monitor.monitor_service import MonitorCheckCancelled


class MonitorStateTests(unittest.TestCase):
    def test_first_notification_is_retryable_until_success(self):
        state = MonitorState()
        state.transition(True, {"nickname": "主播", "room_id": "1"})

        self.assertTrue(state.should_notify_first_live())
        self.assertTrue(state.should_notify_first_live())
        self.assertFalse(state.should_notify_repeat())

        with patch("monitor.time.time", return_value=100.0):
            state.mark_first_notification_sent()
            self.assertFalse(state.should_notify_first_live())
            self.assertFalse(state.should_notify_repeat())

    def test_new_room_resets_first_notification(self):
        state = MonitorState()
        state.transition(True, {"room_id": "old"})
        state.mark_first_notification_sent()

        transition = state.transition(True, {"room_id": "new"})

        self.assertEqual(transition, "went_live")
        self.assertTrue(state.should_notify_first_live())

    def test_offline_transition_is_emitted_once(self):
        state = MonitorState()
        state.transition(True, {"room_id": "1"})

        self.assertEqual(state.transition(False, {}), "went_offline")
        self.assertEqual(state.transition(False, {}), "no_change")


class NotifierTests(unittest.TestCase):
    def test_push_url_requires_exact_https_serverchan_address(self):
        valid = "https://12345.push.ft07.com/send/example-key.send"

        self.assertEqual(
            ServerChanNotifier._parse_push_url(valid),
            {"uid": "12345", "sendkey": "example-key"},
        )
        for invalid in (
            "http://12345.push.ft07.com/send/example-key.send",
            f"{valid}.extra",
            "https://example.com/send/example-key.send",
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    ServerChanNotifier._parse_push_url(invalid)

    def test_invalid_push_url_error_does_not_echo_secret(self):
        secret = "must-not-leak"
        with self.assertRaises(ValueError) as captured:
            ServerChanNotifier._parse_push_url(
                f"https://example.com/send/{secret}.send"
            )
        self.assertNotIn(secret, str(captured.exception))

    def test_serverchan_configuration_uses_the_same_url_validation(self):
        self.assertTrue(
            is_serverchan_configured(
                {
                    "push_url": (
                        "https://12345.push.ft07.com/send/example-key.send"
                    )
                }
            )
        )
        self.assertFalse(
            is_serverchan_configured(
                {
                    "push_url": (
                        "http://12345.push.ft07.com/send/example-key.send"
                    )
                }
            )
        )

    def test_successful_send_posts_once(self):
        notifier = ServerChanNotifier(sendkey="key", uid="uid")
        response = Mock(status_code=200, text='{"code": 0, "message": "ok"}')
        response.json.return_value = {"code": 0, "message": "ok"}
        with patch("requests.post", return_value=response) as post:
            self.assertTrue(notifier.send("same notification"))
        self.assertEqual(post.call_count, 1)

    def test_timeout_is_not_retried(self):
        notifier = ServerChanNotifier(sendkey="key", uid="uid")
        with patch(
            "requests.post", side_effect=requests.Timeout()
        ) as post:
            self.assertFalse(notifier.send("same notification"))
        self.assertTrue(notifier.delivery_unknown)
        self.assertEqual(post.call_count, 1)

    def test_transport_exception_log_does_not_echo_push_url(self):
        secret = "must-not-leak"
        notifier = ServerChanNotifier(sendkey="key", uid="uid")
        notifier.api_url = f"https://1.push.ft07.com/send/{secret}.send"
        error = requests.Timeout(notifier.api_url)
        with self.assertLogs("douyin_monitor.notifier", level="WARNING") as captured:
            with patch("requests.post", side_effect=error):
                self.assertFalse(notifier.send("title"))
        self.assertNotIn(secret, "\n".join(captured.output))

    def test_unexpected_send_error_is_not_retried(self):
        notifier = ServerChanNotifier(sendkey="key", uid="uid")
        with patch(
            "requests.post",
            side_effect=RuntimeError("network failure"),
        ) as post:
            self.assertFalse(notifier.send("same notification"))
        self.assertEqual(post.call_count, 1)

    def test_custom_api_url_is_redacted_in_logs(self):
        notifier = ServerChanNotifier(sendkey="key", uid="uid")
        secret = "placeholder-secret-value"

        with self.assertLogs("douyin_monitor.notifier", level="INFO") as captured:
            notifier.set_api_url(
                f"https://12345.push.ft07.com/send/{secret}.send"
            )

        output = "\n".join(captured.output)
        self.assertNotIn(secret, output)
        self.assertIn("<redacted>", output)

    def test_short_link_redirect_is_cached(self):
        client = DouyinClient()
        redirect = Mock(
            status_code=302, is_redirect=True,
            headers={"Location": "https://www.douyin.com/user/sec_uid_1"},
        )
        response = Mock(
            status_code=200, is_redirect=False,
            url="https://www.douyin.com/user/sec_uid_1",
        )
        client.session.head = Mock(side_effect=[redirect, response])

        public_dns = [(None, None, None, None, ("8.8.8.8", 443))]
        with patch(
            "douyin_monitor.douyin_client.socket.getaddrinfo",
            return_value=public_dns,
        ):
            self.assertEqual(
                client.resolve_short_link("https://v.douyin.com/example/"),
                response.url,
            )
            self.assertEqual(
                client.resolve_short_link("https://v.douyin.com/example/"),
                response.url,
            )
        self.assertEqual(client.session.head.call_count, 2)


class MonitorControlTests(unittest.TestCase):
    def test_single_daily_reminder_preserves_valid_link_and_is_sent_once(self):
        live_monitor = object.__new__(DouyinLiveMonitor)
        live_monitor.config = {"enable_daily_intimacy_reminder": True}
        live_monitor.daily_reminder_managed_externally = False
        live_monitor.state = MonitorState()
        live_monitor.state.status = MonitorState.LIVE
        live_monitor.notifier = Mock()
        info = {"nickname": "示例主播", "room_id": "200000001", "title": "示例直播",
                "live_url": "https://www.douyin.com/user/synthetic_user"}
        with patch("douyin_monitor.worker.datetime") as clock:
            clock.now.return_value = datetime(2026, 10, 3, 23, 57)
            live_monitor._check_daily_intimacy_reminder(info)
            live_monitor._check_daily_intimacy_reminder(info)
        live_monitor.notifier.send_daily_intimacy_reminder.assert_called_once()
        self.assertEqual(live_monitor.notifier.send_daily_intimacy_reminder.call_args.kwargs["live_url"],
                         info["live_url"])

    def test_stop_during_check_prevents_late_notification(self):
        live_monitor = object.__new__(DouyinLiveMonitor)
        live_monitor.target_url = "https://www.douyin.com/user/stopping"
        live_monitor.client = Mock()
        live_monitor.state = MonitorState()
        live_monitor.notifier = Mock(delivery_unknown=False)
        live_monitor.config = {"enable_daily_intimacy_reminder": True}
        live_monitor.notify_on_end = True
        live_monitor.running = True
        live_monitor._stop_event = threading.Event()

        def finish_after_stop(**_kwargs):
            live_monitor.stop()
            return {
                "is_live": True,
                "nickname": "停止中的主播",
                "room_id": "room-late",
                "title": "不应通知",
            }

        live_monitor.client.check_live.side_effect = finish_after_stop

        with self.assertRaises(MonitorCheckCancelled):
            live_monitor.check_once()

        live_monitor.notifier.send_live_notification.assert_not_called()
        self.assertEqual(live_monitor.state.status, MonitorState.UNKNOWN)

    def test_stop_during_transition_prevents_late_notification(self):
        live_monitor = object.__new__(DouyinLiveMonitor)
        live_monitor.target_url = "https://www.douyin.com/user/stopping"
        live_monitor.client = Mock()
        live_monitor.client.check_live.return_value = {
            "is_live": True,
            "nickname": "停止中的主播",
            "room_id": "room-late",
            "title": "不应通知",
        }
        live_monitor.state = MonitorState()
        original_transition = live_monitor.state.transition

        def transition_then_stop(is_live, info):
            transition = original_transition(is_live, info)
            live_monitor.stop()
            return transition

        live_monitor.state.transition = Mock(side_effect=transition_then_stop)
        live_monitor.notifier = Mock(delivery_unknown=False)
        live_monitor.config = {"enable_daily_intimacy_reminder": True}
        live_monitor.notify_on_end = True
        live_monitor.running = True
        live_monitor._stop_event = threading.Event()

        with self.assertRaises(MonitorCheckCancelled):
            live_monitor.check_once()

        live_monitor.notifier.send_live_notification.assert_not_called()

    def test_indeterminate_check_then_live_notifies_once(self):
        live_monitor = object.__new__(DouyinLiveMonitor)
        live_monitor.target_url = "https://www.douyin.com/user/recovering"
        live_monitor.client = Mock()
        unknown_result = {
                "is_live": False,
                "indeterminate": True,
                "error": "profile_api_empty_response",
            }
        live_monitor.client.check_live.side_effect = [
            *[unknown_result for _ in range(12)],
            {
                "is_live": True,
                "nickname": "恢复主播",
                "room_id": "room-1",
                "title": "直播标题",
            },
            {
                "is_live": True,
                "nickname": "恢复主播",
                "room_id": "room-1",
                "title": "直播标题",
            },
        ]
        live_monitor.state = MonitorState()
        live_monitor.notifier = Mock(delivery_unknown=False)
        live_monitor.notifier.send_live_notification.return_value = True
        live_monitor.config = {"enable_daily_intimacy_reminder": False}
        live_monitor.notify_on_end = True

        for _ in range(12):
            with self.assertRaisesRegex(RuntimeError, "profile_api_empty_response"):
                live_monitor.check_once()

        live_monitor.check_once()
        live_monitor.check_once()

        live_monitor.notifier.send_live_notification.assert_called_once()

    def test_run_delegates_to_single_worker_service(self):
        live_monitor = DouyinLiveMonitor(
            {"startup_notify": False, "enable_daily_intimacy_reminder": True},
            "https://www.douyin.com/user/recovering", client=Mock(), notifier=Mock(),
        )
        live_monitor.state.streamer_nickname = "恢复主播"

        with patch("douyin_monitor.worker.MonitorService") as service_class:
            live_monitor.run()

        service_class.return_value.run.assert_called_once_with()
        args, kwargs = service_class.call_args
        self.assertEqual(len(args[0]), 1)
        self.assertIs(kwargs["worker_factory"](args[0][0]), live_monitor)
        self.assertTrue(kwargs["enable_console_stop"])
        self.assertFalse(kwargs["owns_workers"])
        live_monitor.client.close.assert_called_once_with()

    def test_windows_console_is_reconfigured_without_being_closed(self):
        stream = Mock()

        with patch("monitor.sys.platform", "win32"):
            _configure_console_output(stream)

        stream.reconfigure.assert_called_once_with(
            encoding="utf-8", errors="replace"
        )
        stream.close.assert_not_called()

    def test_stop_marks_monitor_as_not_running(self):
        monitor = object.__new__(DouyinLiveMonitor)
        monitor.running = True
        monitor._stop_event = threading.Event()

        monitor.stop()

        self.assertFalse(monitor.running)
        self.assertTrue(monitor._stop_event.is_set())

    def test_remove_confirmation_eof_requires_yes_flag(self):
        stdin = Mock()
        stdin.isatty.return_value = True
        entry = {
            "id": "streamer-one",
            "url": "https://www.douyin.com/user/example",
            "label": "测试主播",
        }

        with patch("monitor.sys.stdin", stdin), patch(
            "builtins.input", side_effect=EOFError
        ):
            with self.assertRaisesRegex(ValueError, "--yes"):
                _confirm_remove(entry, assume_yes=False)

    def test_existing_streamers_do_not_log_legacy_migration(self):
        config = {
            "streamers": [
                {
                    "id": "streamer-one",
                    "url": "https://www.douyin.com/user/example",
                    "label": "现有主播",
                    "enabled": True,
                }
            ],
            "max_concurrent_checks": 2,
        }
        legacy = {"target_url": "https://v.douyin.com/old/"}

        with TemporaryDirectory() as temp_dir, patch(
            "monitor.load_monitor_state", return_value=legacy
        ), patch("douyin_monitor.config_loader.logger.info") as log_info:
            entries = _load_streamer_entries(
                Path(temp_dir) / "config.json", config
            )

        self.assertEqual(len(entries), 1)
        self.assertFalse(
            any("迁移" in str(call) for call in log_info.call_args_list)
        )

    def test_invalid_legacy_streamer_does_not_block_empty_config(self):
        config = {"max_concurrent_checks": 2}
        legacy = {"target_url": "https://example.com/not-douyin"}

        with TemporaryDirectory() as temp_dir, patch(
            "monitor.load_monitor_state", return_value=legacy
        ), patch("douyin_monitor.config_loader.logger.warning") as log_warning:
            entries = _load_streamer_entries(
                Path(temp_dir) / "config.json", config
            )

        self.assertEqual(entries, [])
        self.assertTrue(log_warning.called)


if __name__ == "__main__":
    unittest.main()


def test_closed_console_does_not_swallow_live_or_end(monkeypatch):
    client, notifier = Mock(), Mock()
    client.check_live.side_effect = [{"is_live": flag} for flag in (True, True, False, False, False)]
    worker = DouyinLiveMonitor({"enable_daily_intimacy_reminder": False},
                               "https://www.douyin.com/user/test", client=client, notifier=notifier)
    monkeypatch.setattr("builtins.print", Mock(side_effect=BrokenPipeError))
    for _ in range(5):
        worker.check_once()
    assert worker.state.status == "offline"
    notifier.send_live_notification.assert_called_once()
    notifier.send_stream_end_notification.assert_called_once()


def test_legacy_run_has_one_daily_owner_and_observes_external_stop(monkeypatch):
    from douyin_monitor import monitor_service

    class TestClient:
        def resolve(self, url):
            return {"target_id": "alice", "url": url}

        def check(self, url):
            return {"is_live": True, "nickname": "alice"}

    sent = threading.Event()
    notifier = Mock()
    notifier.clone.return_value.send_daily_intimacy_reminder_for_streamers.side_effect = (
        lambda **kwargs: sent.set() or True
    )
    worker = DouyinLiveMonitor({}, "https://www.douyin.com/user/alice", client=TestClient(), notifier=notifier)
    clock = Mock()
    clock.now.return_value = datetime(2026, 11, 21, 23, 57, 1)
    monkeypatch.setattr(monitor_service, "datetime", clock)
    monkeypatch.setattr("douyin_monitor.worker.datetime", clock)
    services = []
    original = monitor_service.MonitorService.run

    def run(service):
        services.append(service)
        return original(service)

    monkeypatch.setattr(monitor_service.MonitorService, "run", run)
    thread = threading.Thread(target=worker.run)
    thread.start()
    try:
        assert sent.wait(3)
        worker.stop()
        thread.join(1)
        notifier.send_daily_intimacy_reminder.assert_not_called()
        notifier.clone.return_value.send_daily_intimacy_reminder_for_streamers.assert_called_once()
        assert not thread.is_alive()
    finally:
        if services:
            services[0].stop()
        thread.join(3)


def test_legacy_run_reuses_its_worker_after_retryable_preparation_failure(monkeypatch):
    from douyin_monitor import monitor_service

    recovered = threading.Event()

    class RecoveringClient:
        attempts = 0
        close = Mock()

        def resolve(self, url):
            self.attempts += 1
            if self.attempts == 1:
                raise requests.Timeout()
            return {"target_id": "alice", "url": url}

        def check(self, url):
            recovered.set()
            return {"is_live": False}

    monkeypatch.setattr(monitor_service, "retry_delay", lambda *args: 0)
    client = RecoveringClient()
    worker = DouyinLiveMonitor({}, "https://www.douyin.com/user/alice", client=client, quiet=True)
    runner = threading.Thread(target=worker.run)
    runner.start()
    try:
        assert recovered.wait(3), client.attempts
    finally:
        worker.stop()
        runner.join(4)
    assert not runner.is_alive()
    assert client.attempts == 2
    client.close.assert_called_once()


def test_legacy_worker_with_a_notifier_clone_cannot_stop_another_owners_dispatcher(monkeypatch):
    from douyin_monitor.notifier import MultiChannelNotifier

    class Client:
        def resolve(self, url):
            return {"target_id": "alice", "url": url}

        def check(self, url):
            checked.set()
            return {"is_live": False}

    checked = threading.Event()
    post = Mock(return_value=Mock(status_code=204))
    monkeypatch.setattr(requests, "post", post)
    with MultiChannelNotifier([{
        "type": "webhook", "id": "test", "name": "local",
        "config": {"url": "https://example.invalid/sink"},
    }]) as owner:
        worker = DouyinLiveMonitor({}, "https://www.douyin.com/user/alice",
                                   client=Client(), notifier=owner.clone(), quiet=True)
        runner = threading.Thread(target=worker.run)
        runner.start()
        try:
            assert checked.wait(3)
        finally:
            worker.stop()
            runner.join(4)
        assert not runner.is_alive()
        assert owner.send("still available")
        post.assert_called_once()
