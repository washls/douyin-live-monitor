"""Immutable notification data shared by formatting, dispatch and reporting."""

from __future__ import annotations

from dataclasses import dataclass, field
from uuid import uuid4


@dataclass(frozen=True)
class PushMessage:
    event_type: str
    title: str
    markdown: str = ""
    text: str = ""
    live_url: str = ""
    streamer_id: str = ""
    event_id: str = field(default_factory=lambda: uuid4().hex)
    tags: str = ""
    short: str = ""
    confirmed_at: float = 0.0


@dataclass(frozen=True)
class ChannelResult:
    channel_id: str
    name: str
    type: str
    status: str
    http_status: int | None = None
    error_code: str = ""
    elapsed_ms: int = 0
    started_at: float = 0.0
    finished_at: float = 0.0


@dataclass(frozen=True)
class DeliveryReport:
    event_id: str
    results: tuple[ChannelResult, ...] = ()
    run_id: str = ""
    streamer_id: str = ""
    sequence: int = 0
    event_type: str = ""
    confirmed_at: float = 0.0
    queued_at: float = 0.0

    def __post_init__(self):
        object.__setattr__(self, "results", tuple(self.results))

    @property
    def accepted_count(self) -> int:
        return sum(item.status == "accepted" for item in self.results)

    @property
    def unknown_count(self) -> int:
        return sum(item.status == "unknown" for item in self.results)

    @property
    def delivery_unknown(self) -> bool:
        return self.unknown_count > 0

    @property
    def all_accepted(self) -> bool:
        return bool(self.results) and self.accepted_count == len(self.results)

    @property
    def summary(self) -> str:
        if not self.results:
            return "未选择推送渠道，本次不推送"
        rejected = sum(item.status == "rejected" for item in self.results)
        cancelled = sum(item.status == "cancelled" for item in self.results)
        summary = (f"已受理 {self.accepted_count}/{len(self.results)}，"
                   f"失败 {rejected}，结果未知 {self.unknown_count}，取消 {cancelled}")
        issues = {item.error_code for item in self.results}
        if "missing_uid" in issues:
            summary += "。请补齐旧版 Server酱 UID"
        if "duplicate_destination" in issues:
            summary += "。已跳过重复推送地址，请修改渠道设置"
        if "queue_full" in issues:
            count = sum(item.error_code == "queue_full" for item in self.results)
            summary += f"。队列已满，{count} 个目标未提交"
        if "expired" in issues:
            summary += "。提醒已过期，未提交"
        if "stopped" in issues:
            summary += "。已停止，剩余目标未提交"
        if "check_failed" in issues:
            summary += "。发送前复核失败，未提交"
        return summary
