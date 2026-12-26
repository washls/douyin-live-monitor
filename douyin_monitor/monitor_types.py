"""Immutable public state and event types for monitoring interfaces."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping


class StreamerStatus(str, Enum):
    PENDING = "pending"
    RETRYING = "retrying"
    UNKNOWN = "unknown"
    LIVE = "live"
    OFFLINE = "offline"
    CONFIRMING = "confirming"
    ERROR = "error"
    STOPPED = "stopped"


class MonitorEventType(str, Enum):
    PREPARED = "prepared"
    PREPARE_ERROR = "prepare_error"
    RETRYING = "retrying"
    NOTIFICATION = "notification"
    STATUS = "status"
    ERROR = "error"
    SUSPENDED = "suspended"
    STOPPED = "stopped"
    STREAMER_STOPPED = "streamer_stopped"
    LOG = "log"


@dataclass(frozen=True)
class WorkerPreparation:
    sec_uid: str = ""
    nickname: str = ""
    status: StreamerStatus = StreamerStatus.UNKNOWN
    platform: str = "douyin"
    target_id: str = ""
    url: str = ""
    cooldown: float = 0.0

    @property
    def identity(self) -> tuple[str, str]:
        return self.platform, self.target_id or self.sec_uid


@dataclass(frozen=True)
class StreamerSnapshot:
    id: str
    url: str
    label: str
    nickname: str
    status: StreamerStatus
    method: str
    room_id: str
    title: str
    last_check: str
    last_error: str
    check_count: int
    consecutive_errors: int
    consecutive_unknowns: int
    suspended: bool
    stopped_by_user: bool
    next_retry: str = ""
    notification_status: str = ""
    platform: str = "douyin"
    live_url: str = ""
    session_id: str = ""
    error_kind: str = ""
    source_health: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        return data

    def __getitem__(self, key: str) -> Any:
        value = getattr(self, key)
        return value.value if isinstance(value, Enum) else value

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except AttributeError:
            return default


@dataclass(frozen=True)
class MonitorEvent:
    type: MonitorEventType
    streamer_id: str = ""
    data: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    @classmethod
    def create(
        cls, event_type: str, streamer_id: str = "", **data: Any
    ) -> "MonitorEvent":
        return cls(
            type=MonitorEventType(event_type),
            streamer_id=str(streamer_id),
            data=MappingProxyType(dict(data)),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            **dict(self.data),
            "type": self.type.value,
            "streamer_id": self.streamer_id,
        }

    def __getitem__(self, key: str) -> Any:
        if key == "type":
            return self.type.value
        if key == "streamer_id":
            return self.streamer_id
        return self.data[key]

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default
