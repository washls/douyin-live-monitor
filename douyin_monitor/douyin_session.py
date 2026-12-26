"""Asynchronous Douyin session discovery and mobile corroboration.

The poll owner alone changes bindings. A third-source observation can request
a room check, but never writes the room cache or sends a notification.
"""

from __future__ import annotations

from contextvars import copy_context
import logging
import threading

from .douyin_schedule import API, NEVER, ROOM
from .douyin_share import CATEGORY, SHARE, BUDGET, MAX_AGE, directory_cards, fetch_page, observe_share, valid_session


logger = logging.getLogger(__name__)
MOBILE = "mobile_share"
RESTRICTED = {"challenge", "restricted", "redirect"}
BLOCKED = {"network", "restricted", "rate_limited", "cancelled"}
GLOBAL_GAP = 10
REFRESH = 60
DIRECTORY_TTL = 30
PRIMARY_GRACE = 1


class ShareGate:
    """One service-wide GET. Budget directories by URL and mobile pages by owner."""

    def __init__(self):
        self.lock = threading.Lock()
        self.busy = False
        self.next_request = 0.
        self.deadlines = {}
        self.waiting = {}
        self.directories = {}
        self.active = None

    def cached(self, category, now):
        with self.lock:
            value = self.directories.get(category)
            if value and now - value[0] < DIRECTORY_TTL:
                return value
            return None

    def reserve(self, uid, now, category=""):
        key = ("category", category) if category else ("owner", uid)
        with self.lock:
            self.deadlines = {k: d for k, d in self.deadlines.items() if d > now}
            self.directories = {k: v for k, v in self.directories.items() if now - v[0] < DIRECTORY_TTL}
            if key in self.deadlines:
                if category and self.active == key:
                    return now + 1  # Join the first reader's snapshot when ready.
                return self.deadlines[key]
            # A continually eligible low-index worker cannot win every free slot.
            # Stopped or recovered waiters expire without holding a service lock.
            self.waiting = {k: t for k, t in self.waiting.items() if now - t < GLOBAL_GAP + 2}
            self.waiting[key] = now
            if self.busy or self.next_request > now or next(iter(self.waiting)) != key:
                return max(self.next_request, now + 1)
            del self.waiting[key]
            self.busy = True
            self.active = key
            self.next_request = now + GLOBAL_GAP
            self.deadlines[key] = now + REFRESH
            return None

    def release(self, cards=None, started=0):
        with self.lock:
            if cards is not None:
                self.directories[self.active[1]] = (started, cards)
            self.active = None
            self.busy = False


class SessionDiscovery:
    """An independent, bounded job. Its deadlines never delay either primary."""

    def __init__(self, schedule, client):
        self.schedule = schedule
        self.client = client
        self.access = schedule.access
        self.clock = schedule.clock
        self.uid = self.category = ""
        self.mode = "off"
        self.session = self.rid = ""
        self.generation = 0
        self.job = None
        self.due = NEVER
        self.failures = 0
        self.ping = 0
        self.fresh_until = 0
        self.note = ""
        self.retired = ""
        self.blocked = set()
        self.misses = self.errors = 0
        self.last_review = {}
        self.waiting_review = None

    def configure(self, mode, category):
        """Apply the streamer's policy before harvesting any completed request."""
        mode = mode if mode in ("observe", "recover") else "off"
        category = category if mode != "off" else ""
        if (mode, category) == (self.mode, self.category):
            return
        self.mode, self.category = mode, category
        self._reset()
        if self.job:
            self.job[0].cancel()
        if mode == "off":
            self._bind()
            self.blocked.clear()

    def seed(self, uid, session, rid=""):
        """Remember a resolved link for this account only. Never trust it as a vote."""
        if uid and valid_session(session) and not self.uid:
            self.uid = uid
            self._bind(session, rid)

    def _bind(self, session="", rid=""):
        if (self.session, self.rid) != (session, rid):
            self.generation += 1
            self.session, self.rid = session, rid
            self.ping = self.fresh_until = 0
            self.misses = self.errors = 0
            self.waiting_review = None
            self.due = NEVER
            self.note = ""

    def _reset(self):
        self.generation += 1
        self.due = NEVER
        self.failures = self.ping = 0
        self.misses = self.errors = 0
        self.waiting_review = None
        self.note = ""

    def _paused(self):
        at = self.clock()
        return self.mode == "off" or self.access.rate_limit(at) > 0 or any(
            self.access.paused(name, at) for name in (API, ROOM, MOBILE)
        )

    def _read(self, uid, category, rid, session):
        url = SHARE + session if session else category
        html, stamp, stats = fetch_page(
            self.client, url, stopped=self.schedule.stopped, paused=self._paused,
        )
        # Even a superseded response can carry a service-wide limit.
        if stats.get("reason") == "rate_limited":
            self.access.rate_limit(self.clock(), stats.get("cooldown") or 60)
        if stats.get("reason") in RESTRICTED:
            self.access.observe(MOBILE, self.clock(), restricted=True, verified=False)
        if not html:
            return {"state": "unknown", "reason": stats.get("reason")}
        if not session:
            cards = directory_cards(html)
            if cards is None:
                return {"state": "unknown", "reason": "invalid_directory"}
            return {"state": "card", "cards": cards}
        return observe_share(html, uid, rid, session, stamp)

    def _submit(self, now):
        gate = self.access.share_gate
        category = self.category.rstrip("/") if not self.session else ""
        if category:
            cached = gate.cached(category, now)
            if cached:
                started, cards = cached
                return self._apply({"state": "card", "cards": cards}, started, now)
        deadline = gate.reserve(self.uid, now, category)
        if deadline is not None:
            self.due = deadline
            return ""
        self.due = NEVER
        try:
            future = self.schedule.pool.submit(copy_context().run, self._read, self.uid,
                                               self.category, self.rid, self.session)
        except RuntimeError:
            gate.release()
            raise
        generation = self.generation
        self.job = (future, generation, now)

        def release(done):
            cards = None
            try:
                if (category and not done.cancelled() and done.exception() is None
                        and self.generation == generation and self.clock() - now < BUDGET
                        and not self.schedule.stopped.is_set()):
                    cards = done.result().get("cards")
            finally:
                gate.release(cards, now)

        future.add_done_callback(release)
        future.add_done_callback(self.schedule._ready)
        return ""

    def _collect(self, now):
        future, generation, started = self.job
        self.job = None
        if generation != self.generation or self.schedule.stopped.is_set():
            return ""
        if future.cancelled() or future.exception() is not None or now - started >= BUDGET:
            result = {"state": "unknown", "reason": "timeout"}
        else:
            result = future.result()
        return self._apply(result, started, now)

    def _review(self, source, now, expires=NEVER):
        if self.mode != "recover" or now < self.last_review.get(source, -NEVER) + REFRESH:
            return
        if source in self.schedule.pending:
            # Re-evaluate once after this exact in-flight request. Its reply
            # may recover the primary, impose a cooldown, or extend backoff.
            key = self.schedule.key if source == ROOM else ""
            self.waiting_review = source, key, min(expires, now + 15)
        elif self.schedule.request_review(source):
            self.last_review[source] = now

    def _apply(self, result, started, now):
        state = result["state"]
        hint = ""
        delay = max(REFRESH, self.schedule.interval)
        if state == "card":
            self.errors = 0
            card = result["cards"].get(self.uid)
            if card and card[1] != self.retired:
                self._bind(card[1], card[0])
                self.note = "已发现场次，待核验"
                hint = self.rid
                # The directory has its own budget. A new session can use
                # the next global slot even after many unsuccessful lookups.
                delay = GLOBAL_GAP
                if hint == self.schedule.key:
                    self._review(ROOM, now)
            else:
                self.note = "分类页暂无匹配"
                self.misses = min(3, self.misses + 1)
                delay = max(delay, REFRESH * self.misses)
        elif state == "live":
            ping = result["ping"]
            fresh_until = started + MAX_AGE - result["heartbeat_age"]
            if fresh_until <= now:
                self.note = "上次心跳已过期"
            elif self.ping and ping <= self.ping:
                self.note = "心跳未更新"
            else:
                self.access.observe(MOBILE, now, restricted=False, verified=True)
                self.note = "在播，心跳推进" if self.ping else "检测到在播，待复核"
                if not self.ping and result["web_rid"] == self.schedule.key:
                    self._review(ROOM, now, fresh_until)
                self.ping = ping
                self.fresh_until = fresh_until
                hint = self.rid = result["web_rid"]
                self.errors = 0
        elif state == "ended" or result.get("reason") in {"wrong_session", "owner_mismatch"}:
            self.retired = self.session
            self._bind()
            if state == "ended":
                self._review(API, now)
            self.note = "原场次结束，待复核" if state == "ended" else "场次归属不符"
            delay = GLOBAL_GAP
        else:
            self.note = "暂时无法核验"
        if state == "unknown" or (state == "live" and not hint):
            self.errors = min(4, self.errors + 1)
            delay = max(delay, (60, 180, 600, 1800)[self.errors - 1])
        self.due = started + delay if self.session or self.category else NEVER
        logger.info("抖音第三路 · %s", self.note)
        return hint

    def update(self, uid, observations, verified, rejected):
        """Harvest primary results first. Never apply stale observations after recovery."""
        sched = self.schedule
        now = self.clock()
        if self.mode == "off" or not sched.interval or sched.stopped.is_set():
            return ""
        if self.uid != uid:
            self.uid, self.retired = uid, ""
            self._bind()
            self._reset()
            self.blocked.clear()

        # A primary source that just recovered supersedes even a completed share GET.
        live = next((item for item in observations if item.decision.value == "live"), None)
        known = live or next((item for item in observations if item.decision.value == "offline"), None)
        for item in observations:
            if item.result.get("error_kind") in BLOCKED:
                self.blocked.add(item.method)
            else:
                self.blocked.discard(item.method)
        if not sched.key:
            self.blocked.discard(ROOM)
        if known:
            self._reset()
            session = known.result.get("room_id")
            if live and valid_session(session):
                self.retired = ""
                self._bind(session, verified)
            elif live and self.session and verified and not self.rid:
                self._bind(self.session, verified)
            elif not live:
                self._bind()
        else:
            for item in observations:
                if item.method == API:
                    self.failures = self.failures + 1 if API not in self.blocked else 0
                # Learn only identifiers returned by the identity-checked readers.
                session = item.result.get("room_id")
                if (valid_session(session) and session != self.retired and item.reason in
                        {"profile_status_missing", "room_status_unknown"}):
                    # An empty profile hint must not erase an already matched
                    # address and the preceding heartbeat of this same session.
                    address = verified or item.result.get("verified_web_rid") or ""
                    self._bind(session, address or (self.rid if self.session == session else ""))
        if self.rid and (self.rid in rejected or (verified and verified != self.rid)):
            self._bind()
            self._reset()

        healthy = any(s.healthy for s in sched.sources.values())
        if self.waiting_review:
            source, key, expires = self.waiting_review
            if (now >= expires or self.blocked or healthy or self._paused()
                    or (source == ROOM and (sched.key != key or key in rejected))):
                self.waiting_review = None
            elif source not in sched.pending:
                self.waiting_review = None
                self._review(source, now, expires)
        hint = ""
        if self.job and self.job[0].done():
            if self.blocked or healthy or self._paused():
                self.job = None
            else:
                hint = self._collect(now)
        if self.blocked or healthy:
            self.due = NEVER
        elif not known and self.failures >= 2 and (self.session or self.category):
            if self.due == NEVER and self.job is None:
                self.due = now
        if self.due <= now and not self.job:
            grace = max((sched.sources[n].started for n in sched.pending), default=-NEVER) + PRIMARY_GRACE
            if sched.collect_only or self._paused():
                self.due = max(now + 1, now + self.access.rate_limit(now),
                               *(self.access.resume_at(n) for n in (MOBILE, API, ROOM)))
            elif now < grace:
                # Give fast primaries a chance to recover without letting a
                # slow request suppress an already eligible mobile check.
                self.due = grace
            elif self.session or (self.category and CATEGORY.fullmatch(self.category)):
                hint = self._submit(now) or hint
            else:
                self.due = NEVER
        if self.mode == "recover" and hint and hint not in rejected and not verified:
            return hint
        return ""

    def snapshot(self, timing):
        due, rows = timing
        if self.mode == "off":
            return timing
        now = self.clock()
        text = self.note or ("已记录当前场次" if self.session else "已设置分类" if self.category else "等待场次")
        if self.ping and now >= self.fresh_until and "在播" in text:
            text = "上次心跳已过期"
        if self.job and self.job[1] == self.generation:
            text = "核验中"
        elif self.due < NEVER and self.due > now:
            text += f" · {int(self.due - now + 0.99)} 秒后复查"
        label = "移动分享（仅对照）" if self.mode == "observe" else "移动分享"
        return min(due, self.due), (*rows[:-1], label + "  " + text, *rows[-1:])
