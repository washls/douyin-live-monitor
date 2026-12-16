"""Safe error categories shared by detection, scheduling and notifications."""

import socket

import requests


class ProfileDNSError(requests.ConnectionError):
    """The profile redirect host could not be resolved."""


class ProfileLinkError(ValueError):
    """A safe, user-facing explanation for a rejected profile link."""


class ProfileAccessError(RuntimeError):
    """A retryable anonymous profile response with a safe failure category."""

    def __init__(self, message: str, error_kind: str = "parse", cooldown: float = 0):
        super().__init__(message)
        self.error_kind = error_kind
        self.cooldown = cooldown


def transient_network_error(exc: Exception) -> bool:
    return isinstance(exc, (requests.ConnectionError, requests.Timeout, socket.gaierror))


def retry_delay(platform: str, kind: str, failures: int, interval: float) -> float:
    steps = (60, 120, 240, 300)
    if platform == "douyin" and kind in ("network", "empty_response"):
        steps = (10, 30, 60, 120, 240, 300)
    return max(interval, steps[min(max(0, failures - 1), len(steps) - 1)])


def failure_reason(exc: Exception) -> str:
    """Never expose request URLs, identifiers or credentials in alerts."""
    if isinstance(exc, ProfileLinkError):
        return str(exc)
    if isinstance(exc, (ProfileDNSError, socket.gaierror)):
        return "DNS 域名解析失败"
    if isinstance(exc, requests.Timeout):
        return "网络请求超时"
    if isinstance(exc, requests.ConnectionError):
        return "网络连接失败"
    if isinstance(exc, requests.RequestException):
        return "服务请求失败"
    if isinstance(exc, ValueError):
        return "主播链接无效、未通过安全校验或无法提取账号"
    return "监控任务异常"
