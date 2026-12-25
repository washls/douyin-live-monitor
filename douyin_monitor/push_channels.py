"""Single-attempt push transports and a bounded, shared dispatcher."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import time
from copy import deepcopy
from dataclasses import replace
from typing import Any, Mapping
from urllib.parse import urlencode, urlsplit, urlunsplit

import requests

from .push_config import destination_query
from .push_dispatcher import PushDispatcher as PushDispatcher, current_guard
from .push_types import ChannelResult, DeliveryReport as DeliveryReport, PushMessage
from .serverchan import parse_target

logger = logging.getLogger(__name__)


def _markdown_links(markdown: str):
    """Find link destinations with balanced parentheses without rewriting URLs."""
    previous_end = 0
    for match in re.finditer(r"\[([^\]\n]+)\]\(", markdown):
        if match.start() < previous_end:
            continue
        end, depth = match.end(), 1
        while end < len(markdown) and depth:
            depth += (markdown[end] == "(") - (markdown[end] == ")")
            end += 1
        if depth == 0:
            previous_end = end
            yield match.start(), end, match[1], markdown[match.end():end - 1]


def markdown_to_text(markdown: str) -> str:
    """Convert formatting while preserving every character of link URLs."""
    protected = []

    def protect(value):
        protected.append(value)
        return f"\x00link{len(protected) - 1}\x00"

    parts, previous_end = [], 0
    for start, end, label, url in _markdown_links(markdown):
        parts.extend((markdown[previous_end:start], protect(f"{label} ({url})")))
        previous_end = end
    parts.append(markdown[previous_end:])
    text = re.sub(r"https?://[^\s<>]+", lambda match: protect(match[0]), "".join(parts))
    text = text.replace("**", "")
    text = re.sub(r"`([^`\n]+)`", r"\1", text)
    text = re.sub(r"(?m)^(?:#{1,6}\s+|>\s?)", "", text)
    for index, value in enumerate(protected):
        text = text.replace(f"\x00link{index}\x00", value)
    return text


def _watch_url(message: "PushMessage") -> str:
    if message.live_url:
        return message.live_url
    for _start, _end, _label, url in _markdown_links(message.markdown):
        if url.startswith(("http://", "https://")):
            return url
    found = re.search(r"https?://[^\s<>]+", message.text)
    return found[0] if found else ""


def _short_text(text: str, limit: int, url: str = "", measure=None) -> str:
    """Keep the event header and one complete watch URL in a single summary."""
    if measure is None:
        def measure(value):
            return len(value.encode("utf-8"))
    if measure(text) <= limit:
        return text
    suffix = "\n\n…" + (f"\n观看链接: {url}" if url else "")
    if measure(suffix) > limit:
        raise ValueError("推送链接超出渠道长度限制")
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if measure(text[:middle] + suffix) <= limit:
            low = middle
        else:
            high = middle - 1
    return text[:low] + suffix


def _short_title(title: str, limit: int) -> str:
    if len(title.encode("utf-8")) <= limit:
        return title
    return title.encode("utf-8")[:limit - 3].decode("utf-8", errors="ignore") + "…"


class PushChannel:
    """A stateless transport: one invocation submits at most one POST."""

    required_status: int | None = None
    configuration_error = ""

    def __init__(self, channel: Mapping[str, Any]):
        self.channel_id = str(channel["id"])
        self.name = str(channel["name"])
        self.type = str(channel["type"])
        self.config = deepcopy(dict(channel["config"]))

    def result(self, status: str, http_status: int | None = None,
               error_code: str = "", elapsed_ms: int = 0) -> ChannelResult:
        return ChannelResult(self.channel_id, self.name, self.type, status,
                             http_status, error_code, elapsed_ms)

    def prepare(self, message: PushMessage) -> tuple[str, dict[str, Any], dict[str, str]]:
        raise NotImplementedError

    def acknowledgement(self, body: Mapping[str, Any]) -> tuple[str, str]:
        raise NotImplementedError

    def send(self, message: PushMessage) -> ChannelResult:
        if self.configuration_error:
            return self.result("rejected", error_code=self.configuration_error)
        status, error_code, http_status = "unknown", "transport_error", None
        response = None
        try:
            guard = current_guard.get()
            for _ in range(3):
                url, payload, headers = self.prepare(message)
                if guard is None:
                    break
                checked, reason = guard()
                if reason:
                    return self.result("cancelled", error_code=reason)
                if checked == message:
                    break
                # A link was revoked or a member left an aggregate during prepare.
                message = checked
            else:
                return self.result("cancelled", error_code="check_failed")
        except Exception:
            return self.result("rejected", error_code="invalid_request")
        started = time.perf_counter()
        try:
            response = requests.post(
                url, json=payload,
                headers={**headers, "Content-Type": "application/json;charset=utf-8"},
                timeout=15, allow_redirects=False,
            )
            http_status = response.status_code
            if 200 <= http_status < 300:
                if self.required_status is not None and http_status != self.required_status:
                    status, error_code = "unknown", "invalid_response"
                elif self.type == "webhook":
                    status, error_code = "accepted", ""
                else:
                    try:
                        body = response.json()
                    except ValueError:
                        body = None
                    if isinstance(body, Mapping):
                        status, error_code = self.acknowledgement(body)
                    else:
                        status, error_code = "unknown", "invalid_response"
            elif http_status >= 500:
                status, error_code = "unknown", "http_server_error"
            else:
                status, error_code = "rejected", "http_rejected"
        except requests.HTTPError as exc:
            response = exc.response
            http_status = exc.response.status_code if exc.response is not None else None
            status = "unknown" if http_status is None or http_status >= 500 else "rejected"
            error_code = "http_error"
        except requests.Timeout:
            error_code = "timeout"
        except requests.ConnectionError:
            error_code = "connection_error"
        except Exception:
            error_code = "transport_error"
        finally:
            finished = time.perf_counter()
            if response is not None:
                try:
                    response.close()
                except Exception as exc:
                    logger.warning("推送响应关闭异常 (%s)", type(exc).__name__)
        elapsed = max(0, int((finished - started) * 1000))
        result = self.result(status, http_status, error_code, elapsed)
        logger.info("推送渠道 %s: %s (%s)", self.type, status, error_code or "ok")
        return replace(result, started_at=started, finished_at=finished)


def _code_ack(body: Mapping[str, Any], key: str, accepted: int) -> tuple[str, str]:
    code = body.get(key)
    if not isinstance(code, int) or isinstance(code, bool):
        return "unknown", "invalid_response"
    return ("accepted", "") if code == accepted else ("rejected", "provider_rejected")


class ServerChanChannel(PushChannel):
    def __init__(self, channel: Mapping[str, Any]):
        super().__init__(channel)
        self.target = parse_target(**self.config)
        if not self.target.can_send:
            self.configuration_error = "missing_uid"
        self.api_url = ""
        if self.target.is_max:
            self.required_status = 200

    def prepare(self, message: PushMessage):
        url = self.api_url or self.target.url
        headers = {}
        if self.target.is_max:
            # The legacy notifier allows custom URLs. Never forward a Max token to one.
            if url != self.target.url:
                raise ValueError("Max 推送地址必须与 SendKey 匹配")
            headers["Authorization"] = f"Bearer {self.target.sendkey}"
        body = {"title": message.title}
        for key, value in (("desp", message.markdown), ("tags", message.tags), ("short", message.short)):
            if value:
                body[key] = value
        return url, body, headers

    def acknowledgement(self, body):
        if not self.target.is_max:
            return _code_ack(body, "code", 0)
        for key in ("message_id", "pushid"):
            value = body.get(key)
            if isinstance(value, str) and value.isascii() and value.isdigit():
                return "accepted", ""
        return "unknown", "invalid_response"


class PushPlusChannel(PushChannel):
    def prepare(self, message: PushMessage):
        body = {"token": self.config["token"], "title": message.title,
                "content": message.markdown or message.text, "template": "markdown"}
        if self.config.get("topic"):
            body["topic"] = self.config["topic"]
        return "https://www.pushplus.plus/send", body, {}

    def acknowledgement(self, body):
        return _code_ack(body, "code", 200)


class BarkChannel(PushChannel):
    def prepare(self, message: PushMessage):
        body = {"device_key": self.config["device_key"], "title": message.title,
                "body": message.text or markdown_to_text(message.markdown)}
        if self.config.get("group"):
            body["group"] = self.config["group"]
        if message.live_url:
            body["url"] = message.live_url
        return self.config.get("server_url", "https://api.day.app").rstrip("/") + "/push", body, {}

    def acknowledgement(self, body):
        return _code_ack(body, "code", 200)


class FeishuChannel(PushChannel):
    def prepare(self, message: PushMessage):
        heading = _short_title(message.title, 1024) + "\n\n"
        if self.config.get("keyword"):
            heading = self.config["keyword"] + "\n" + heading
        body: dict[str, Any] = {"msg_type": "text", "content": {"text": ""}}
        if self.config.get("secret"):
            timestamp = str(int(time.time()))
            key = f"{timestamp}\n{self.config['secret']}".encode()
            body.update(timestamp=timestamp,
                        sign=base64.b64encode(hmac.new(key, b"", hashlib.sha256).digest()).decode())
        def serialized_size(value):
            payload = {**body, "content": {"text": heading + value}}
            return len(json.dumps(payload, allow_nan=False).encode("utf-8"))

        text = message.text or markdown_to_text(message.markdown)
        body["content"]["text"] = heading + _short_text(text, 20000, _watch_url(message), serialized_size)
        return self.config["webhook_url"], body, {}

    def acknowledgement(self, body):
        return _code_ack(body, "code" if "code" in body else "StatusCode", 0)


class DingTalkChannel(PushChannel):
    def prepare(self, message: PushMessage):
        text = message.markdown or message.text
        if self.config.get("keyword"):
            text = self.config["keyword"] + "\n\n" + text
        body = {"msgtype": "markdown", "markdown": {"title": message.title, "text": text}}
        url = self.config["webhook_url"]
        if self.config.get("secret"):
            timestamp = str(int(time.time() * 1000))
            secret = self.config["secret"]
            signature = base64.b64encode(
                hmac.new(secret.encode(), f"{timestamp}\n{secret}".encode(), hashlib.sha256).digest()
            ).decode()
            parts = urlsplit(url)
            query = destination_query(parts.query, signed_dingtalk=True)
            query.extend((("timestamp", timestamp), ("sign", signature)))
            url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
        return url, body, {}

    def acknowledgement(self, body):
        return _code_ack(body, "errcode", 0)


class NtfyChannel(PushChannel):
    def prepare(self, message: PushMessage):
        body = {"topic": self.config["topic"], "title": _short_title(message.title, 1024),
                "message": _short_text(message.text or markdown_to_text(message.markdown) or message.title,
                                       4096, _watch_url(message))}
        if message.live_url:
            body["click"] = message.live_url
        headers = {}
        if self.config.get("token"):
            headers["Authorization"] = "Bearer " + self.config["token"]
        return self.config.get("server_url", "https://ntfy.sh").rstrip("/") + "/", body, headers

    def acknowledgement(self, body):
        return ("accepted", "") if isinstance(body.get("id"), str) and body["id"] else (
            "unknown", "invalid_response"
        )


class WebhookChannel(PushChannel):
    def prepare(self, message: PushMessage):
        body = {"event_type": message.event_type, "title": message.title,
                "body": message.text or markdown_to_text(message.markdown), "live_url": message.live_url}
        return self.config["url"], body, dict(self.config.get("headers", {}))


_CHANNEL_TYPES = {"serverchan": ServerChanChannel, "pushplus": PushPlusChannel,
                  "bark": BarkChannel, "feishu": FeishuChannel, "dingtalk": DingTalkChannel,
                  "ntfy": NtfyChannel, "webhook": WebhookChannel}


def create_push_channel(channel: Mapping[str, Any]) -> PushChannel:
    return _CHANNEL_TYPES[str(channel["type"])](channel)
