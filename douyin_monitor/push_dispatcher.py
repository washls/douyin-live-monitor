"""Bounded per-target FIFO scheduling with four shared transport slots."""

from __future__ import annotations

import logging
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import Context, ContextVar, copy_context
from dataclasses import dataclass, field, replace
from threading import Condition, Event, Lock
from time import perf_counter
from typing import TYPE_CHECKING, Callable, Sequence
from uuid import uuid4

from .push_types import ChannelResult, DeliveryReport, PushMessage

if TYPE_CHECKING:
    from .push_channels import PushChannel

logger = logging.getLogger(__name__)
# Keep the one-argument transport API. Only the worker running this request sees
# its final pre-POST check, including when an adapter is invoked independently.
current_guard = ContextVar("push_preflight", default=None)


class DeliveryFuture(Future):
    """One report per event. Cancellation is per target, via the dispatcher."""

    def __init__(self, sequence: int):
        super().__init__()
        self.sequence = sequence
        self.set_running_or_notify_cancel()


@dataclass(eq=False)
class _Batch:
    message: PushMessage
    future: DeliveryFuture
    queued_at: float
    remaining: int
    cancelled: Callable[[], bool] | None
    expired: Callable[[], bool] | None
    refresh: Callable[[], PushMessage | None] | None
    results: dict[int, ChannelResult] = field(default_factory=dict)
    context: Context = field(default_factory=copy_context)

    def invalid_reason(self) -> str:
        return self.check(self.cancelled, self.expired)

    @staticmethod
    def check(cancelled, expired) -> str:
        try:
            if cancelled and cancelled():
                return "stopped"
            if expired and expired():
                return "expired"
        except Exception as exc:
            logger.warning("推送资格复核异常 (%s)", type(exc).__name__)
            return "check_failed"
        return ""


@dataclass(eq=False)
class _Job:
    batch: _Batch
    index: int
    channel: PushChannel
    cancelled: Event = field(default_factory=Event)

    @property
    def key(self) -> tuple[str, str]:
        return self.batch.message.streamer_id, self.channel.channel_id


class PushDispatcher:
    """Only eligible heads enter the executor. No send thread waits for a slot."""

    SLOTS = 4

    def __init__(self, max_pending: int = 256):
        if max_pending < 1:
            raise ValueError("待发容量必须为正数")
        self.run_id = uuid4().hex
        self.max_pending = max_pending
        self.peak_pending = 0
        self.longest_normal_wait = 0.0
        self._sequence = 0
        self._unreported = 0
        self._waiting: list[_Job] = []
        self._active: dict[tuple[str, str], _Job] = {}
        self._condition = Condition()
        self._stopped = Event()
        self._close_lock = Lock()
        self._closed = False
        self._executor = ThreadPoolExecutor(max_workers=self.SLOTS, thread_name_prefix="push-channel")

    @property
    def active_count(self) -> int:
        with self._condition:
            return len(self._active)

    @property
    def pending_count(self) -> int:
        with self._condition:
            return len(self._waiting)

    def _next_locked(self) -> _Job | None:
        # Retain insertion order for priorities tied across streamers. A previous
        # end blocking a fresh live inherits priority over ordinary reminders.
        heads = {}
        live_keys = set()
        for job in self._waiting:
            key = job.key
            if key in self._active:
                continue
            heads.setdefault(key, job)
            if job.batch.message.event_type == "live":
                if heads[key] is job:
                    return job
                live_keys.add(key)
        for key, job in heads.items():
            if key in live_keys:
                return job
        return next(iter(heads.values()), None)

    @staticmethod
    def _finish_locked(job: _Job, result: ChannelResult, completed: list[_Batch]) -> None:
        batch = job.batch
        batch.results[job.index] = result
        batch.remaining -= 1
        if not batch.remaining:
            completed.append(batch)

    def _schedule_locked(self, completed: list[_Batch]) -> None:
        while self._waiting and len(self._active) < self.SLOTS and not self._stopped.is_set():
            job = self._next_locked()
            if job is None:
                break
            self._waiting.remove(job)
            self._active[job.key] = job
            if job.batch.message.event_type != "live":
                self.longest_normal_wait = max(self.longest_normal_wait, perf_counter() - job.batch.queued_at)
            try:
                self._executor.submit(self._execute, job)
            except RuntimeError:
                del self._active[job.key]
                self._finish_locked(job, job.channel.result("cancelled", error_code="stopped"), completed)

    def _publish(self, completed: list[_Batch]) -> None:
        # Callbacks can acquire service locks or stop the dispatcher. Never
        # execute application code while holding the scheduler lock.
        for batch in completed:
            message = batch.message
            report = DeliveryReport(
                message.event_id, tuple(batch.results[i] for i in range(len(batch.results))),
                self.run_id, message.streamer_id, batch.future.sequence,
                message.event_type, message.confirmed_at, batch.queued_at,
            )
            try:
                batch.future.set_result(report)
            finally:
                with self._condition:
                    self._unreported -= 1
                    self._condition.notify_all()

    def _preflight(self, job: _Job) -> tuple[PushMessage, str]:
        batch = job.batch
        message = batch.message
        reason = batch.invalid_reason()
        if not reason and batch.refresh:
            try:
                updated = batch.refresh()
                if updated is None:
                    reason = "expired"
                else:
                    message = replace(updated, event_id=message.event_id, streamer_id=message.streamer_id,
                                      event_type=message.event_type, confirmed_at=message.confirmed_at)
            except Exception as exc:
                logger.warning("推送内容复核异常 (%s)", type(exc).__name__)
                reason = "check_failed"
        if self._stopped.is_set() or job.cancelled.is_set():
            reason = "stopped"
        return message, reason

    def _deliver(self, job: _Job) -> ChannelResult:
        message, reason = self._preflight(job)
        if reason:
            return job.channel.result("cancelled", error_code=reason)
        token = current_guard.set(lambda: self._preflight(job))
        try:
            result = job.channel.send(message)
            if not isinstance(result, ChannelResult):
                return job.channel.result("unknown", error_code="invalid_response")
            return result
        finally:
            current_guard.reset(token)

    def _execute(self, job: _Job) -> None:
        try:
            result = job.batch.context.copy().run(self._deliver, job)
        except Exception as exc:
            logger.warning("推送渠道异常 (%s)", type(exc).__name__)
            result = job.channel.result("unknown", error_code="adapter_error")
        completed = []
        with self._condition:
            del self._active[job.key]
            self._finish_locked(job, result, completed)
            self._schedule_locked(completed)
        self._publish(completed)

    def _purge_invalid(self) -> None:
        with self._condition:
            batches = {job.batch for job in self._waiting}
        reasons = {batch: batch.invalid_reason() for batch in batches}
        completed = []
        with self._condition:
            for job in self._waiting.copy():
                reason = reasons.get(job.batch)
                if reason:
                    self._waiting.remove(job)
                    self._finish_locked(job, job.channel.result("cancelled", error_code=reason), completed)
            self._schedule_locked(completed)
        self._publish(completed)

    def submit(self, message: PushMessage, channels: Sequence[PushChannel], *,
               cancelled: Callable[[], bool] | None = None, expired: Callable[[], bool] | None = None,
               refresh: Callable[[], PushMessage | None] | None = None) -> DeliveryFuture:
        targets = tuple(channels)
        reason = _Batch.check(cancelled, expired)
        if self.pending_count + len(targets) > self.max_pending:
            self._purge_invalid()
        completed = []
        with self._condition:
            self._sequence += 1
            future = DeliveryFuture(self._sequence)
            batch = _Batch(message, future, perf_counter(), len(targets), cancelled, expired, refresh)
            self._unreported += 1
            if not targets:
                completed.append(batch)
            seen = set()
            for index, channel in enumerate(targets):
                job = _Job(batch, index, channel)
                if self._stopped.is_set():
                    result = channel.result("cancelled", error_code="stopped")
                elif reason:
                    result = channel.result("cancelled", error_code=reason)
                elif channel.channel_id in seen:
                    result = channel.result("rejected", error_code="duplicate_destination")
                elif channel.configuration_error:
                    result = channel.result("rejected", error_code=channel.configuration_error)
                elif len(self._waiting) >= self.max_pending and (
                        len(self._active) >= self.SLOTS or job.key in self._active):
                    result = channel.result("cancelled", error_code="queue_full")
                else:
                    seen.add(channel.channel_id)
                    self._waiting.append(job)
                    self._schedule_locked(completed)
                    self.peak_pending = max(self.peak_pending, len(self._waiting))
                    continue
                self._finish_locked(job, result, completed)
        self._publish(completed)
        return future

    def send(self, message: PushMessage, channels: Sequence[PushChannel], *,
             cancelled: Callable[[], bool] | None = None) -> DeliveryReport:
        return self.submit(message, channels, cancelled=cancelled).result()

    def _cancel(self, streamer_id: str | None) -> None:
        completed = []
        with self._condition:
            if streamer_id is None:
                self._stopped.set()
            for job in self._active.values():
                if streamer_id is None or job.key[0] == streamer_id:
                    job.cancelled.set()
            for job in self._waiting.copy():
                if streamer_id is None or job.key[0] == streamer_id:
                    self._waiting.remove(job)
                    self._finish_locked(job, job.channel.result("cancelled", error_code="stopped"), completed)
            self._schedule_locked(completed)
        self._publish(completed)

    def cancel_streamer(self, streamer_id: str) -> None:
        self._cancel(streamer_id)
        self._purge_invalid()  # A service aggregate may now have no eligible members.

    def stop(self) -> None:
        self._cancel(None)

    def wait_idle(self, timeout: float | None = None) -> bool:
        with self._condition:
            return self._condition.wait_for(lambda: not self._unreported, timeout)

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self.stop()
            self._executor.shutdown(wait=True)
            self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()
