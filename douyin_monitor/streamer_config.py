"""Persistent multi-streamer configuration helpers."""

from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import json
import os
import re
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Tuple

from .douyin_share import CATEGORY as DOUYIN_CATEGORY
from .platform_clients import infer_platform, validate_platform_url
from .push_config import normalize_push_config


STREAMERS_KEY = "streamers"
DEFAULT_MAX_CONCURRENT_CHECKS = 2
MAX_STREAMERS = 100
MAX_URL_LENGTH = 2048
MAX_LABEL_LENGTH = 80
STREAMER_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_IS_POSIX = os.name == "posix"
NUMERIC_CONFIG_FIELDS = {
    "check_interval": (30, 1, 86400, "检测间隔"),
    "repeat_notify_interval": (600, 1, 86400, "重复提醒间隔"),
    "max_repeat_notifications": (3, 0, 100, "最多重复提醒"),
    "max_concurrent_checks": (2, 1, 8, "并发检测数"),
}
BOOLEAN_CONFIG_FIELDS = {
    "notify_on_stream_end": True,
    "startup_notify": False,
    "enable_daily_intimacy_reminder": True,
}
CLOSE_ACTIONS = {"exit", "hide_to_tray"}
DEFAULT_CLOSE_ACTION = "exit"
DOUYIN_SHARE_MODES = ("off", "observe", "recover")


def validate_streamer_url(url: str, platform: str | None = None) -> str:
    """Validate a supported public streamer link without making requests."""
    value = (url or "").strip()
    if not value:
        raise ValueError("主播链接不能为空")
    if len(value) > MAX_URL_LENGTH:
        raise ValueError(f"主播链接不能超过 {MAX_URL_LENGTH} 个字符")
    return validate_platform_url(value, platform=platform)


def validate_douyin_live_category(url: str, platform: str = "douyin") -> str:
    """Allow only public Douyin category links, without credentials or tracking parameters."""
    if platform != "douyin":
        raise ValueError("douyin_live_category 仅支持抖音主播")
    if not isinstance(url, str) or not DOUYIN_CATEGORY.fullmatch(url):
        raise ValueError("douyin_live_category 必须是抖音直播分类直链，例如 https://live.douyin.com/category/1_2")
    return url


def validate_douyin_share_mode(mode: str, platform: str = "douyin") -> str:
    """Only an explicit, per-account choice may activate mobile observations."""
    if platform != "douyin":
        raise ValueError("douyin_share_mode 仅支持抖音主播")
    if not isinstance(mode, str) or mode not in DOUYIN_SHARE_MODES:
        raise ValueError("douyin_share_mode 必须是 off、observe 或 recover")
    return mode


def _set_share_mode(entry: Dict[str, Any], mode: str, platform: str) -> None:
    if validate_douyin_share_mode(mode, platform) == "off":
        entry.pop("douyin_share_mode", None)
    else:
        entry["douyin_share_mode"] = mode


def normalize_app_config(mapping: Mapping[str, Any]) -> Dict[str, Any]:
    """Return a validated application config with normalized scalar values."""
    if not isinstance(mapping, Mapping):
        raise ValueError("配置根节点必须是对象")
    config = dict(mapping)
    for key, (default, minimum, maximum, label) in NUMERIC_CONFIG_FIELDS.items():
        raw = config.get(key, default)
        if isinstance(raw, bool):
            raise ValueError(f"{label}必须是整数")
        try:
            value = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{label}必须是整数") from exc
        if str(raw).strip() != str(value) and not isinstance(raw, int):
            raise ValueError(f"{label}必须是整数")
        if not minimum <= value <= maximum:
            raise ValueError(f"{label}必须在 {minimum} 到 {maximum} 之间")
        config[key] = value
    for key, default in BOOLEAN_CONFIG_FIELDS.items():
        value = config.get(key, default)
        if not isinstance(value, bool):
            raise ValueError(f"{key} 必须是布尔值")
        config[key] = value
    close_action = config.get("close_action", DEFAULT_CLOSE_ACTION)
    if not isinstance(close_action, str) or close_action not in CLOSE_ACTIONS:
        raise ValueError("close_action 必须是 exit 或 hide_to_tray")
    config["close_action"] = close_action
    config.update(normalize_push_config(config, allow_conflicts=True))
    for key in ("push_url", "sendkey", "push_uid"):
        config.pop(key, None)
    normalize_streamers(config)
    return config


def make_streamer(url: str, label: str = "") -> Dict[str, Any]:
    """Create one persistent streamer entry with a stable local ID."""
    clean_label = (label or "").strip()
    if len(clean_label) > MAX_LABEL_LENGTH:
        raise ValueError(f"主播名称不能超过 {MAX_LABEL_LENGTH} 个字符")
    return {
        "id": uuid.uuid4().hex[:12],
        "url": validate_streamer_url(url),
        "platform": infer_platform(url),
        "label": clean_label,
        "enabled": True,
    }


def normalize_streamers(config: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], bool]:
    """Validate streamer entries and add missing v1.2 fields in memory."""
    for key in ("douyin_live_category", "douyin_share_mode"):
        if key in config:
            raise ValueError(f"{key} 只能配置在 streamers 中的单个抖音主播条目内")
    raw_entries = config.get(STREAMERS_KEY, [])
    if raw_entries is None:
        raw_entries = []
    if not isinstance(raw_entries, list):
        raise ValueError("配置项 streamers 必须是列表")
    if len(raw_entries) > MAX_STREAMERS:
        raise ValueError(f"主播数量不能超过 {MAX_STREAMERS} 个")

    normalized: List[Dict[str, Any]] = []
    ids = set()
    urls = set()
    changed = STREAMERS_KEY not in config

    for index, raw in enumerate(raw_entries, start=1):
        if isinstance(raw, str):
            entry = make_streamer(raw)
            changed = True
        elif isinstance(raw, Mapping):
            # Entries from earlier versions describe Douyin targets.
            platform = raw.get("platform", "douyin")
            if not isinstance(platform, str):
                raise ValueError(f"第 {index} 个主播的平台必须是字符串")
            url = validate_streamer_url(str(raw.get("url", "")), platform)
            if "douyin_live_category" in raw:
                validate_douyin_live_category(raw["douyin_live_category"], platform)
            streamer_id = str(raw.get("id", "")).strip()
            if not streamer_id:
                streamer_id = uuid.uuid4().hex[:12]
                changed = True
            elif not STREAMER_ID_PATTERN.fullmatch(streamer_id):
                raise ValueError(f"第 {index} 个主播的 ID 格式无效")
            enabled = raw.get("enabled", True)
            if not isinstance(enabled, bool):
                raise ValueError(f"第 {index} 个主播的 enabled 必须是布尔值")
            label = str(raw.get("label") or "").strip()
            if len(label) > MAX_LABEL_LENGTH:
                raise ValueError(
                    f"第 {index} 个主播名称不能超过 {MAX_LABEL_LENGTH} 个字符"
                )
            entry = dict(raw)
            if "douyin_share_mode" in raw:
                _set_share_mode(entry, raw["douyin_share_mode"], platform)
            entry.update(
                {
                    "id": streamer_id,
                    "url": url,
                    "platform": platform,
                    "label": label,
                    "enabled": enabled,
                }
            )
            if dict(raw) != entry:
                changed = True
        else:
            raise ValueError(f"第 {index} 个主播配置格式无效")

        if entry["id"] in ids:
            raise ValueError(f"主播 ID 重复: {entry['id']}")
        if entry["url"] in urls:
            raise ValueError(f"主播链接重复: {entry['url']}")
        ids.add(entry["id"])
        urls.add(entry["url"])
        normalized.append(entry)

    config[STREAMERS_KEY] = normalized
    max_checks = config.get(
        "max_concurrent_checks", DEFAULT_MAX_CONCURRENT_CHECKS
    )
    try:
        max_checks = int(max_checks)
    except (TypeError, ValueError) as exc:
        raise ValueError("max_concurrent_checks 必须是整数") from exc
    if max_checks < 1 or max_checks > 8:
        raise ValueError("max_concurrent_checks 必须在 1 到 8 之间")
    if config.get("max_concurrent_checks") != max_checks:
        changed = True
    config["max_concurrent_checks"] = max_checks
    return normalized, changed


def migrate_legacy_streamer(
    config: Dict[str, Any], legacy_state: Mapping[str, Any]
) -> bool:
    """Import the old single target without deleting the legacy state."""
    entries, changed = normalize_streamers(config)
    if entries:
        return changed

    legacy_url = str(legacy_state.get("target_url", "")).strip()
    if not legacy_url:
        return changed

    label = str(legacy_state.get("nickname", "")).strip()
    entries.append(make_streamer(legacy_url, label=label))
    config[STREAMERS_KEY] = entries
    return True


def _backup_config_bytes(backup: Path, original: bytes) -> None:
    """Install one complete private backup without replacing an earlier one."""
    if backup.exists():
        return
    backup_temp = backup.with_name(f".{backup.name}.{uuid.uuid4().hex}.tmp")
    try:
        descriptor = os.open(backup_temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(original)
            handle.flush()
            os.fsync(handle.fileno())
        ensure_private_config_permissions(backup_temp)
        try:
            os.link(backup_temp, backup)
        except FileExistsError:
            pass
    finally:
        backup_temp.unlink(missing_ok=True)


class ConfigSnapshot(dict):
    """A loaded JSON document with an in-memory revision, never serialized to disk."""

    def __init__(self, values: Mapping[str, Any], source: bytes | None):
        super().__init__(values)
        self.revision = sha256(source).digest() if source is not None else None


@contextmanager
def _config_write_lock(path: Path):
    # Lock a stable sibling. Atomic replacement changes the config file's inode.
    # The OS releases the lock on close (also on crash). Never unlink a live lock.
    with path.with_name(f".{path.name}.lock").open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise OSError("其他程序正在保存配置，请稍后重试") from exc
        yield


def save_config_atomic(config_path: Path, config: Mapping[str, Any]) -> None:
    """Atomically replace a JSON config without leaving partial contents."""
    config_path = Path(config_path)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with _config_write_lock(config_path):
        try:
            original = config_path.read_bytes()
        except FileNotFoundError:
            original = None
        if isinstance(config, ConfigSnapshot):
            revision = sha256(original).digest() if original is not None else None
            if revision != config.revision:
                raise ValueError("配置已被其他程序修改或删除。为保留最新内容，请重新打开程序后再操作。")
        payload = (json.dumps(config, ensure_ascii=False, indent=4) + "\n").encode("utf-8")
        _replace_config(config_path, original, payload, has_channels="channels" in config)
        if isinstance(config, ConfigSnapshot):
            config.revision = sha256(payload).digest()


def _replace_config(
    config_path: Path, original: bytes | None, payload: bytes, *, has_channels: bool
) -> None:
    if original is not None:
        old = json.loads(original.decode("utf-8"))
        old_entries = old.get(STREAMERS_KEY, [])
        if any(isinstance(item, str) or (
            isinstance(item, Mapping) and "platform" not in item
        ) for item in old_entries or []):
            _backup_config_bytes(
                config_path.with_name(f"{config_path.name}.pre-v1.8.0.bak"), original
            )
        if "channels" not in old and has_channels:
            _backup_config_bytes(
                config_path.with_name(f"{config_path.name}.pre-v1.9.0.bak"), original
            )
    temp_path = config_path.with_name(f".{config_path.name}.{uuid.uuid4().hex}.tmp")
    try:
        descriptor = os.open(
            temp_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, config_path)
        ensure_private_config_permissions(config_path)
    finally:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass


def ensure_private_config_permissions(config_path: Path) -> None:
    """Restrict POSIX configuration files while preserving Windows ACLs."""
    if _IS_POSIX:
        os.chmod(Path(config_path), 0o600)


def add_streamer(
    config: Dict[str, Any], url: str, label: str = "", *, douyin_live_category: str | None = None,
    douyin_share_mode: str | None = None,
) -> Dict[str, Any]:
    """Append a unique streamer entry and return it."""
    entries, _ = normalize_streamers(config)
    if len(entries) >= MAX_STREAMERS:
        raise ValueError(f"主播数量不能超过 {MAX_STREAMERS} 个")
    clean_url = validate_streamer_url(url)
    if any(entry["url"] == clean_url for entry in entries):
        raise ValueError("该主播链接已经在监控列表中")
    entry = make_streamer(clean_url, label=label)
    if douyin_live_category is not None:
        entry["douyin_live_category"] = validate_douyin_live_category(douyin_live_category, entry["platform"])
    if douyin_share_mode is not None:
        _set_share_mode(entry, douyin_share_mode, entry["platform"])
    entries.append(entry)
    config[STREAMERS_KEY] = entries
    return entry


def remove_streamer(config: Dict[str, Any], streamer_id: str) -> Dict[str, Any]:
    """Remove one streamer by exact ID and return the removed entry."""
    entries, _ = normalize_streamers(config)
    exact_id = (streamer_id or "").strip()
    for index, entry in enumerate(entries):
        if entry["id"] == exact_id:
            removed = entries.pop(index)
            config[STREAMERS_KEY] = entries
            return removed
    raise ValueError(f"未找到主播 ID: {exact_id}")


def set_streamer_enabled(
    config: Dict[str, Any], streamer_id: str, enabled: bool
) -> Dict[str, Any]:
    """Enable or disable one streamer by exact ID."""
    entries, _ = normalize_streamers(config)
    exact_id = (streamer_id or "").strip()
    for entry in entries:
        if entry["id"] == exact_id:
            entry["enabled"] = bool(enabled)
            return entry
    raise ValueError(f"未找到主播 ID: {exact_id}")


def update_streamer(
    config: Dict[str, Any],
    streamer_id: str,
    url: str,
    label: str = "",
    enabled: bool = True,
    *,
    douyin_live_category: str | None = None,
    douyin_share_mode: str | None = None,
) -> Dict[str, Any]:
    """Preserve omitted Douyin options. An empty category or explicit off clears that option."""
    entries, _ = normalize_streamers(config)
    exact_id = (streamer_id or "").strip()
    clean_url = validate_streamer_url(url)
    clean_label = (label or "").strip()
    if len(clean_label) > MAX_LABEL_LENGTH:
        raise ValueError(f"主播名称不能超过 {MAX_LABEL_LENGTH} 个字符")
    if any(
        entry["id"] != exact_id and entry["url"] == clean_url
        for entry in entries
    ):
        raise ValueError("该主播链接已经在监控列表中")
    for entry in entries:
        if entry["id"] == exact_id:
            platform = infer_platform(clean_url)
            category = entry.get("douyin_live_category") if douyin_live_category is None else douyin_live_category
            if category not in (None, ""):
                validate_douyin_live_category(category, platform)
            if douyin_share_mode is not None:
                _set_share_mode(entry, douyin_share_mode, platform)
            elif platform != "douyin":
                entry.pop("douyin_share_mode", None)
            if category in (None, ""):
                entry.pop("douyin_live_category", None)
            else:
                entry["douyin_live_category"] = category
            entry.update(
                {
                    "url": clean_url,
                    "platform": platform,
                    "label": clean_label,
                    "enabled": bool(enabled),
                }
            )
            return entry
    raise ValueError(f"未找到主播 ID: {exact_id}")


def enabled_streamers(entries: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Return enabled streamer entries as independent dictionaries."""
    return [dict(entry) for entry in entries if bool(entry.get("enabled", True))]
