"""What the admin dashboard costs, with the page closed and with it open.

Closed: installing the dashboard must start no thread, no task and no middleware, so an app
that nobody is watching does exactly the work it did before.

Open: each refresh asks for one summary. This measures the CPU time and size of that summary,
works out what one viewer costs at the default refresh, and checks that thousands of refreshes
leave memory where it was. ``--gate`` fails the run when a limit in ``LIMITS`` is passed.

    python benchmarks/bench_admin.py --gate --output benchmarks/admin-latest.json
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import statistics
import sys
import threading
import time
import tracemalloc
from pathlib import Path

from cheema import Cheema
from cheema.observability import PrometheusMiddleware

TOKEN = [(b"authorization", b"Bearer bench")]

#: The gate. Generous enough for a slow CI machine, tight enough to catch a regression that
#: would make an open dashboard noticeable.
LIMITS = {
    "closed_extra_threads": 0,
    "closed_extra_tasks": 0,
    "closed_extra_middleware": 0,
    "install_kib": 512.0,
    "page_kib": 32.0,
    "summary_kib": 16.0,
    "summary_cpu_ms_p95": 5.0,
    "one_viewer_cpu_percent": 0.1,
    "ten_fast_viewers_cpu_percent": 0.5,
    "memory_growth_kib_after_2000_refreshes": 256.0,
}


def _auth(req) -> bool:
    return req.headers.get("authorization") == "Bearer bench"


def _build(with_admin: bool):
    app = Cheema(title="bench", version="1.0")
    app.use_asgi(PrometheusMiddleware())

    for n in range(40):
        async def handler(n: int = n):
            return {"n": n}

        app.get(f"/items/{n}", name=f"item_{n}")(handler)
    actuator = None
    if with_admin:
        actuator = app.add_actuator(include=["health", "metrics", "loggers", "env", "mappings", "startup", "threaddump", "admin"], auth=_auth)
    return app, actuator


async def _call(app, path: str, headers=()) -> tuple[int, bytes]:
    sent: list[dict] = []
    scope = {"type": "http", "method": "GET", "path": path, "query_string": b"", "headers": list(headers)}
    events = [{"type": "http.request", "body": b"", "more_body": False}]

    async def receive():
        return events.pop(0) if events else {"type": "http.disconnect"}

    async def send(msg):
        sent.append(msg)

    await app(scope, receive, send)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, body


async def _lifespan(app, message: str) -> None:
    queue = [{"type": message}]
    done = asyncio.Event()

    async def receive():
        if queue:
            return queue.pop(0)
        await done.wait()
        return {"type": "lifespan.shutdown"}

    async def send(msg):
        if msg["type"].endswith((".complete", ".failed")):
            done.set()

    task = asyncio.create_task(app({"type": "lifespan"}, receive, send))
    await done.wait()
    await asyncio.sleep(0)
    if not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def closed_cost() -> dict:
    gc.collect()
    tracemalloc.start()
    before = tracemalloc.take_snapshot()
    with_admin, _ = _build(True)
    after = tracemalloc.take_snapshot()
    tracemalloc.stop()
    plain, _ = _build(False)
    install = sum(s.size_diff for s in after.compare_to(before, "filename"))
    # the same app without the dashboard, to take the routes' own share out of the figure
    gc.collect()
    tracemalloc.start()
    b2 = tracemalloc.take_snapshot()
    _build(False)
    a2 = tracemalloc.take_snapshot()
    tracemalloc.stop()
    plain_install = sum(s.size_diff for s in a2.compare_to(b2, "filename"))

    counts = {}
    for name, app in (("plain", plain), ("admin", with_admin)):
        threads_before = threading.active_count()
        await _lifespan(app, "lifespan.startup")
        await asyncio.sleep(0.05)
        counts[name] = {
            "threads": threading.active_count() - threads_before,
            "tasks": len([t for t in asyncio.all_tasks() if t is not asyncio.current_task()]),
            "middleware": len(app.middleware._asgi_mws) + len(getattr(app.middleware, "_http_mws", [])),
        }
    return {
        "install_kib": round(max(0, install - plain_install) / 1024, 1),
        "closed_extra_threads": counts["admin"]["threads"] - counts["plain"]["threads"],
        "closed_extra_tasks": counts["admin"]["tasks"] - counts["plain"]["tasks"],
        "closed_extra_middleware": counts["admin"]["middleware"] - counts["plain"]["middleware"],
    }


async def open_cost(refreshes: int) -> dict:
    app, act = _build(True)
    await _lifespan(app, "lifespan.startup")
    for n in range(200):
        await _call(app, f"/items/{n % 40}")
    status, page = await _call(app, "/actuator/admin")
    assert status == 200, status
    status, _ = await _call(app, "/actuator/admin/data")
    assert status == 401, status

    # every summary below is built afresh: the one-second cache is cleared each time, so this
    # is the cost of a real refresh, not of a cached one
    samples = []
    size = 0
    for _ in range(50):
        act._admin_cache = None
        await _call(app, "/actuator/admin/data", TOKEN)
    for _ in range(300):
        act._admin_cache = None
        act._health_cache = None
        started = time.process_time()
        status, body = await _call(app, "/actuator/admin/data", TOKEN)
        samples.append((time.process_time() - started) * 1000)
        size = len(body)
        assert status == 200, status
    samples.sort()
    mean_ms = statistics.mean(samples)
    p95_ms = samples[int(len(samples) * 0.95) - 1]

    # with the cache, ten viewers refreshing every 2 s cause at most one summary a second
    cached_calls = 0
    cached_cpu = time.process_time()
    act._admin_cache = None
    for _ in range(20):
        await _call(app, "/actuator/admin/data", TOKEN)
        cached_calls += 1
    cached_cpu_ms = (time.process_time() - cached_cpu) * 1000 / cached_calls

    gc.collect()
    tracemalloc.start()
    baseline = tracemalloc.take_snapshot()
    for _ in range(refreshes):
        act._admin_cache = None
        await _call(app, "/actuator/admin/data", TOKEN)
    gc.collect()
    grown = tracemalloc.take_snapshot()
    tracemalloc.stop()
    growth = sum(s.size_diff for s in grown.compare_to(baseline, "filename"))

    refresh = act.admin_refresh
    return {
        "page_kib": round(len(page) / 1024, 1),
        "summary_kib": round(size / 1024, 1),
        "summary_cpu_ms_mean": round(mean_ms, 3),
        "summary_cpu_ms_p95": round(p95_ms, 3),
        "cached_summary_cpu_ms": round(cached_cpu_ms, 3),
        "refresh_seconds": refresh,
        "one_viewer_cpu_percent": round(mean_ms / (refresh * 1000) * 100, 4),
        # ten tabs at the fastest choice (2 s) still build at most one summary per second
        "ten_fast_viewers_cpu_percent": round((mean_ms + 4 * cached_cpu_ms) / 1000 * 100, 4),
        "memory_growth_kib_after_2000_refreshes": round(max(0, growth) / 1024, 1) if refreshes == 2000 else None,
        "memory_growth_kib": round(max(0, growth) / 1024, 1),
    }


def run(refreshes: int) -> dict:
    report: dict = {"python": sys.version.split()[0], "limits": LIMITS}
    report["closed"] = asyncio.run(closed_cost())
    report["open"] = asyncio.run(open_cost(refreshes))
    if report["open"]["memory_growth_kib_after_2000_refreshes"] is None:
        report["open"]["memory_growth_kib_after_2000_refreshes"] = report["open"]["memory_growth_kib"]
    return report


def check(report: dict) -> list[str]:
    values = {**report["closed"], **report["open"]}
    return [f"{key}: {values[key]} > {limit}" for key, limit in LIMITS.items() if values.get(key) is not None and values[key] > limit]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--refreshes", type=int, default=2000)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--gate", action="store_true", help="exit 1 when a limit is passed")
    args = parser.parse_args(argv)
    report = run(args.refreshes)
    failures = check(report)
    report["failures"] = failures
    text = json.dumps(report, indent=2)
    print(text)
    if args.output:
        args.output.write_text(text + "\n", encoding="utf-8")
    if args.gate and failures:
        print("[admin-gate] FAILED: " + "; ".join(failures), file=sys.stderr)
        return 1
    print("[admin-gate] passed" if args.gate else "[admin-gate] not gated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
