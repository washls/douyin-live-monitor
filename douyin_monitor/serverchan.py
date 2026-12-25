"""Parse ServerChan credentials locally. Never probe endpoints to detect a version."""

from __future__ import annotations

import re
from dataclasses import dataclass, field


MIGRATION_URL = "https://max.ft07.com/mo3"
_MAX_KEY = re.compile(r"scx-([0-9]+)-[a-zA-Z0-9]{24}")
_SC3_KEY = re.compile(r"sctp([0-9]+)t[\w-]+")
_SC3_URL = re.compile(r"https://([\w-]+)\.push\.ft07\.com/send/([\w-]+)\.send/?")
_MAX_URL = re.compile(
    r"https://([0-9]+)\.max\.ft07\.com/"
    r"(?:send/([\w-]+)(?:\.send)?|sc3/push/send/([\w-]+)|([\w-]+)\.send)/?"
)


@dataclass(frozen=True)
class ServerChanTarget:
    uid: str
    sendkey: str = field(repr=False)

    @property
    def is_max(self) -> bool:
        return self.sendkey.startswith("scx-")

    @property
    def can_send(self) -> bool:
        return bool(self.uid and self.sendkey)

    @property
    def url(self) -> str:
        if self.is_max:
            return f"https://{self.uid}.max.ft07.com/v1/send"
        if not self.uid:
            raise ValueError("旧版 SendKey 无法识别 UID，请填写 UID 或完整推送 URL")
        return f"https://{self.uid}.push.ft07.com/send/{self.sendkey}.send"


def needs_legacy_uid(value: str) -> bool:
    """Only opaque legacy keys need the extra field in the editor."""
    value = value.strip()
    return bool(value and "://" not in value and not value.lower().startswith("scx")
                and not _SC3_KEY.fullmatch(value))


def parse_target(push_url: str = "", sendkey: str = "", uid: str = "") -> ServerChanTarget:
    """Keep old URL precedence, but never silently discard a new Max key."""
    push_url, sendkey, uid = push_url.strip(), sendkey.strip(), uid.strip()
    if push_url:
        legacy = _SC3_URL.fullmatch(push_url)
        maximum = _MAX_URL.fullmatch(push_url)
        if legacy:
            if sendkey.lower().startswith("scx") or legacy[2].lower().startswith("scx"):
                raise ValueError("Max SendKey 不能与旧版推送 URL 一起使用")
            uid, sendkey = legacy.groups()
        elif maximum:
            key = maximum[2] or maximum[3] or maximum[4]
            if (uid and uid != maximum[1]) or (sendkey and sendkey != key):
                raise ValueError("Max 推送 URL 与填写的凭据不一致")
            uid, sendkey = maximum[1], key
            if not sendkey.startswith("scx-"):
                raise ValueError("Max 推送 URL 必须包含 Max SendKey")
        else:
            raise ValueError("无法解析推送 URL，请粘贴 SendKey 或包含密钥的官方 HTTPS 推送链接")

    if not sendkey:
        raise ValueError("请填写 Server酱 SendKey 或完整推送 URL")
    if sendkey.lower().startswith("scx"):
        match = _MAX_KEY.fullmatch(sendkey)
        if not match:
            raise ValueError("Max SendKey 应为 scx-数字UID-24位字母或数字，区分大小写")
    else:
        if not re.fullmatch(r"[\w-]+", sendkey) or (uid and not re.fullmatch(r"[\w-]+", uid)):
            raise ValueError("Server酱 SendKey 或 UID 格式无效")
        match = _SC3_KEY.fullmatch(sendkey)
    if match:
        if uid and uid != match[1]:
            raise ValueError("Server酱 SendKey 与 UID 不一致")
        uid = match[1]
    return ServerChanTarget(uid, sendkey)


def input_config(value: str, uid: str = "") -> dict[str, str]:
    """Convert the single UI input to the existing on-disk fields."""
    value = value.strip()
    if "://" in value:
        target = parse_target(push_url=value)
        if not target.is_max:
            return {"push_url": target.url, "sendkey": "", "uid": ""}
    else:
        target = parse_target(sendkey=value, uid=uid if needs_legacy_uid(value) else "")
        if not target.uid:
            raise ValueError("旧版 SendKey 无法识别 UID，请填写 UID 或完整推送 URL")
    return {"push_url": "", "sendkey": target.sendkey, "uid": "" if target.is_max else target.uid}
