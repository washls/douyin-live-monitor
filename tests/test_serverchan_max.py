"""Exercise both ServerChan protocols with synthetic credentials and no network."""

import json
from unittest.mock import Mock

import pytest
import requests

import monitor
from douyin_monitor.application import create_monitor_worker, create_notifier
from douyin_monitor.notifier import ServerChanNotifier
from douyin_monitor.push_channels import PushMessage, create_push_channel
from douyin_monitor.push_config import normalize_channel, normalize_push_config
from douyin_monitor.streamer_logging import compact_log_line


KEY = "scx-123-" + "aB0" * 8
OLD = "sctp123t" + "example"
HOST = "https://123.max.ft07.com"
SC3 = f"https://123.push.ft07.com/send/{OLD}.send"
OK = {"pushid": "401", "message_id": "401"}


def channel(**config):
    return {"id": "one", "name": "手机", "type": "serverchan", "config": config}


def reply(status=200, body=OK):
    return Mock(status_code=status, json=Mock(return_value=body))


@pytest.mark.parametrize("config", [
    {"sendkey": KEY}, {"sendkey": KEY, "uid": "123"},
    {"push_url": f"{HOST}/send/{KEY}"}, {"push_url": f"{HOST}/send/{KEY}.send/"},
    {"push_url": f"{HOST}/sc3/push/send/{KEY}"}, {"push_url": f"{HOST}/{KEY}.send"},
])
def test_max_normalization_and_single_request(monkeypatch, config):
    post = Mock(return_value=reply())
    monkeypatch.setattr(requests, "post", post)
    normalized = normalize_channel(channel(**config))
    assert normalized == normalize_channel(normalized)
    assert normalized["config"]["sendkey"] == KEY
    assert not normalized["config"]["push_url"]
    with create_notifier({"channels": [normalized]}) as notifier:
        assert notifier.send("开播", "**正文**", "抖音|开播", "摘要")
        assert notifier.last_report.all_accepted
    post.assert_called_once_with(
        HOST + "/v1/send", json={"title": "开播", "desp": "**正文**", "tags": "抖音|开播", "short": "摘要"},
        headers={"Authorization": "Bearer " + KEY, "Content-Type": "application/json;charset=utf-8"},
        timeout=15, allow_redirects=False,
    )
    post.return_value.close.assert_called_once()


@pytest.mark.parametrize("config", [
    {"sendkey": KEY[:-1]}, {"sendkey": KEY.upper()}, {"sendkey": KEY, "uid": "999"},
    {"sendkey": KEY + "\nX"}, {"sendkey": KEY.replace("123", "１２３")},
    {"push_url": HOST + "/v1/send"}, {"push_url": HOST + "/send/" + OLD},
    {"push_url": HOST.replace("123", "987") + "/send/" + KEY},
    {"push_url": HOST + ".example.org/send/" + KEY},
    {"push_url": HOST + "/send/" + KEY + "?bad=1"},
    {"push_url": SC3.replace(OLD, KEY)}, {"sendkey": OLD, "uid": "456"},
    {"sendkey": KEY, "push_url": SC3},
])
def test_invalid_or_ambiguous_credentials_are_private(monkeypatch, config):
    post = Mock()
    monkeypatch.setattr(requests, "post", post)
    with pytest.raises(ValueError) as error:
        normalize_channel(channel(**config))
    assert KEY not in str(error.value) and OLD not in str(error.value)
    post.assert_not_called()


@pytest.mark.parametrize("key,url", [(KEY, HOST + "/send/" + KEY), (OLD, SC3)])
def test_url_and_bare_key_identify_one_destination(key, url):
    with pytest.raises(ValueError, match="目的地重复"):
        normalize_push_config({"channels": [
            channel(push_url=url), {**channel(sendkey=key), "id": "two"},
        ]})


def test_legacy_top_level_max_key_uses_max_name_and_keeps_id():
    result = normalize_push_config({"sendkey": KEY})["channels"][0]
    assert (result["id"], result["name"]) == ("legacy_serverchan", "Server酱 Max")
    assert monitor.is_serverchan_configured({"channels": [result]})
    assert not monitor.is_serverchan_configured({"sendkey": "scx-123-wrong"})


def test_legacy_prompt_stores_one_key_in_current_config(monkeypatch, tmp_path):
    path = tmp_path / "configured.json"
    monkeypatch.setattr("getpass.getpass", lambda _: KEY)
    monitor.prompt_serverchan_config(path, {"channels": []})
    assert normalize_push_config(json.loads(path.read_text(encoding="utf-8")))["channels"][0]["config"] == {
        "sendkey": KEY, "uid": "", "push_url": "",
    }


@pytest.mark.parametrize("config", [{"push_url": SC3}, {"sendkey": OLD}, {"sendkey": OLD, "push_uid": 123}])
def test_old_settings_keep_sc3_endpoint_and_ack(monkeypatch, config):
    post = Mock(return_value=reply(body={"code": 0, "data": OK}))
    monkeypatch.setattr(requests, "post", post)
    with create_notifier(config) as notifier:
        assert notifier.verify_connection()
    post.assert_called_once()
    assert post.call_args.args == (SC3,)
    assert "Authorization" not in post.call_args.kwargs["headers"]


@pytest.mark.parametrize("status,body,expected", [
    (200, OK, "accepted"), (200, {"code": 0}, "unknown"), (200, {}, "unknown"),
    (200, {"message_id": "", "pushid": ""}, "unknown"), (202, OK, "unknown"),
    (401, {}, "rejected"), (403, {}, "rejected"), (429, {}, "rejected"), (503, {}, "unknown"),
])
def test_max_acknowledgement(monkeypatch, status, body, expected):
    post = Mock(return_value=reply(status, body))
    monkeypatch.setattr(requests, "post", post)
    result = create_push_channel(channel(sendkey=KEY)).send(PushMessage("live", "开播"))
    assert result.status == expected
    post.assert_called_once()
    post.return_value.close.assert_called_once()


@pytest.mark.parametrize("error", [requests.Timeout(), requests.ConnectionError(), reply(500), reply(200, [])])
def test_uncertain_live_event_advances_state_without_replay(monkeypatch, error):
    post = Mock(side_effect=[error, reply()])
    monkeypatch.setattr(requests, "post", post)
    class Adapter:
        def resolve(self, url):
            return {"url": url}

    client = Adapter()
    client.check = Mock(return_value={"is_live": True, "nickname": "测试", "room_id": "123", "session_id": "a"})
    worker = create_monitor_worker(
        {"channels": [channel(sendkey=KEY)]},
        {"url": "https://live.bilibili.com/123", "platform": "bilibili"},
        client=client, clock=lambda: 100,
    )
    try:
        worker.check_once()
        assert worker.state.notification_sent and worker.notifier.delivery_unknown
        worker.check_once()
        post.assert_called_once()
        client.check.return_value = {"is_live": False, "nickname": "测试"}
        worker.check_once()
        assert post.call_count == 2 and worker.notifier.last_report.all_accepted
    finally:
        worker.close()


def test_legacy_wrapper_max_clone_cannot_forward_bearer(monkeypatch):
    post = Mock(return_value=reply())
    monkeypatch.setattr(requests, "post", post)
    notifier = ServerChanNotifier(push_url=HOST + "/send/" + KEY)
    assert notifier.clone().verify_connection()
    assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer " + KEY
    notifier.api_url = "https://example.invalid/"
    assert not notifier.send("test")
    post.assert_called_once()


def test_mixed_channels_use_independent_protocols_for_all_reminders(monkeypatch):
    def accept(url, **kwargs):
        if url == HOST + "/v1/send":
            return reply() if kwargs["headers"].get("Authorization") == "Bearer " + KEY else reply(401)
        return reply(body={"code": 0}) if url == SC3 and "Authorization" not in kwargs["headers"] else reply(403)

    post = Mock(side_effect=accept)
    monkeypatch.setattr(requests, "post", post)
    channels = [channel(push_url=SC3), {**channel(sendkey=KEY), "id": "two"}]
    with create_notifier({"channels": channels}) as notifier:
        for method, args in [
            (notifier.send_live_notification, ("主播", "123")),
            (notifier.send_repeat_live_notification, ("主播",)),
            (notifier.send_stream_end_notification, ("主播",)),
            (notifier.send_daily_intimacy_reminder, ("主播", 57)),
            (notifier.send_monitor_alert, ("主播", "异常", 60, True)),
            (notifier.send_monitor_recovery, ("主播", 60)),
        ]:
            post.reset_mock()
            assert method(*args) and notifier.last_report.all_accepted
            assert post.call_count == 2
            assert {call.args[0] for call in post.call_args_list} == {HOST + "/v1/send", SC3}


def test_max_cli_test_does_not_save_or_expose_key(monkeypatch, tmp_path, capsys, caplog):
    path = tmp_path / "config.json"
    original = json.dumps({"channels": [channel(sendkey=KEY)]})
    path.write_text(original, encoding="utf-8")
    post = Mock(return_value=reply())
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(monitor, "setup_logging", lambda: None)
    monkeypatch.setattr("sys.argv", ["monitor.py", "--config", str(path), "--test-channel", "one"])
    monitor.main()
    assert post.call_args.args[0] == HOST + "/v1/send"
    assert path.read_text(encoding="utf-8") == original
    assert KEY not in capsys.readouterr().out + caplog.text
    for value in (KEY, OLD, f"{HOST}/send/{KEY}", f"Authorization: Bearer {KEY}"):
        assert KEY not in compact_log_line(value) and OLD not in compact_log_line(value)
