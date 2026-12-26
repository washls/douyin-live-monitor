"""Per-source deadlines and health for continuous Douyin monitoring."""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, wait
from contextvars import copy_context
from dataclasses import dataclass
from datetime import datetime
import math
import time


ROOM = "room_page"
API = "api"
NEVER = float("inf")


def next_tick(due: float, now: float, interval: float) -> float:
    """Retain the original phase, skipping missed slots without a burst."""
    if due > now:
        return due
    return due + (math.floor((now - due) / interval) + 1) * interval


@dataclass
class Source:
    due: float = 0
    started: float = 0
    slot: float = 0
    failures: int = 0
    retry_at: float = 0
    decision: str = ""
    elapsed: int | None = None
    reason: str = ""
    review: bool = False

    @property
    def healthy(self):
        return self.decision in ("live", "offline") and not self.failures

    def observe(self, item, now, elapsed, interval):
        self.elapsed = elapsed
        self.decision = item.decision.value
        self.reason = item.result.get("error_kind") or item.reason
        if self.decision in ("live", "offline"):
            self.failures = 0
            self.retry_at = 0
            return
        self.failures += 1
        # One transient failure does not slow the next normal poll.
        if self.failures >= 2:
            delay = min(300, max(interval, 10) * 2 ** min(5, self.failures - 1))
            self.retry_at = now + delay

    def label(self, running, pause, now):
        if pause > now:
            state = f"冷却 {math.ceil(pause - now)} 秒"
        elif running:
            state = "检测中"
        elif self.healthy:
            state = "正常"
        elif self.failures:
            state = {"network": "网络异常", "empty_response": "空响应", "restricted": "访问受限",
                     "room_identity_mismatch": "房主不符", "rate_limited": "限流"}.get(self.reason, "待恢复")
        else:
            state = "等待检测"
        if self.elapsed is not None:
            state += f" · {'上次 ' if running else ''}{self.elapsed} ms"
        if self.retry_at > now and pause <= now:
            state += f" · {math.ceil(self.retry_at - now)} 秒后重试"
        return state


class SourceSchedule:
    """The worker owns all state. Background futures only wake the service."""

    def __init__(self, client, pool, wake, stopped):
        self.clock = client._monotonic
        self.access = client.access
        self.pool, self.wake, self.stopped = pool, wake, stopped
        self.sources = {ROOM: Source(), API: Source()}
        self.pending: dict[str, Future] = {}
        self.interval = 0.0
        self.collect_only = False
        self.active = False
        self.key = ""
        self.staggered = False
        self.live_at = -NEVER
        self.closed_at = -NEVER
        self.offline_at = -NEVER
        self.latest_known_start = -NEVER
        self.render_at = NEVER

    def _ready(self, future):
        if not future.cancelled() and not self.stopped.is_set():
            self.wake()

    def _due(self, name):
        if name in self.pending or (name == ROOM and not self.key):
            return NEVER
        source = self.sources[name]
        return max(source.due, source.retry_at, self.access.resume_at(name))

    def request_review(self, name) -> bool:
        """A change observed elsewhere can shorten a content-error backoff once."""
        source = self.sources[name]
        now = self.clock()
        if (self.collect_only or not self.interval or self.stopped.is_set()
                or name in self.pending or self.access.rate_limit(now) or self.access.paused(name, now)
                or source.reason in {"restricted", "rate_limited", "network", "cancelled"}
                or source.failures < 2 or source.retry_at <= now):
            return False
        earliest = max(now, source.due, source.started + max(10, self.interval))
        if earliest < source.retry_at:
            source.retry_at = earliest
            source.review = True
            return True
        return False

    def _start(self, name, task, now):
        source = self.sources[name]
        if self.collect_only or name in self.pending or self.stopped.is_set():
            return
        if self.interval:
            if self._due(name) > now or self.access.rate_limit(now):
                return
            if not self.access.acquire_source(name):
                source.due = now + 0.25
                return
            # A review can start between normal ticks. Anchor the next
            # confirmation to the actual start, not a nearly elapsed slot.
            if source.review:
                source.due = now
                source.review = False
            source.due = next_tick(source.due or now, now, self.interval)
            source.slot = source.due - self.interval
        source.started = now
        try:
            future = self.pool.submit(copy_context().run, task)
        except RuntimeError:
            if self.interval:
                self.access.release_source(name)
            raise
        self.pending[name] = future
        if self.interval:
            future.add_done_callback(lambda f: self.access.release_source(name))
            future.add_done_callback(self._ready)

    def _phase(self, now):
        room, api = self.sources[ROOM], self.sources[API]
        if not (self.key and room.healthy and api.healthy and self.interval >= 2):
            self.staggered = False
            return
        if self.staggered or self.pending:
            return
        # Advance one deadline. Do not postpone either source to create the gap.
        half = self.interval / 2
        first, second = sorted((api, room), key=lambda src: src.due)
        early = second.due - half
        if early <= first.due:
            candidate, target = first, early
        else:
            candidate, target = second, first.due + half
        if target >= max(now, candidate.started + 1):
            candidate.due = target
            self.staggered = True

    def _take(self, name):
        future = self.pending.pop(name)
        now = self.clock()
        source = self.sources[name]
        measured = future.result()
        item, details = measured
        source.observe(item, now, details.get("ms"), self.interval)
        if source.healthy:
            # Collect both completions before comparing their ages. A late
            # live page can arrive in the same batch as a newer offline poll.
            self.latest_known_start = max(self.latest_known_start, source.started)
        if self.interval and source.due <= now:
            source.due = next_tick(source.due, now, self.interval)
        return measured

    def poll(self, key, room, profile, *, new_hint=False):
        """Start due HTTP work and harvest completed observations without joining slow peers."""
        self.active = True
        now = self.clock()
        if key != self.key:
            self.key = key
            self.sources[ROOM] = Source()
            self.staggered = False
        if key:
            self.render_at = NEVER
            self._start(ROOM, room, now)
        if self.interval or not new_hint:
            launching = API not in self.pending
            self._start(API, profile, now)
            if launching and not key and API in self.pending:
                self.render_at = now + 0.4

        # Explicit manual rounds have no service loop to consume later completions.
        observations = []
        while self.pending:
            if not self.interval:
                wait(self.pending.values(), return_when=FIRST_COMPLETED)
            done = [name for name in (ROOM, API) if name in self.pending and self.pending[name].done()]
            for name in done:
                measured = self._take(name)
                if name == API:
                    self.render_at = NEVER
                observations.append((name, measured))
            if self.interval or any(item.decision.value == "live" for _, (item, _) in observations):
                break
            if new_hint and done == [ROOM] and observations[-1][1][0].decision.value == "unknown":
                new_hint = False
                self._start(API, profile, now)
        self._phase(self.clock())
        return observations

    def current(self, name, item):
        """Late responses can refresh ownership/health but cannot replay a live transition."""
        if not self.interval:
            return True
        started = self.sources[name].started
        if started <= self.live_at or started < self.closed_at:
            return False
        if started < self.latest_known_start and self.clock() >= started + self.interval:
            return False
        if item.decision.value == "offline" and self.sources[name].slot < self.offline_at + self.interval:
            return False
        return True

    def commit(self, live, offline):
        if live:
            self.live_at = self.sources[live.method].started
            self.offline_at = -NEVER
        elif not offline:
            # A real unknown resets the worker's confirmation too. A pending
            # request returns before commit and preserves the first observation.
            self.offline_at = -NEVER
        elif self.live_at > -NEVER:
            # Two responses from the same or adjacent half-periods must not
            # turn a single dip into two offline confirmations.
            if self.offline_at == -NEVER:
                self.offline_at = self.sources[offline.method].slot
            else:
                self.closed_at = self.sources[offline.method].started
                self.live_at = self.offline_at = -NEVER

    def snapshot(self, verified):
        now = self.clock()
        resume = now + self.access.rate_limit(now)
        due = max(resume, min(self.render_at, self._due(API), self._due(ROOM)))
        mode = "双路错峰" if self.staggered else "双路独立" if self.key else "资料监控"
        if self.key and self.sources[API].failures and self.sources[ROOM].healthy:
            mode = "直播间优先"
        elif self.sources[ROOM].failures and self.sources[API].healthy:
            mode = "资料优先"
        link = "直链已核验" if verified else "直链待核验" if self.key else "查找直链"
        rows = [f"{mode} · {link}"]
        for name, title in ((ROOM, "直播间"), (API, "资料接口")):
            state = self.sources[name].label(name in self.pending, max(resume, self.access.resume_at(name)), now)
            if name == ROOM and not self.key:
                state = "暂无可用地址"
            rows.append(f"{title}  {state}")
        next_check = max(resume, min(self._due(API), self._due(ROOM)))
        if math.isfinite(next_check):
            at = datetime.fromtimestamp(time.time() + max(0, next_check - now)).strftime("%H:%M:%S")
            rows.append(f"下次检测  {at}")
        return due, tuple(rows)
