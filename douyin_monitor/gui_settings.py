"""Build settings snapshots without mutating active configuration or Tk state."""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Dict, Mapping

from .notifier import ServerChanNotifier
from .push_config import normalize_push_config
from .streamer_config import normalize_app_config


def validate_gui_settings(values: Mapping[str, Any]) -> Dict[str, Any]:
    """Validate and normalize settings collected from form controls."""
    validated = normalize_app_config(values)
    normalized = {
        key: validated[key]
        for key in (
            "check_interval",
            "repeat_notify_interval",
            "max_repeat_notifications",
            "max_concurrent_checks",
        )
    }

    push_url = str(values.get("push_url", "") or "").strip()
    if push_url:
        ServerChanNotifier._parse_push_url(push_url)
    normalized["push_url"] = push_url
    normalized["sendkey"] = "" if push_url else str(values.get("sendkey", "") or "")
    normalized["push_uid"] = "" if push_url else str(values.get("push_uid", "") or "")
    for key in (
        "notify_on_stream_end",
        "startup_notify",
        "enable_daily_intimacy_reminder",
    ):
        normalized[key] = validated[key]
    normalized["close_action"] = validated["close_action"]
    return normalized


def settings_snapshot(
    current: Dict[str, Any], *, settings=None, push=None, include_window=False,
) -> Dict[str, Any]:
    """Keep the revision from the last read until the one atomic write."""
    candidate = deepcopy(current)
    if settings is not None:
        values = dict(settings)
        if not include_window:
            values["close_action"] = current.get("close_action", "exit")
        validated = validate_gui_settings(values)
        for legacy in ("push_url", "sendkey", "push_uid"):
            validated.pop(legacy, None)
        candidate.update(validated)
    if push is not None:
        candidate.update(normalize_push_config(push))
    return candidate
