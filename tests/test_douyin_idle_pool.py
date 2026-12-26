"""No external requests: exercise the actual per-source adapters with a fake transport."""

from types import SimpleNamespace
import threading
from unittest.mock import Mock

import pytest
import requests

from douyin_monitor.douyin_client import DouyinClient
from douyin_monitor.douyin_share import SHARE
from douyin_monitor.monitor_errors import ProfileAccessError


PAGE = SHARE + "123"
CATEGORY = "https://live.douyin.com/category/1_2"


@pytest.fixture
def sample(monkeypatch):
    s = SimpleNamespace(now=0, stopped=threading.Event(), status=200, sent=[])
    core = DouyinClient()
    core._monotonic = lambda: s.now
    core.enable_continuous(lambda: None, s.stopped)
    s.core, s.room, s.mobile = core, core._continuous.room, core._continuous.mobile.client

    def send(adapter, request, **kwargs):
        s.sent.append((adapter, request))
        if s.status is None:
            raise requests.ConnectionError()
        response = requests.Response()
        response.url, response.request = request.url, request
        response.status_code = s.status
        response._content_consumed, response._content = True, b""
        response.headers["Retry-After"] = "180"
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    for client in (s.core, s.room, s.mobile):
        adapter = client._adapter
        monkeypatch.setattr(adapter, "close", Mock(wraps=adapter.close))
    try:
        yield s
    finally:
        core.close()


def test_only_idle_mobile_transport_is_recycled_and_session_is_preserved(sample):
    s = sample
    session = s.mobile.session
    session.cookies.set("example", "present", domain="webcast.amemv.com")
    for s.now in (0, 89, 178):
        for client in (s.core, s.room, s.mobile):
            client.session.get(PAGE)
    assert not s.mobile._adapter.close.called
    s.now += 90
    for client in (s.core, s.room, s.mobile):
        client.session.get(PAGE)
    s.mobile._adapter.close.assert_called_once_with()
    assert not s.room._adapter.close.called and not s.core._adapter.close.called
    assert len(s.sent) == 12 and s.mobile.session is session
    assert s.sent[-1][1].headers["Cookie"] == "example=present"


def test_recent_directory_use_does_not_hide_idle_share_socket(sample):
    s = sample
    session = s.mobile.session
    session.get(PAGE)
    s.now = 60
    session.get(CATEGORY)
    s.now = 91
    session.get(PAGE)
    s.mobile._adapter.close.assert_called_once_with()
    s.now = 151
    session.get(CATEGORY)  # The previous reset already discarded both hosts' pools.
    s.mobile._adapter.close.assert_called_once_with()


def test_stop_during_pool_reset_prevents_the_pending_send(sample):
    s = sample
    s.mobile.session.get(PAGE)
    s.mobile._adapter.close.side_effect = s.stopped.set
    s.now = 90
    with pytest.raises(ProfileAccessError) as cancelled:
        s.mobile.session.get(PAGE)
    assert cancelled.value.error_kind == "cancelled" and len(s.sent) == 1
    s.mobile._adapter.close.side_effect = None


def test_stop_and_shared_cooldown_precede_cleanup_and_no_internal_retry(sample):
    s = sample
    s.status = 429
    s.mobile.session.get(PAGE)
    s.now = 100
    with pytest.raises(ProfileAccessError) as paused:
        s.mobile.session.get(PAGE)
    assert paused.value.error_kind == "rate_limited" and paused.value.cooldown == 80
    assert not s.mobile._adapter.close.called and len(s.sent) == 1
    s.now = 180
    s.status = None
    with pytest.raises(requests.ConnectionError):
        s.mobile.session.get(PAGE)
    s.mobile._adapter.close.assert_called_once_with()
    assert len(s.sent) == 2
    s.now = 400
    s.stopped.set()
    with pytest.raises(ProfileAccessError) as cancelled:
        s.mobile.session.get(PAGE)
    assert cancelled.value.error_kind == "cancelled"
    s.mobile._adapter.close.assert_called_once_with()
    assert len(s.sent) == 2
