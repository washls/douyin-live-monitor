"""Run with python -m tools.benchmark_push. Synthetic live events, loopback POSTs only."""

from __future__ import annotations

import json
import math
import os
import statistics
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from douyin_monitor.application import create_monitor_worker
from douyin_monitor.monitor_service import MonitorService
from douyin_monitor.notifier import MultiChannelNotifier
from douyin_monitor.push_channels import PushMessage

TARGETS = ("fast", "medium", "slow")


class LocalRoom:
    """Each check confirms a distinct session for a synthetic broadcaster."""

    def __init__(self, key):
        self.key = key
        self.number = 0

    def resolve(self, url):
        return {"target_id": self.key, "url": url}

    def check(self, url):
        self.number += 1
        return {"is_live": True, "session_id": str(self.number), "nickname": self.key,
                "title": f"{self.key}-{self.number}", "live_url": url}


class Receiver(ThreadingHTTPServer):
    request_queue_size = 32

    def __init__(self, mixed):
        super().__init__(("127.0.0.1", 0), Handler)
        self.mixed = mixed
        self.lock = threading.Lock()
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = Counter()
        self.active = self.peak = 0

    def config(self, names):
        return [
            {"id": key, "name": key, "type": "webhook",
             "config": {"url": f"http://127.0.0.1:{self.server_port}/{key}"}}
            for key in names
        ]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        receiver = self.server
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        target = self.path.lstrip("/")
        with receiver.lock:
            receiver.active += 1
            receiver.peak = max(receiver.peak, receiver.active)
            receiver.calls[target, body["event_type"], body["title"]] += 1
            if target.startswith("hold") and receiver.active == 4:
                receiver.started.set()
        try:
            if target.startswith("hold"):
                receiver.release.wait(10)
            elif receiver.mixed:
                time.sleep({"fast": 0, "medium": .015, "slow": .075}[target])
        finally:
            with receiver.lock:
                receiver.active -= 1
        self.send_response(204)
        self.end_headers()


def percentiles(seconds):
    values = sorted(value * 1000 for value in seconds)
    if not values:
        return None
    p95 = values[math.ceil(.95 * len(values)) - 1]
    return [round(x, 3) for x in (statistics.median(values), p95, values[-1])]


def summarize(reports, count, dispatcher, server, stop_ms):
    live = [report for report in reports if report.event_type == "live"]
    assert len(live) == count == len({report.event_id for report in live})
    assert server.peak <= 4 and max(server.calls.values()) == 1
    first = []
    for report in live:
        starts = [r.started_at for r in report.results if r.started_at]
        if starts:
            first.append(min(starts) - report.confirmed_at)
    targets = {}
    for i, key in enumerate(TARGETS):
        results = [report.results[i] for report in live]
        assert all(r.channel_id == key for r in results)
        posted = [(r, r.results[i]) for r in live if r.results[i].started_at]
        received = sum(n for (name, kind, _), n in server.calls.items() if name == key and kind == "live")
        assert len(posted) == received, (key, len(posted), received)
        targets[key] = {
            "status": dict(Counter(item.status for item in results)),
            "not_posted": count - len(posted),
            "T2-T0": percentiles(item.started_at - r.confirmed_at for r, item in posted),
            "T2-T1": percentiles(item.started_at - r.queued_at for r, item in posted),
            "T3-T2": percentiles(item.finished_at - item.started_at for _, item in posted),
        }
    return {
        "events": count, "within_100_ms": sum(value <= .1 for value in first),
        "no_post": count - len(first), "first_T2-T0": percentiles(first),
        "T1-T0": percentiles(r.queued_at - r.confirmed_at for r in live),
        "targets": targets, "peak_requests": server.peak, "peak_pending": dispatcher.peak_pending,
        "normal_wait_max_ms": round(1000 * dispatcher.longest_normal_wait, 3),
        "stop_ms": round(stop_ms, 3),
    }


def measure(scenario, count):
    server = Receiver(mixed=scenario == "mixed")
    listener = threading.Thread(target=server.serve_forever, args=(.05,), daemon=True)
    listener.start()
    notifier = MultiChannelNotifier(server.config(TARGETS))
    dispatcher = notifier.dispatcher
    workers = {}

    def factory(entry):
        key = entry["id"]
        workers[key] = create_monitor_worker(
            {}, entry, client=LocalRoom(key), notifier=notifier.clone(), quiet=True,
        )
        return workers[key]

    rows = [{"id": f"sample{i}", "url": f"https://www.douyin.com/user/sample{i}"} for i in range(12)]
    service = MonitorService(rows, factory, push_dispatcher=dispatcher, service_notifier=notifier,
                             quiet=True, enable_daily_intimacy_reminder=False)
    try:
        service.prepare_all()
        if scenario in ("full", "overflow"):
            with MultiChannelNotifier(server.config([f"hold{i}" for i in range(4)]), dispatcher=dispatcher) as holder:
                dispatcher.submit(PushMessage("ordinary", "hold"), holder.channels)
            assert server.started.wait(5)
            if scenario == "full":
                service.submit_notification("", PushMessage("ordinary", "ordinary"))
        for index in range(count):
            workers[rows[index % len(rows)]["id"]].check_once()
            if scenario == "idle":
                assert service.wait_for_deliveries(5)
            elif scenario == "mixed":
                time.sleep(.04)
        if scenario in ("full", "overflow"):
            time.sleep(.2)
            server.release.set()
        assert service.wait_for_deliveries(30)
        start = time.perf_counter()
        service.close()
        stop_ms = (time.perf_counter() - start) * 1000
        return summarize(service.delivery_history, count, dispatcher, server, stop_ms)
    finally:
        server.release.set()
        service.close()
        server.shutdown()
        server.server_close()
        listener.join()


if __name__ == "__main__":
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1"
    for scenario, count in (("idle", 120), ("full", 80), ("mixed", 100), ("overflow", 100)):
        print(json.dumps({scenario: measure(scenario, count)}), flush=True)
