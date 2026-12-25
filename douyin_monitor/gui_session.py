"""Thread boundaries for a desktop monitoring session. No Tk imports."""

from __future__ import annotations

import threading
from typing import Callable

from .monitor_service import MonitorService
from .monitor_types import MonitorEvent


def session_events(emit: Callable, token: object) -> Callable:
    """Bind the originating session now, before callbacks can outlive it."""
    def enqueue(event) -> None:
        data = event.as_dict() if isinstance(event, MonitorEvent) else dict(event)
        emit({**data, "_session_token": token})

    return enqueue


def service_thread(service: MonitorService, emit: Callable) -> threading.Thread:
    def run() -> None:
        try:
            success = service.run()
        except Exception as exc:
            emit({"type": "fatal_error", "error": str(exc)})
        else:
            emit({"type": "service_finished", "success": success})

    return threading.Thread(target=run, name="monitor-gui-service", daemon=True)


def stop_selected(service: MonitorService, streamer_id: str, emit: Callable) -> None:
    def stop() -> None:
        if not service.stop_streamer(streamer_id):
            emit({"type": "streamer_stop_failed", "streamer_id": streamer_id})

    threading.Thread(target=stop, name=f"monitor-stop-{streamer_id}", daemon=True).start()
