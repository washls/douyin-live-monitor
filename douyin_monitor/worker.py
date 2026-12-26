"""Detect and deduplicate notifications for one streamer."""

from __future__ import annotations

from datetime import datetime
from time import perf_counter
import logging
import threading
from typing import Any, Callable, Dict, Optional

from .douyin_client import DouyinAccess, DouyinClient
from .douyin_evidence import profile_identity
from .room_cache import RoomCache
from .monitor_errors import ProfileLinkError
from .monitor_service import LiveStatusUnknownError, MonitorCheckCancelled, MonitorService
from .monitor_state import MonitorState
from .monitor_types import StreamerStatus, WorkerPreparation
from .notifier import MultiChannelNotifier, ServerChanNotifier, create_notifier, fallback_to_profile, messages
from .platform_clients import DouyinAdapter, create_platform_client, infer_platform
from .push_types import PushMessage
from .runtime import safe_print as _safe_print
from .streamer_config import validate_streamer_url

logger = logging.getLogger("douyin_monitor")


class MonitorConfigurationError(ValueError):
    """The supplied configuration cannot create a monitor worker."""


class DouyinLiveMonitor:
    """Main monitor that orchestrates detection and notification."""

    def __init__(
        self,
        config: Dict[str, Any],
        target_url: str = "",
        debug: bool = False,
        daily_reminder_managed_externally: bool = False,
        client: Optional[DouyinClient] = None,
        notifier: Optional[ServerChanNotifier | MultiChannelNotifier] = None,
        clock: Optional[Callable[[], float]] = None,
        platform: str = "",
        quiet: bool = False,
        *,
        access: Optional[DouyinAccess] = None,
        room_cache: Optional[RoomCache] = None,
    ):
        self.quiet = quiet
        self.config = config
        self.target_url = target_url or config.get("target_url", "")
        self.check_interval = config.get("check_interval", 30)
        self.notify_on_end = config.get("notify_on_stream_end", True)
        self.daily_reminder_managed_externally = bool(
            daily_reminder_managed_externally
        )

        if not self.target_url:
            raise MonitorConfigurationError("未设置目标主播链接")
        try:
            self.platform = platform or infer_platform(str(self.target_url))
            self.target_url = validate_streamer_url(str(self.target_url), self.platform)
        except ValueError as exc:
            raise MonitorConfigurationError(str(exc)) from exc

        self.state = MonitorState(clock=clock)
        self._pending_offline = False
        self.poll_timing = None
        self._submit_event = None
        self._update_link = None
        self._watch_revision = 0
        self.state.repeat_notify_interval = config.get(
            "repeat_notify_interval", 600
        )
        self.state.max_repeat_notifications = config.get(
            "max_repeat_notifications", 3
        )
        self.running = True
        self._stop_event = threading.Event()
        self._check_lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._closed = False
        self._uses_platform_adapter = client is None or callable(getattr(type(client), "resolve", None))
        self.client = client if client is not None else create_platform_client(
            self.platform, debug=debug, access=access, room_cache=room_cache,
        )
        try:
            self.notifier = notifier if notifier is not None else create_notifier(config)
        except Exception:
            if client is None:
                self.client.close()
            raise
        if isinstance(self.client, (DouyinAdapter, DouyinClient)):
            self.client.on_room_revoked = self._on_room_revoked
        if isinstance(self.notifier, MultiChannelNotifier):
            previous_cancelled = self.notifier.cancelled
            self.notifier.cancelled = lambda: self._stop_event.is_set() or (
                previous_cancelled is not None and previous_cancelled()
            )

    def _resolve_sec_uid(self) -> Optional[str]:
        """Resolve the target user's sec_uid."""
        try:
            logger.info("正在解析目标用户")
            final_url = self.client.resolve_short_link(self.target_url)
            sec_uid = self.client.extract_sec_uid(final_url)

            if sec_uid:
                logger.debug("已确认主播标识")
                return sec_uid
            else:
                raise ProfileLinkError("无法从主播链接中提取账号，请使用主播主页链接")

        except Exception as e:
            logger.error("解析用户失败 (%s)", type(e).__name__)
            raise

    def prepare(self) -> WorkerPreparation:
        """Resolve the target before scheduled checks begin."""
        with self._check_lock:
            self._raise_if_stopped()
            if getattr(self, "_uses_platform_adapter", False):
                prepared = self.client.resolve(self.target_url)
                self._raise_if_stopped()
                self.state.streamer_nickname = str(prepared.get("nickname") or "")
                self.target_url = str(prepared.get("url") or self.target_url)
                return WorkerPreparation(
                    platform=self.platform,
                    target_id=str(prepared.get("target_id") or ""),
                    sec_uid=str(prepared.get("target_id") or "") if self.platform == "douyin" else "",
                    nickname=self.state.streamer_nickname,
                    url=self.target_url,
                    cooldown=prepared.get("cooldown", 0.0),
                    status=StreamerStatus(self.state.status),
                )
            sec_uid = self._resolve_sec_uid() or ""
            self._raise_if_stopped()
            return WorkerPreparation(
                sec_uid=sec_uid,
                nickname=self.state.streamer_nickname,
                status=StreamerStatus(self.state.status),
            )

    def _print_status(self, line: str) -> None:
        if not getattr(self, "quiet", False):
            _safe_print(line)

    def bind_notifications(self, submit: Callable, update_link: Optional[Callable] = None) -> None:
        """A service can take ownership of submission and eventual reporting."""
        self._submit_event = submit
        self._update_link = update_link

    def _on_room_revoked(self, sec_uid: str) -> None:
        if sec_uid == profile_identity(self.target_url):
            self._replace_watch_url(f"https://www.douyin.com/user/{sec_uid}")

    def _replace_watch_url(self, replacement: str) -> None:
        if self.state.stream_live_url == replacement:
            return
        self._watch_revision = getattr(self, "_watch_revision", 0) + 1
        self.state.stream_live_url = replacement
        if getattr(self, "_update_link", None) is not None:
            self._update_link(replacement)

    def watch_guard(self, message: PushMessage):
        """Recheck a queued direct link even if it was revoked and later reused."""
        if self.platform != "douyin" or not message.live_url.startswith("https://live.douyin.com/"):
            return None
        revision = self._watch_revision
        identity = profile_identity(self.target_url)
        profile = f"https://www.douyin.com/user/{identity}" if identity else ""

        def refresh():
            if self._watch_revision != revision or self.state.stream_live_url != message.live_url:
                return fallback_to_profile(message, profile)
            return message

        return refresh

    def _notify(self, method: str, **fields):
        submit = getattr(self, "_submit_event", None)
        if submit is None:
            return getattr(self.notifier, method)(**fields)
        confirmed_at = perf_counter()
        message = getattr(messages, method)(**fields)
        submit(message, confirmed_at=confirmed_at, refresh=self.watch_guard(message))
        return None

    def _handle_live_detected(self, info: Dict[str, Any]) -> None:
        """Handle when streamer goes live (first detection)."""
        if not self.state.should_notify_first_live():
            return

        nickname = info.get("nickname") or self.state.streamer_nickname
        room_id = info.get("room_id", "")
        title = info.get("title", "")

        success = self._notify("send_live_notification",
            nickname=nickname,
            room_id=room_id,
            title=title,
            platform=getattr(self, "platform", "douyin"),
            live_url=info.get("live_url", ""),
        )
        self.state.mark_first_notification_sent()
        line = f"🔴 {nickname} 开播! 房间 {room_id}"
        if title:
            line += f"  {title[:30]}"
        self._print_status(line)
        logger.info(f"[LIVE] 检测到开播! 博主: {nickname}, 房间: {room_id}")

        if getattr(self, "_submit_event", None) is not None:
            return
        if isinstance(self.notifier, MultiChannelNotifier):
            logger.info("开播推送: %s", self.notifier.last_report.summary)
        elif success:
            logger.info("[OK] 开播通知已发送!")
        else:
            logger.error("[FAIL] 开播通知发送失败!")

    def _handle_repeat_notification(self, info: Dict[str, Any]) -> None:
        """Handle periodic repeat notification while streamer is still live."""
        nickname = info.get("nickname") or self.state.streamer_nickname
        room_id = info.get("room_id", "")
        title = info.get("title", "")
        count = self.state.repeat_notify_count
        max_count = self.state.max_repeat_notifications

        logger.info(
            f"[REPEAT] 仍在直播中 ({count}/{max_count}): "
            f"{nickname}, 房间: {room_id}"
        )

        duration_str = self.state._format_duration()

        success = self._notify("send_repeat_live_notification",
            nickname=nickname,
            room_id=room_id,
            title=title,
            repeat_count=count,
            max_repeat=max_count,
            duration=duration_str,
            platform=getattr(self, "platform", "douyin"),
            live_url=info.get("live_url", ""),
        )

        if getattr(self, "_submit_event", None) is not None:
            return
        if isinstance(self.notifier, MultiChannelNotifier):
            logger.info("持续直播推送: %s", self.notifier.last_report.summary)
        elif success:
            logger.info(f"[OK] 重复推送已发送 ({count}/{max_count})!")
        else:
            logger.error("[FAIL] 重复推送发送失败!")

    def _check_daily_intimacy_reminder(self, info: Dict[str, Any]) -> None:
        """Check and send daily intimacy reminder at 23:57, 23:58, 23:59.

        Only sends when the streamer is currently live.
        Each minute slot is sent at most once per day.
        """
        if getattr(self, "platform", "douyin") != "douyin" or not self.config.get("enable_daily_intimacy_reminder", True):
            return
        if self.daily_reminder_managed_externally:
            return

        now = datetime.now()
        hour = now.hour
        minute = now.minute
        today = now.strftime("%Y-%m-%d")

        # Only trigger at 23:57, 23:58, 23:59
        if hour != 23 or minute not in (57, 58, 59):
            return

        # Reset sent-set when date has changed
        if self.state._daily_reminder_date != today:
            self.state._daily_reminder_minutes_sent.clear()
            self.state._daily_reminder_date = today

        # Already sent for this minute slot today
        if minute in self.state._daily_reminder_minutes_sent:
            return

        # Only send when the streamer is currently live
        if self.state.status != self.state.LIVE:
            logger.debug(
                f"[亲密度提醒] 23:{minute} 但主播不在直播中，跳过"
            )
            return

        nickname = info.get("nickname") or self.state.streamer_nickname
        room_id = info.get("room_id", "")
        title = info.get("title", "")

        self._print_status(f"\n⏰ 每日亲密度提醒 (23:{minute}) - {nickname} 仍在直播!")
        logger.info(f"[亲密度提醒] 23:{minute} - {nickname} 亲密度即将刷新")

        success = self.notifier.send_daily_intimacy_reminder(
            nickname=nickname,
            minute=minute,
            room_id=room_id,
            title=title,
            live_url=info.get("live_url", ""),
        )
        self.state._daily_reminder_minutes_sent.add(minute)

        if success:
            logger.info(f"[OK] 亲密度提醒已发送 (23:{minute})!")
        else:
            logger.error(f"[FAIL] 亲密度提醒发送失败 (23:{minute})!")

    def _handle_stream_end(self) -> None:
        """Handle when streamer goes offline."""
        if not self.notify_on_end:
            return

        nickname = self.state.streamer_nickname
        duration = self.state._format_duration()

        self._print_status(f"⚫ {nickname} 已下播 (时长 {duration})")
        logger.info(f"[OFFLINE] 直播结束: {nickname}")

        self._notify("send_stream_end_notification",
            nickname=nickname, duration=duration,
            platform=getattr(self, "platform", "douyin"),
            live_url=self.state.stream_live_url,
        )

    def ready_source_check(self) -> Optional[Callable[[], Dict[str, Any]]]:
        """During a cooldown, only collect completed requests from an active Douyin poll."""
        adapter = self.client
        if not isinstance(adapter, DouyinAdapter) or not isinstance(adapter.client, DouyinClient):
            return None
        poll = adapter.client._continuous
        if not poll or not poll.schedule.interval or not profile_identity(self.target_url):
            return None
        if not any(future.done() for future in poll.pending.values()):
            return None
        return lambda: self.check_continuous(poll.wake, poll.schedule.interval, collect_only=True)

    def check_continuous(self, wake: Callable[[], None], interval: float = 0, *,
                         collect_only: bool = False) -> Dict[str, Any]:
        """Keep browser discovery out of one-shot, preview and diagnostic commands."""
        adapter = self.client
        if not isinstance(adapter, DouyinAdapter) or not isinstance(adapter.client, DouyinClient):
            return self.check_once()
        with self._check_lock:
            self._raise_if_stopped()
            adapter.client.enable_continuous(wake, self._stop_event)
            poll = adapter.client._continuous
            poll.schedule.interval = interval
            poll.schedule.collect_only = collect_only
            poll.mobile.configure(self.config.get("douyin_share_mode", "off"),
                                  self.config.get("douyin_live_category", ""))
            try:
                return self._check_once_locked()
            finally:
                poll.schedule.collect_only = False
                adapter.client.flush_room()
                if interval and poll.schedule.active:
                    verified = bool(poll.schedule.key and poll.schedule.key not in poll.rejected
                                    and adapter.client._resolved_web_room[1] == poll.schedule.key)
                    self.poll_timing = poll.mobile.snapshot(poll.schedule.snapshot(verified))

    def check_once(self) -> Dict[str, Any]:
        """Perform a single live status check."""
        check_lock = getattr(self, "_check_lock", None)
        if check_lock is None:
            return self._check_once_locked()
        with check_lock:
            return self._check_once_locked()

    def _raise_if_stopped(self) -> None:
        stop_event = getattr(self, "_stop_event", None)
        if stop_event is not None and stop_event.is_set():
            raise MonitorCheckCancelled("监控任务已停止")

    def _check_once_locked(self) -> Dict[str, Any]:
        """Run one check inside the per-worker lifecycle boundary."""
        self._raise_if_stopped()
        # Reset before I/O: exceptions and unknowns break consecutive confirmations.
        was_pending = getattr(self, "_pending_offline", False)
        self._pending_offline = False
        if getattr(self, "_uses_platform_adapter", False):
            result = self.client.check(self.target_url)
        else:
            result = self.client.check_live(target_url=self.target_url)
        self._raise_if_stopped()
        if result.get("discard_web_rid"):
            # Revoke the link even when the status must wait for another poll.
            self._replace_watch_url(str(result.get("live_url") or ""))
        if result.get("poll_pending"):
            self._pending_offline = was_pending
            if result.get("verified_web_rid") and self.state.status == MonitorState.LIVE:
                self._replace_watch_url(result["live_url"])
            return result
        if result.get("indeterminate") or not isinstance(result.get("is_live"), bool):
            reason = result.get("error") or "所有检测方法均无法确认状态"
            error = LiveStatusUnknownError(f"直播状态暂时无法确认: {reason}")
            error.error_kind = result.get("error_kind", "unknown")
            error.cooldown = result.get("cooldown", 0)
            if result.get("discard_web_rid"):
                error.replacement_url = self.state.stream_live_url
            raise error

        # Update state
        is_live = result.get("is_live", False)
        if (not is_live and self.state.status == MonitorState.LIVE
                and getattr(self, "platform", "douyin") == "douyin" and not was_pending):
            self._pending_offline = True
            logger.info("检测到疑似下播，下一轮复核")
            return {**result, "pending_offline": True, "status": "confirming", "is_live": None}
        previous_url = self.state.stream_live_url
        transition = self.state.transition(is_live, result)
        if transition == "went_live" or previous_url != self.state.stream_live_url:
            self._watch_revision = getattr(self, "_watch_revision", 0) + 1
        self._raise_if_stopped()

        # Handle transitions
        if transition == "went_live":
            self._handle_live_detected(result)
        elif transition == "still_live":
            # Still live — check if we should send repeat notification
            if self.state.should_notify_repeat():
                self._handle_repeat_notification(result)
        elif transition == "went_offline":
            self._handle_stream_end()

        # Always check daily intimacy reminder (23:57/58/59)
        self._check_daily_intimacy_reminder(result)

        return result

    def run(self) -> None:
        """Delegate the legacy single-worker API to ``MonitorService``."""
        try:
            self._run_managed()
        finally:
            self._host_service = None
            self.stop_and_wait()

    def _run_managed(self) -> None:
        # A borrowed notifier can share its dispatcher with an independent
        # monitor. Keep its synchronous API, including its cancellation hook.
        dispatcher = None
        if isinstance(self.notifier, MultiChannelNotifier) and self.notifier.owns_dispatcher:
            dispatcher = self.notifier.dispatcher
        service = MonitorService(
            [{
                "id": "legacy-single",
                "url": self.target_url,
                "label": self.state.streamer_nickname,
                "enabled": True,
                "platform": getattr(self, "platform", "douyin"),
            }],
            worker_factory=lambda _entry: self,
            check_interval=self.check_interval,
            max_concurrent_checks=1,
            startup_notify=self.config.get("startup_notify", False),
            enable_daily_intimacy_reminder=self.config.get(
                "enable_daily_intimacy_reminder", True
            ),
            service_notifier=self.notifier.clone(),
            push_dispatcher=dispatcher,
            owns_workers=False,
            enable_console_stop=True, quiet=self.quiet,
        )
        self.daily_reminder_managed_externally = True
        self._host_service = service
        if self._stop_event.is_set():
            service.stop()
        service.run()

    def stop(self) -> None:
        """Signal the monitor to stop."""
        self.running = False
        stop_event = getattr(self, "_stop_event", None)
        if stop_event is not None and not stop_event.is_set():
            stop_event.set()
            service = getattr(self, "_host_service", None)
            if service is not None:
                service.stop()

    def stop_and_wait(self) -> None:
        """Stop this worker and wait for its current check to leave side effects."""
        self.stop()
        check_lock = getattr(self, "_check_lock", None)
        if check_lock is not None:
            with check_lock:
                pass
        self.close()

    def close(self) -> None:
        """Release this worker's HTTP resources after in-flight work ends."""
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        try:
            close = getattr(self.client, "close", None)
            if callable(close):
                close()
        finally:
            if isinstance(self.notifier, MultiChannelNotifier) and self.notifier.owns_dispatcher:
                self.notifier.close()
