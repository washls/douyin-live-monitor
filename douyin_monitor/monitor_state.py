"""Per-streamer state and notification eligibility, independent of transport and UI."""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger("douyin_monitor")


class MonitorState:
    """Tracks the monitoring state to avoid duplicate notifications.

    Notification behavior:
      - First detection of going live → push immediately.
      - While still live → push every N seconds (repeat_notify_interval),
        up to max_repeat_notifications times.
      - New stream (different room_id) → reset and treat as new "went_live".
    """

    UNKNOWN = "unknown"
    OFFLINE = "offline"
    LIVE = "live"

    def __init__(self, clock: Optional[Callable[[], float]] = None):
        self._clock = clock or (lambda: time.time())
        self.status = self.UNKNOWN
        self.last_live_start: Optional[float] = None
        self.last_status_change: float = self._clock()
        self.streamer_nickname: str = ""
        self.stream_room_id: str = ""
        self.stream_session_id: str = ""
        self.stream_live_url: str = ""
        self.stream_title: str = ""
        self.notification_sent: bool = False
        # Repeat notification tracking (while still live)
        self.repeat_notify_count: int = 0
        self.last_repeat_notify_time: float = 0.0
        self.max_repeat_notifications: int = 3
        self.repeat_notify_interval: int = 600  # 10 minutes in seconds
        # Daily intimacy reminder tracking
        self._daily_reminder_minutes_sent: set = set()  # e.g. {57, 58, 59}
        self._daily_reminder_date: str = ""  # track date to reset on new day

    def transition(self, is_live: bool, info: Dict[str, Any]) -> str:
        """
        Update state based on current live status.
        Returns 'went_live', 'went_offline', 'still_live', or 'no_change'.
        """
        nickname = info.get("nickname", self.streamer_nickname)
        room_id = info.get("room_id", "")
        title = info.get("title", "")
        session_id = str(info.get("session_id") or "")
        platform = info.get("platform", "douyin")

        if is_live:
            # Snapshot old room_id BEFORE updating, so we can detect new streams
            old_room_id = self.stream_room_id
            old_session_id = self.stream_session_id

            if nickname:
                self.streamer_nickname = nickname
            if room_id:
                self.stream_room_id = room_id
            if title:
                self.stream_title = title
            if session_id:
                self.stream_session_id = session_id
            if info.get("live_url"):
                self.stream_live_url = info["live_url"]

            if self.status == self.LIVE:
                # Still live — but reset if stream changed (new room = new stream)
                new_session = bool(session_id and old_session_id and session_id != old_session_id)
                new_room = bool(platform == "douyin" and room_id and old_room_id and room_id != old_room_id)
                if new_session or new_room:
                    logger.info("检测到新直播间 (可能是新一轮直播)")
                    self.notification_sent = False
                    self.repeat_notify_count = 0
                    self.last_repeat_notify_time = 0.0
                    self.last_live_start = self._clock()
                    self.last_status_change = self._clock()
                    return "went_live"

                # Still live, same room — check for repeat notification
                return "still_live"

            # Transition: OFFLINE/UNKNOWN -> LIVE
            logger.info(f"状态变更: {self.status} -> LIVE")
            self.status = self.LIVE
            self.last_live_start = self._clock()
            self.last_status_change = self._clock()
            self.notification_sent = False
            self.repeat_notify_count = 0
            self.last_repeat_notify_time = 0.0
            self.stream_session_id = session_id
            self.stream_live_url = str(info.get("live_url") or "")
            return "went_live"

        else:
            if self.status != self.LIVE:
                # Still offline
                if self.status == self.UNKNOWN:
                    self.status = self.OFFLINE
                # Update nickname cache
                if nickname:
                    self.streamer_nickname = nickname
                return "no_change"

            # Transition: LIVE -> OFFLINE
            duration = self._format_duration()
            logger.info(
                f"状态变更: LIVE -> OFFLINE (直播时长: {duration})"
            )
            self.status = self.OFFLINE
            self.stream_session_id = ""
            self.stream_room_id = ""
            self.stream_title = ""
            # Keep the watch link until the stream-end notification has been sent.
            self.last_status_change = self._clock()
            return "went_offline"

    def _format_duration(self) -> str:
        """Format the current live duration as a human-readable string."""
        if not self.last_live_start:
            return ""
        secs = int(self._clock() - self.last_live_start)
        hours, remainder = divmod(secs, 3600)
        mins, secs = divmod(remainder, 60)
        parts = []
        if hours:
            parts.append(f"{hours}小时")
        if mins:
            parts.append(f"{mins}分钟")
        parts.append(f"{secs}秒")
        return "".join(parts)

    def should_notify_first_live(self) -> bool:
        """Check if we should send the FIRST live notification.

        Always sends on first detection; no cooldown.
        """
        return not self.notification_sent

    def mark_first_notification_sent(self) -> None:
        """Commit the first-live attempt so the event is never replayed."""
        self.notification_sent = True
        self.last_repeat_notify_time = self._clock()

    def should_notify_repeat(self) -> bool:
        """Check if we should send a REPEAT notification while still live.

        Returns True every `repeat_notify_interval` seconds,
        up to `max_repeat_notifications` times.
        """
        if self.status != self.LIVE or not self.notification_sent:
            return False
        if self.repeat_notify_count >= self.max_repeat_notifications:
            return False
        if self._clock() - self.last_repeat_notify_time < self.repeat_notify_interval:
            return False
        self.repeat_notify_count += 1
        self.last_repeat_notify_time = self._clock()
        logger.info(
            f"重复推送 ({self.repeat_notify_count}/"
            f"{self.max_repeat_notifications})"
        )
        return True

    def get_summary(self) -> str:
        """Get a human-readable status summary."""
        status_icons = {
            self.UNKNOWN: "[?]",
            self.OFFLINE: "[O]",
            self.LIVE: "[LIVE]",
        }
        icon = status_icons.get(self.status, "[?]")
        nickname = self.streamer_nickname or "未知博主"
        return f"{icon} [{self.status.upper()}] {nickname}"
