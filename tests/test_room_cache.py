import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

from douyin_monitor.douyin_client import DouyinClient
from douyin_monitor.room_cache import RoomCache


def test_room_cache_privacy_expiry_and_renewal(tmp_path, monkeypatch):
    path = tmp_path / "rooms.json"
    now = 10000000
    day = 86400
    monkeypatch.setattr("douyin_monitor.room_cache.time.time", lambda: now)
    cache = RoomCache(path)
    cache.remember("private_user", "101")
    cache.remember("another", "0")
    digest = hashlib.sha256(b"private_user").hexdigest()
    assert json.loads(path.read_text()) == {digest: {"web_rid": "101", "verified_at": now}}
    now += 29 * day
    cache.remember("private_user", "101")
    now += 2 * day
    assert RoomCache(path).lookup("private_user") == "101"
    now += 28 * day
    assert not RoomCache(path).lookup("private_user")
    assert not cache.lookup("private_user")


def test_corrupt_and_unwritable_cache_falls_back_to_memory(tmp_path, monkeypatch):
    path = tmp_path / "cache.json"
    path.write_bytes(b"invalid")
    cache = RoomCache(path)
    assert not cache.lookup("user")
    monkeypatch.setattr("douyin_monitor.room_cache.os.replace", Mock(side_effect=PermissionError))
    cache.remember("user", "123")
    assert cache.lookup("user") == "123"
    assert path.read_bytes() == b"invalid"
    assert list(tmp_path.iterdir()) == [path]
    cache.forget("user")
    assert not cache.lookup("user")


def test_shared_cache_is_atomic_and_bounded(tmp_path):
    path = tmp_path / "rooms.json"
    cache = RoomCache(path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda i: cache.remember(f"user-{i}", str(i)), range(1, 111)))
    assert len(json.loads(path.read_text())) == 100
    assert len(list(tmp_path.iterdir())) == 1


def test_restart_rechecks_identity_and_rejects_wrong_cache(tmp_path):
    path = tmp_path / "rooms.json"
    client = DouyinClient()
    client._ensure_cookies = Mock()
    client.room_cache = RoomCache(path)
    client.room_cache.remember("test", "101")
    client.room_cache = RoomCache(path)
    client.check_live_by_room_page = Mock(side_effect=[
        {"method": "room_page", "error": "room_identity_missing"},
        {"method": "room_page", "error": "room_identity_mismatch"},
        {"method": "room_page", "is_live": False, "determined": True},
    ])
    client.check_live_by_api = Mock(side_effect=[
        {"method": "api", "error": "unavailable"},
        {"method": "api", "web_rid": "102", "is_live": True, "determined": True},
        {"method": "api", "is_live": False, "determined": True},
    ])
    try:
        assert client.check_live(sec_uid="test")["indeterminate"]
        assert RoomCache(path).lookup("test") == "101"
        result = client.check_live(sec_uid="test")
        assert result["is_live"] and result["discard_web_rid"]
        assert not RoomCache(path).lookup("test")
        assert not client.check_live(sec_uid="test")["is_live"]
        assert RoomCache(path).lookup("test") == "102"
        client.check_live_by_room_page.assert_called_with("102", expected_sec_uid="test")
    finally:
        client.close()


def test_late_wrong_owner_evidence_cannot_evict_newer_verified_room(tmp_path):
    path = tmp_path / "rooms.json"
    cache = RoomCache(path)
    cache.remember("alice", "101")
    cache.remember("alice", "102")
    cache.forget("alice", "101")
    assert RoomCache(path).lookup("alice") == "102"
    cache.forget("alice", "102")
    assert not RoomCache(path).lookup("alice")
