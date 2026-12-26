"""UI-independent application assembly for CLI and desktop frontends."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from .douyin_client import DouyinAccess, DouyinClient
from .room_cache import RoomCache
from .monitor_service import EventCallback, MonitorService
from .notifier import MultiChannelNotifier, ServerChanNotifier, create_notifier
from .push_channels import PushDispatcher
from .worker import DouyinLiveMonitor
from .config_loader import load_streamer_entries as load_streamer_entries
from .platform_clients import infer_platform
from .streamer_config import normalize_app_config, validate_douyin_live_category, validate_douyin_share_mode


def create_monitor_worker(
    config: Mapping[str, Any],
    entry: Mapping[str, Any],
    *,
    debug: bool = False,
    client: Optional[DouyinClient] = None,
    notifier: Optional[ServerChanNotifier | MultiChannelNotifier] = None,
    clock: Optional[Callable[[], float]] = None,
    quiet: bool = False,
    access: Optional[DouyinAccess] = None,
    room_cache: Optional[RoomCache] = None,
) -> DouyinLiveMonitor:
    """Create one notification-state worker without importing a UI module."""
    worker_config = dict(config)
    for key, validate in (("douyin_live_category", validate_douyin_live_category),
                          ("douyin_share_mode", validate_douyin_share_mode)):
        worker_config.pop(key, None)
        if key in entry:
            platform = entry.get("platform") or infer_platform(str(entry["url"]))
            worker_config[key] = validate(entry[key], platform)
    return DouyinLiveMonitor(
        worker_config,
        target_url=str(entry["url"]),
        debug=debug,
        daily_reminder_managed_externally=True,
        access=access,
        room_cache=room_cache,
        client=client,
        notifier=notifier,
        clock=clock,
        quiet=quiet,
        platform=str(entry.get("platform") or ""),
    )


def create_monitor_service(
    config: Mapping[str, Any],
    entries: list[Mapping[str, Any]],
    *,
    debug: bool = False,
    on_event: Optional[EventCallback] = None,
    enable_console_stop: bool = False,
    config_path: Optional[Path] = None,
    quiet: bool = False,
) -> MonitorService:
    """Assemble clients, notifiers, workers and the shared scheduler."""
    normalized = normalize_app_config(config)
    access = DouyinAccess()
    room_cache = RoomCache(config_path.parent / ".douyin_room_cache.json" if config_path else None)
    dispatcher = PushDispatcher()

    def notifier_for(streamer_id: str) -> MultiChannelNotifier:
        # Callbacks only run once the fully assembled service starts.
        return create_notifier(
            normalized, dispatcher=dispatcher, streamer_id=streamer_id,
            on_report=lambda delivery: service.record_delivery(streamer_id, delivery),
            cancelled=lambda: service.is_cancelled(streamer_id),
        )

    def worker_factory(entry: Mapping[str, Any]):
        return create_monitor_worker(
            normalized, entry, debug=debug, quiet=quiet,
            access=access, room_cache=room_cache,
            notifier=notifier_for(str(entry["id"])),
        )

    try:
        service = MonitorService(
            entries,
            worker_factory=worker_factory,
            check_interval=normalized["check_interval"],
            max_concurrent_checks=normalized["max_concurrent_checks"],
            startup_notify=normalized["startup_notify"],
            on_event=on_event,
            enable_daily_intimacy_reminder=normalized["enable_daily_intimacy_reminder"],
            service_notifier=notifier_for(""),
            enable_console_stop=enable_console_stop,
            push_dispatcher=dispatcher,
            quiet=quiet,
        )
    except Exception:
        dispatcher.close()
        raise
    return service
