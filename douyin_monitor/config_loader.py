"""Read a revisioned configuration and migrate legacy records at most once."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Mapping

from . import runtime
from .streamer_config import (
    ConfigSnapshot, ensure_private_config_permissions, migrate_legacy_streamer,
    normalize_app_config, normalize_streamers, save_config_atomic,
)

logger = logging.getLogger(__name__)


def load_monitor_state(state_file: Path = runtime.STATE_FILE) -> Dict[str, Any]:
    """Load the previously monitored streamer info from state file."""
    if state_file.exists():
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                state = json.load(f)
            if isinstance(state, dict):
                return state
            logger.warning("旧版状态格式无效，已跳过迁移")
        except (OSError, ValueError):
            logger.warning("状态文件损坏，将重新创建")
    return {}


def save_monitor_state(target_url: str, nickname: str = "", *, state_file: Path = runtime.STATE_FILE) -> None:
    """Save the current monitored streamer info to state file."""
    state = {
        "target_url": target_url,
        "nickname": nickname,
        "last_monitored_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        with open(state_file, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        logger.debug(f"监控状态已保存: {state_file}")
    except OSError as e:
        logger.warning(f"保存状态文件失败: {e}")


def load_streamer_entries(
    config_path: Path,
    config: dict[str, Any],
    legacy_state: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Normalize configured streamers and migrate the legacy target once."""
    legacy_schema = "streamers" not in config
    normalized_config = normalize_app_config(config)
    config_changed = normalized_config != config
    config.clear()
    config.update(normalized_config)
    entries, changed = normalize_streamers(config)
    changed = changed or config_changed
    migrated = False
    if legacy_schema and legacy_state.get("target_url"):
        try:
            migrated = migrate_legacy_streamer(config, legacy_state)
            entries, normalized = normalize_streamers(config)
            changed = changed or migrated or normalized
        except ValueError as exc:
            logger.warning("旧版主播记录无效，已跳过迁移: %s", exc)
    if changed:
        save_config_atomic(config_path, config)
    if migrated:
        logger.info("已将上次监控的主播迁移到多主播配置")
    return entries


def load_config(
    config_path: Path, *, persist_migration: bool = True,
    default_config: Path = runtime.DEFAULT_CONFIG,
    read_legacy: Callable[[], Mapping[str, Any]] = load_monitor_state,
) -> ConfigSnapshot:
    """Load configuration from JSON file. Create default if not exists."""
    try:
        original = config_path.read_bytes()
    except FileNotFoundError:
        original = None
    raw = json.loads(original.decode("utf-8")) if original is not None else {}
    if not persist_migration:
        return ConfigSnapshot(normalize_app_config(raw), original)
    if isinstance(raw, dict) and "streamers" not in raw and config_path.resolve() == default_config.resolve():
        # Only the old default config owns monitor_state.json. Persist the list
        # (even an empty one) in the same transaction as all other migrations.
        config = ConfigSnapshot(raw, original)
        load_streamer_entries(config_path, config, read_legacy())
        return config
    normalized = ConfigSnapshot(normalize_app_config(raw), original)
    if normalized != raw:
        save_config_atomic(config_path, normalized)
    else:
        ensure_private_config_permissions(config_path)
    return normalized


def _default_config() -> Dict[str, Any]:
    """Return default configuration values."""
    return {
        "channels": [],
        "push_mode": "all",
        "selected_channel_ids": [],
        "check_interval": 30,
        "notify_on_stream_end": True,
        "repeat_notify_interval": 600,
        "max_repeat_notifications": 3,
        "startup_notify": False,
        "enable_daily_intimacy_reminder": True,
        "max_concurrent_checks": 2,
        "close_action": "exit",
        "streamers": [],
    }
