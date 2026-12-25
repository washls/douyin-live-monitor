"""Notification formatting and clients for ServerChan Max, SC3 and other channels."""

from dataclasses import replace
import logging
import re
import time
from typing import Any, Dict, Generic, Literal, Mapping, Optional, Sequence, TypeVar, Union
from urllib.parse import urlsplit

from .platform_clients import platform_name
from .push_channels import (
    DeliveryReport, PushDispatcher, PushMessage, ServerChanChannel, create_push_channel, markdown_to_text,
)
from .serverchan import parse_target
from .push_config import channel_issues, selected_channels

logger = logging.getLogger(__name__)

# Deprecated constructor defaults. Transports never replay a POST.
MAX_RETRIES = 3
RETRY_DELAY = 5  # seconds


def _link_label(live_url: str, default: str) -> str:
    """Describe confirmed Douyin profile fallbacks as profile links."""
    try:
        url = urlsplit(live_url)
    except ValueError:
        return default
    if (
        url.scheme == "https"
        and url.hostname in {"douyin.com", "www.douyin.com", "iesdouyin.com", "www.iesdouyin.com"}
        and re.fullmatch(r"/(?:share/)?user/[^/]+/?", url.path)
    ):
        return "主播主页"
    return default


_Output = TypeVar("_Output")


class NotificationFormatter(Generic[_Output]):
    """Format events into immutable messages or deliver them synchronously."""

    def send(self, title: str, desp: str = "", tags: Optional[str] = None,
             short: Optional[str] = None, *, event_type: str = "generic",
             live_url: str = "") -> _Output:
        raise NotImplementedError

    def send_monitor_alert(
        self, nickname: str, reason: str, duration: int, retrying: bool,
        platform: str = "douyin", live_url: str = "",
    ) -> _Output:
        action = "程序将继续自动重试" if retrying else "任务已暂停，请检查后重新开始监控"
        link = f"\n\n[{_link_label(live_url, '主播直播间')}]({live_url})" if live_url else ""
        return self.send(
            event_type="monitor_alert", live_url=live_url,
            title=f"[异常] [{platform_name(platform)}] {nickname} 监控{'异常' if retrying else '已暂停'}",
            desp=f"**平台**: {platform_name(platform)}\n\n**主播**: {nickname}\n\n**原因**: {reason}\n\n"
                 f"**持续时间**: {duration} 秒\n\n{action}{link}",
        )

    def send_monitor_recovery(self, nickname: str, duration: int,
                              platform: str = "douyin", live_url: str = "") -> _Output:
        link = f"\n\n[{_link_label(live_url, '主播直播间')}]({live_url})" if live_url else ""
        return self.send(
            event_type="monitor_recovery", live_url=live_url,
            title=f"[恢复] [{platform_name(platform)}] {nickname} 监控已恢复",
            desp=f"**平台**: {platform_name(platform)}\n\n**主播**: {nickname}\n\n已重新确认直播状态，监控继续运行。\n\n"
                 f"**故障持续时间**: {duration} 秒{link}",
        )

    def send_live_notification(
        self, nickname: str, room_id: str, title: str = "",
        platform: str = "douyin", live_url: str = "",
    ) -> _Output:
        """
        Send a formatted "streamer went live" notification.

        Args:
            nickname: Streamer nickname
            room_id: Live room ID
            title: Live stream title (optional)

        Returns:
            The formatted message or the synchronous delivery result.
        """
        # Build Markdown message
        md_parts = [
            "📺 **开播提醒**",
            "",
            f"- **博主**: {nickname}",
            f"- **平台**: {platform_name(platform)}",
        ]
        if title:
            md_parts.append(f"- **标题**: {title}")
        if room_id:
            md_parts.append(f"- **房间ID**: `{room_id}`")
        if live_url:
            md_parts.append(f"- **链接**: [{_link_label(live_url, '点击观看')}]({live_url})")

        md_parts.extend([
            "",
            f"⏰ 检测时间: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        ])

        desp = "\n".join(md_parts)

        notify_title = f"🔴 [{platform_name(platform)}] {nickname} 正在直播!"
        if title:
            notify_title += f" - {title[:30]}"

        return self.send(
            event_type="live", live_url=live_url,
            title=notify_title,
            desp=desp,
            tags=f"{platform_name(platform)}直播|开播提醒",
            short=f"{nickname} 开播了",
        )

    def send_stream_end_notification(
        self, nickname: str, duration: str = "",
        platform: str = "douyin", live_url: str = "",
    ) -> _Output:
        """
        Send a "stream ended" notification.

        Args:
            nickname: Streamer nickname
            duration: Stream duration (optional)

        Returns:
            The formatted message or the synchronous delivery result.
        """
        md_parts = [
            "⏹️ **下播提醒**",
            "",
            f"- **博主**: {nickname}",
            f"- **平台**: {platform_name(platform)}",
            f"- **时间**: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        ]
        if duration:
            md_parts.append(f"- **直播时长**: {duration}")
        if live_url:
            md_parts.append(f"- **链接**: [{_link_label(live_url, '主播直播间')}]({live_url})")

        desp = "\n".join(md_parts)

        return self.send(
            event_type="stream_end", live_url=live_url,
            title=f"⏹️ [{platform_name(platform)}] {nickname} 已下播",
            desp=desp,
            tags=f"{platform_name(platform)}直播|下播提醒",
            short=f"{nickname} 已下播",
        )

    def send_repeat_live_notification(
        self,
        nickname: str,
        room_id: str = "",
        title: str = "",
        repeat_count: int = 1,
        max_repeat: int = 3,
        duration: str = "",
        platform: str = "douyin", live_url: str = "",
    ) -> _Output:
        """
        Send a periodic "still live" reminder notification.

        Args:
            nickname: Streamer nickname
            room_id: Live room ID
            title: Live stream title
            repeat_count: Current repeat number (1-based)
            max_repeat: Maximum repeat notifications
            duration: How long they've been live

        Returns:
            The formatted message or the synchronous delivery result.
        """
        md_parts = [
            f"🔴 **仍在直播提醒 ({repeat_count}/{max_repeat})**",
            "",
            f"- **博主**: {nickname}",
            f"- **平台**: {platform_name(platform)}",
        ]
        if title:
            md_parts.append(f"- **标题**: {title}")
        if room_id:
            md_parts.append(f"- **房间ID**: `{room_id}`")
        if live_url:
            md_parts.append(f"- **链接**: [{_link_label(live_url, '点击观看')}]({live_url})")
        if duration:
            md_parts.append(f"- **已播时长**: {duration}")

        md_parts.extend([
            "",
            f"⏰ 检测时间: {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"📢 这是第 {repeat_count}/{max_repeat} 次重复提醒",
        ])

        desp = "\n".join(md_parts)

        notify_title = f"🔴 [{platform_name(platform)}] {nickname} 仍在直播 ({repeat_count}/{max_repeat})"
        if title:
            notify_title += f" - {title[:20]}"

        return self.send(
            event_type="repeat_live", live_url=live_url,
            title=notify_title,
            desp=desp,
            tags=f"{platform_name(platform)}直播|持续提醒",
            short=f"{nickname} 仍在直播 ({repeat_count}/{max_repeat})",
        )

    def send_daily_intimacy_reminder(
        self,
        nickname: str,
        minute: int,
        room_id: str = "",
        title: str = "",
        live_url: str = "",
    ) -> _Output:
        """
        Send a daily intimacy refresh reminder at 23:57 / 23:58 / 23:59.

        Args:
            nickname: Streamer nickname
            minute: Which minute slot (57, 58, or 59)
            room_id: Live room ID
            title: Live stream title

        Returns:
            The formatted message or the synchronous delivery result.
        """
        remaining = 60 - minute  # minutes until midnight reset

        md_parts = [
            "⏰ **每日亲密度刷新提醒**",
            "",
            f"🔥 **{nickname}** 正在直播中！",
            "",
            "---",
            "",
            f"⏳ 距离今日亲密度刷新还剩 **{remaining} 分钟**",
            "",
            "> 每天 00:00 亲密度会重置，",
            "> 今天的亲密度额度还未用满的话，",
            "> 抓紧最后几分钟送送礼、点点赞吧 ~ 💝",
            "",
            "---",
            "",
        ]
        if title:
            md_parts.append(f"📺 **直播标题**: {title}")
        if room_id:
            md_parts.append(f"🏠 **房间ID**: `{room_id}`")
        if live_url:
            md_parts.append(f"🔗 **链接**: [{_link_label(live_url, '点击观看')}]({live_url})")

        md_parts.extend([
            "",
            f"🕐 提醒时间: {time.strftime('%Y-%m-%d %H:%M:%S')}",
            "",
            "💡 亲密度小贴士: 观看、点赞、送礼、分享直播间都可以增加亲密度哦~",
        ])

        desp = "\n".join(md_parts)

        notify_title = f"⏰ {nickname} 还在直播! 亲密度还剩{remaining}分钟刷新"
        minute_label = f"23:{minute}"

        return self.send(
            event_type="daily_intimacy", live_url=live_url,
            title=notify_title,
            desp=desp,
            tags="抖音直播|亲密度提醒",
            short=f"⏰{minute_label} 亲密度即将刷新 - {nickname} 直播中",
        )

    def send_daily_intimacy_reminder_for_streamers(
        self,
        streamers: Sequence[Mapping[str, Any]],
        minute: int,
    ) -> Union[_Output, Literal[False]]:
        """Send one daily reminder covering all currently live streamers."""
        live_streamers = [item for item in streamers if item.get("platform", "douyin") == "douyin"]
        if not live_streamers:
            return False
        if len(live_streamers) == 1:
            item = live_streamers[0]
            return self.send_daily_intimacy_reminder(
                nickname=str(item.get("nickname") or "未知主播"),
                minute=minute,
                room_id=str(item.get("room_id") or ""),
                title=str(item.get("title") or ""),
                live_url=str(item.get("live_url") or ""),
            )

        remaining = 60 - minute
        md_parts = [
            "⏰ **每日亲密度刷新提醒**",
            "",
            f"当前有 **{len(live_streamers)} 位主播** 正在直播：",
            "",
        ]
        for item in live_streamers:
            nickname = str(item.get("nickname") or "未知主播")
            title = str(item.get("title") or "")
            live_url = str(item.get("live_url") or "")
            line = f"- **{nickname}**"
            if title:
                line += f"：{title}"
            if live_url:
                line += f" [{_link_label(live_url, '进入直播间')}]({live_url})"
            md_parts.append(line)
        md_parts.extend(
            [
                "",
                f"距离今日亲密度刷新还剩 **{remaining} 分钟**。",
                "",
                f"提醒时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
            ]
        )
        return self.send(
            event_type="daily_intimacy", live_url="",
            title=f"⏰ {len(live_streamers)} 位主播正在直播，亲密度即将刷新",
            desp="\n".join(md_parts),
            tags="抖音直播|亲密度提醒",
            short=f"23:{minute} 亲密度即将刷新，{len(live_streamers)} 位主播直播中",
        )

    def verify_connection(self) -> _Output:
        """
        Verify the ServerChan connection by sending a test message.

        Returns:
            The test message or the synchronous test result.
        """
        return self.send(
            event_type="test", live_url="",
            title="🧪 直播监听器 - 连接测试",
            desp=(
                "**直播监听器** Server酱推送测试\n\n"
                f"- 测试时间: {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
                f"- 状态: ✅ 连接正常\n"
            ),
            tags="系统测试",
        )


class ServerChanNotifier(NotificationFormatter[bool]):
    """Compatibility client backed by the same transport as multi-channel delivery."""

    def __init__(
        self,
        sendkey: str = "",
        uid: Optional[str] = None,
        push_url: Optional[str] = None,
        retry_times: int = MAX_RETRIES,
        retry_delay: int = RETRY_DELAY,
    ):
        """
        Initialize the notifier.

        Args:
            sendkey: ServerChan Max or SC3 SendKey
            uid: User ID (parsed from push_url if not provided)
            push_url: Full ServerChan push URL containing a key
            retry_times: Deprecated compatibility option; POST is not replayed.
            retry_delay: Deprecated compatibility option; POST is not replayed.
        """
        # Retained in the constructor for compatibility with older callers.
        # Notification POSTs are intentionally never replayed because a
        # timeout can occur after the server has already accepted the message.
        self.retry_times = retry_times
        self.retry_delay = retry_delay
        # A transport failure after POST is ambiguous: the server may already
        # have accepted the notification. Callers use this flag to suppress
        # the same event on the next polling round.
        self.delivery_unknown = False

        self._channel = ServerChanChannel({
            "id": "legacy_serverchan", "type": "serverchan", "name": "Server酱",
            "config": {"push_url": push_url or "", "sendkey": sendkey, "uid": str(uid or "")},
        })
        target = self._channel.target
        self.sendkey = target.sendkey
        self.uid = target.uid
        self.api_url = target.url if self.uid else ""

    @staticmethod
    def _parse_push_url(url: str) -> Dict[str, str]:
        target = parse_target(push_url=url or "")
        return {"uid": target.uid, "sendkey": target.sendkey}

    def set_api_url(self, url: str) -> None:
        """Override the API URL without exposing credentials in logs."""
        self.api_url = url
        logger.info("API URL 已设置为: <redacted>")

    def clone(self) -> "ServerChanNotifier":
        """Create an independent notifier with the same destination."""
        cloned = ServerChanNotifier(
            sendkey=self.sendkey,
            uid=self.uid,
            retry_times=self.retry_times,
            retry_delay=self.retry_delay,
        )
        cloned.api_url = self.api_url
        return cloned

    def send(self, title: str, desp: str = "", tags: Optional[str] = None,
             short: Optional[str] = None, *, event_type: str = "generic",
             live_url: str = "") -> bool:
        """Send one notification; never replay an ambiguous POST."""
        self._channel.api_url = self.api_url
        result = self._channel.send(PushMessage(
            event_type=event_type, title=title, markdown=desp, live_url=live_url,
            tags=tags or "", short=short or "",
        ))
        self.delivery_unknown = result.status == "unknown"
        if result.status != "accepted":
            logger.warning("Server酱推送未确认受理，不重试 (%s)", result.error_code)
        return result.status == "accepted"


class MessageBuilder(NotificationFormatter[PushMessage]):
    """Use the same templates for queued messages and synchronous clients."""

    def send(self, title: str, desp: str = "", tags: Optional[str] = None,
             short: Optional[str] = None, *, event_type: str = "generic",
             live_url: str = "") -> PushMessage:
        return PushMessage(
            event_type=event_type, title=title, markdown=desp,
            text=markdown_to_text(desp), live_url=live_url, tags=tags or "", short=short or "",
        )


messages = MessageBuilder()


def fallback_to_profile(message: PushMessage, profile: str) -> PushMessage:
    """Downgrade an already composed notification without changing event identity or time."""
    if not message.live_url or message.live_url == profile:
        return message
    link = f"[主播主页]({profile})" if profile else ""
    markdown = message.markdown
    for label in ("点击观看", "主播直播间", "进入直播间"):
        markdown = markdown.replace(f"[{label}]({message.live_url})", link)
    return replace(message, live_url=profile, markdown=markdown, text=markdown_to_text(markdown))


class MultiChannelNotifier(NotificationFormatter[bool]):
    """Reuse notification formatting while broadcasting to selected targets."""

    def __init__(self, channels: Sequence[Mapping[str, Any]], *, dispatcher=None,
                 on_report=None, cancelled=None, streamer_id: str = ""):
        from copy import deepcopy

        self._channel_configs = deepcopy(tuple(channels))
        self.channels = tuple(create_push_channel(channel) for channel in self._channel_configs)
        for channel, issue in zip(self.channels, channel_issues(self._channel_configs)):
            channel.configuration_error = issue
        self.dispatcher = dispatcher if dispatcher is not None else PushDispatcher()
        self.owns_dispatcher = dispatcher is None
        self.on_report = on_report
        self.cancelled = cancelled
        self.streamer_id = streamer_id
        self.last_report = DeliveryReport("", ())

    @property
    def delivery_unknown(self) -> bool:
        return self.last_report.delivery_unknown

    def clone(self) -> "MultiChannelNotifier":
        cloned = MultiChannelNotifier(
            self._channel_configs, dispatcher=self.dispatcher,
            on_report=self.on_report, cancelled=self.cancelled, streamer_id=self.streamer_id,
        )
        return cloned

    def send(self, title: str, desp: str = "", tags: Optional[str] = None,
             short: Optional[str] = None, *, event_type: str = "generic",
             live_url: str = "") -> bool:
        message = messages.send(title, desp, tags, short, event_type=event_type, live_url=live_url)
        return self._send_report(message).accepted_count > 0

    def _send_report(self, message: PushMessage) -> DeliveryReport:
        message = replace(message, streamer_id=self.streamer_id)
        report = self.dispatcher.send(message, self.channels, cancelled=self.cancelled)
        self.last_report = report
        if self.on_report is not None:
            try:
                self.on_report(report)
            except Exception as exc:
                logger.warning("推送结果回调异常 (%s)", type(exc).__name__)
        logger.info("推送结果: %s", report.summary)
        return report

    def verify_connection(self) -> bool:
        message = messages.send(
            title="🧪 直播监听器 - 连接测试",
            desp=f"推送渠道连接测试。\n\n测试时间: {time.strftime('%Y-%m-%d %H:%M:%S')}",
            tags="系统测试", event_type="test",
        )
        return self._send_report(message).all_accepted

    def close(self) -> None:
        if self.owns_dispatcher:
            self.dispatcher.close()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


def create_notifier(
    config: Mapping[str, Any], *, dispatcher=None, on_report=None, cancelled=None,
    streamer_id: str = "",
) -> MultiChannelNotifier:
    """Create a notification client from normalized application config."""
    return MultiChannelNotifier(
        selected_channels(config), dispatcher=dispatcher,
        on_report=on_report, cancelled=cancelled, streamer_id=streamer_id,
    )
