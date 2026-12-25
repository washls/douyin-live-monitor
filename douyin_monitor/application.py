"""UI-independent application assembly for CLI and desktop frontends."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from .douyin_client import DouyinAccess, DouyinClient
from .platform_clients import DouyinAdapter
from .room_cache import RoomCache
from .monitor_service import EventCallback, MonitorService
from .notifier import PushDispatcher, ServerChanNotifier, create_notifier
from .worker import DouyinLiveMonitor
from .config_loader import load_streamer_entries as load_streamer_entries
from .streamer_config import normalize_app_config


def create_monitor_worker(
    config: Mapping[str, Any],
    entry: Mapping[str, Any],
    *,
    debug: bool = False,
    client: Optional[DouyinClient] = None,
    notifier: Optional[ServerChanNotifier] = None,
    clock: Optional[Callable[[], float]] = None,
    quiet: bool = False,
):
    """Create one notification-state worker without importing a UI module."""
    return DouyinLiveMonitor(
        dict(config),
        target_url=str(entry["url"]),
        debug=debug,
        daily_reminder_managed_externally=True,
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
    service = None

    def report(streamer_id, delivery):
        if service is not None:
            service.record_delivery(streamer_id, delivery)

    def worker_factory(entry: Mapping[str, Any]):
        worker = create_monitor_worker(
            normalized,
            entry,
            debug=debug,
            quiet=quiet,
            notifier=create_notifier(
                normalized, dispatcher=dispatcher,
                on_report=lambda delivery: report(str(entry["id"]), delivery),
            ),
        )
        if isinstance(worker.client, DouyinAdapter):
            worker.client.client.room_cache = room_cache
            worker.client.client.access = access
        worker.notifier.cancelled = lambda: worker._stop_event.is_set() or (
            service is not None and service._stop_event.is_set()
        )
        worker.notifier.streamer_id = str(entry["id"])
        return worker

    try:
        service = MonitorService(
            entries,
            worker_factory=worker_factory,
            check_interval=normalized["check_interval"],
            max_concurrent_checks=normalized["max_concurrent_checks"],
            startup_notify=normalized["startup_notify"],
            on_event=on_event,
            enable_daily_intimacy_reminder=normalized["enable_daily_intimacy_reminder"],
            service_notifier=create_notifier(
                normalized, dispatcher=dispatcher,
                on_report=lambda delivery: report("", delivery),
                cancelled=lambda: service is not None and service._stop_event.is_set(),
            ),
            enable_console_stop=enable_console_stop,
            push_dispatcher=dispatcher,
            quiet=quiet,
        )
    except Exception:
        dispatcher.close()
        raise
    return service
