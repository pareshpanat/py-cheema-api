"""Scheduled jobs: cron lines, intervals, run-once locks, app hookup, actuator and worker command."""
from __future__ import annotations

import asyncio
import sys
import time
from datetime import datetime, timezone

import pytest

from cheema import (
    Cheema,
    Cron,
    CronExpression,
    Every,
    MemoryLock,
    RedisLock,
    Scheduler,
    SQLiteLock,
    cli,
)
from cheema.testing import TestClient

UTC = timezone.utc


def _runs(expr, after, tz=None, k=3):
    c = CronExpression(expr, tz)
    out, t = [], after
    for _ in range(k):
        t = c.next_after(t)
        out.append(t.astimezone(c.tz).strftime("%a %Y-%m-%d %H:%M"))
    return out


# -- cron -------------------------------------------------------------------------------------------


def test_cron_fields_steps_names_and_macros():
    after = datetime(2026, 12, 16, 0, 40, tzinfo=UTC)
    assert _runs("*/15 * * * *", after) == ["Wed 2026-12-16 00:45", "Wed 2026-12-16 01:00", "Wed 2026-12-16 01:15"]
    assert _runs("0 9 * * mon-fri", datetime(2026, 12, 18, 10, tzinfo=UTC), k=2) == ["Mon 2026-12-21 09:00", "Tue 2026-12-22 09:00"]
    assert _runs("0 0 1 jan,jul *", after, k=2) == ["Fri 2027-01-01 00:00", "Thu 2027-07-01 00:00"]
    assert _runs("@monthly", after, k=2) == ["Fri 2027-01-01 00:00", "Mon 2027-02-01 00:00"]
    assert _runs("@hourly", after, k=1) == ["Wed 2026-12-16 01:00"]
    assert _runs("0 0 29 2 *", after, k=2) == ["Tue 2028-02-29 00:00", "Sun 2032-02-29 00:00"]
    assert _runs("0 8-18/4 * * *", after, k=4) == ["Wed 2026-12-16 08:00", "Wed 2026-12-16 12:00", "Wed 2026-12-16 16:00", "Thu 2026-12-17 08:00"]
    assert _runs("0 0 * * 7", after, k=1) == ["Sun 2026-12-20 00:00"]  # 7 is Sunday too
    # both day fields set: either matches, as in classic cron
    assert _runs("0 12 13 * fri", after, k=2) == ["Fri 2026-12-18 12:00", "Fri 2026-12-25 12:00"]
    assert _runs("0 12 1 * ?", after, k=1) == ["Fri 2027-01-01 12:00"]


def test_cron_time_zones_and_clock_changes():
    assert _runs("0 2 * * *", datetime(2026, 12, 16, tzinfo=UTC), "America/Phoenix", k=2) == ["Wed 2026-12-16 02:00", "Thu 2026-12-17 02:00"]
    c = CronExpression("0 2 * * *", "America/Phoenix")
    assert c.next_after(datetime(2026, 12, 16, 8, 59, tzinfo=UTC)) == datetime(2026, 12, 16, 9, 0, tzinfo=UTC)
    # 02:30 doesn't exist on Mar 8 2026 in New York, so that day is skipped
    assert _runs("30 2 * * *", datetime(2026, 3, 7, 12, tzinfo=UTC), "America/New_York", k=2) == ["Mon 2026-03-09 02:30", "Tue 2026-03-10 02:30"]
    # 01:30 happens twice on Nov 1 2026 and runs once
    nov = CronExpression("30 1 * * *", "America/New_York")
    first = nov.next_after(datetime(2026, 10, 31, 12, tzinfo=UTC))
    assert first == datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    assert nov.next_after(first) == datetime(2026, 11, 2, 6, 30, tzinfo=UTC)
    assert CronExpression("* * * * *", "UTC").timezone and CronExpression("* * * * *", "local").tz is not None
    with pytest.raises(ValueError):
        c.next_after(datetime(2026, 1, 1))


@pytest.mark.parametrize("bad", ["* * *", "61 * * * *", "5-1 * * * *", "0 0 31 2 *", "*/0 * * * *", "x * * * *", "1,,2 * * * *", "* * * 13 *"])
def test_cron_rejects_bad_lines(bad):
    with pytest.raises(ValueError):
        CronExpression(bad)


def test_cron_rejects_unknown_zone():
    with pytest.raises(ValueError, match="time zone"):
        CronExpression("* * * * *", "Mars/Olympus")


def test_every_slots_line_up_for_every_worker():
    e = Every(300)
    assert e.next_slot(1000.0) == 1200.0 and e.next_slot(1200.0) == 1500.0
    assert Every(86400, offset=7200).next_slot(0) == 7200
    assert Every(60, offset=90).offset == 30
    assert Every(5).describe() == {"type": "every", "seconds": 5.0}
    assert Cron("@daily", timezone="UTC").describe() == {"type": "cron", "expression": "@daily", "timezone": "UTC"}
    assert Cron("0 0 * * *").next_slot(0) == 86400
    with pytest.raises(ValueError):
        Every(0)


# -- the scheduler ----------------------------------------------------------------------------------


def _by_name(s):
    return {j["name"]: j for j in s.info()["jobs"]}


def test_runs_async_and_plain_jobs_and_records_results():
    async def main():
        s = Scheduler()
        hits = []

        @s.every(0.05, name="a")
        async def a():
            hits.append("a")

        @s.every(0.05, name="p")
        def p():
            hits.append("p")

        @s.every(0.05, name="boom")
        def boom():
            raise RuntimeError("nope")

        @s.every(0.05, name="slowpoke", timeout=0.02)
        async def slowpoke():
            await asyncio.sleep(1)

        @s.every(3600, name="first", run_on_start=True)
        def first():
            hits.append("first")

        await s.start()
        await s.start()  # a second start does nothing
        await asyncio.sleep(0.3)
        await s.stop()
        await s.stop()
        return s, hits

    s, hits = asyncio.run(main())
    jobs = _by_name(s)
    assert hits.count("a") >= 3 and hits.count("p") >= 3 and hits.count("first") == 1
    assert jobs["boom"]["last_status"] == "failed" and jobs["boom"]["last_error"] == "RuntimeError: nope" and jobs["boom"]["failures"] >= 3
    assert jobs["slowpoke"]["last_status"] == "timed_out" and "longer than" in jobs["slowpoke"]["last_error"]
    assert jobs["a"]["last_status"] == "succeeded" and jobs["a"]["last_error"] is None and jobs["a"]["last_run"].endswith("Z")
    assert jobs["a"]["next_run"] is None and not s.running
    assert jobs["first"]["trigger"] == {"type": "every", "seconds": 3600.0}
    assert jobs["a"]["target"].endswith("main.<locals>.a")


def test_no_overlap_by_default_and_overlap_when_allowed():
    async def main():
        s = Scheduler()
        live = {"solo": 0, "many": 0}
        peak = {"solo": 0, "many": 0}

        def make(key):
            async def job():
                live[key] += 1
                peak[key] = max(peak[key], live[key])
                await asyncio.sleep(0.12)
                live[key] -= 1

            return job

        s.add(make("solo"), Every(0.03), name="solo")
        s.add(make("many"), Every(0.03), name="many", overlap=True)
        await s.start()
        await asyncio.sleep(0.3)
        await s.stop()
        return s, peak

    s, peak = asyncio.run(main())
    assert peak["solo"] == 1 and peak["many"] >= 2
    assert _by_name(s)["solo"]["skipped"] >= 2


class _PastTrigger:
    """Says the first run was due two minutes ago, like a loop that woke far too late."""

    def __init__(self):
        self.calls = 0

    def next_slot(self, after):
        self.calls += 1
        return after - 120 if self.calls == 1 else after + 3600

    def describe(self):
        return {"type": "test"}


def test_late_runs_are_skipped_and_logged(caplog):
    async def main():
        s = Scheduler(misfire_grace=60)
        ran = []
        s.add(lambda: ran.append(1), _PastTrigger(), name="late")
        await s.start()
        await asyncio.sleep(0.05)
        await s.stop()
        return s, ran

    with caplog.at_level("WARNING", logger="cheema.events"):
        s, ran = asyncio.run(main())
    assert ran == [] and _by_name(s)["late"]["last_status"] == "missed" and _by_name(s)["late"]["skipped"] >= 1
    assert any(getattr(r, "event", "") == "scheduler.missed" for r in caplog.records)


def test_pause_resume_remove_and_run_now():
    async def main():
        s = Scheduler()
        hits = []
        s.add(lambda: hits.append("x"), Every(0.04), name="x")
        s.pause("x")
        await s.start()
        await asyncio.sleep(0.15)
        paused_hits = len(hits)
        s.resume("x")
        await asyncio.sleep(0.15)
        assert await s.run_now("x") == "succeeded"
        s.remove("x")
        late = s.add(lambda: hits.append("y"), Every(0.04), name="y")  # added while running
        await asyncio.sleep(0.12)
        await s.stop()
        return s, hits, paused_hits, late

    s, hits, paused_hits, late = asyncio.run(main())
    assert paused_hits == 0 and hits.count("x") >= 2 and hits.count("y") >= 1
    assert "x" not in s.jobs and late.runs >= 1
    with pytest.raises(KeyError):
        s.pause("x")


def test_add_checks_its_arguments():
    s = Scheduler()
    with pytest.raises(TypeError, match="no arguments"):
        s.add(lambda payload: None, Every(1))
    with pytest.raises(TypeError):
        s.add("not callable", Every(1))  # type: ignore[arg-type]
    s.add(lambda: None, Every(1), name="j")
    with pytest.raises(ValueError, match="already exists"):
        s.add(lambda: None, Every(1), name="j")
    with pytest.raises(ValueError):
        s.add(lambda: None, Every(1), name="t", timeout=0)
    with pytest.raises(ValueError):
        s.add(lambda: None, Every(1), name="u", jitter=-1)
    with pytest.raises(ValueError, match="interval"):
        s.every()
    s.add(lambda x=1: None, Every(1), name="defaults-are-fine")

    @s.cron("0 3 * * *", timezone="Europe/London")
    def nightly():
        pass

    assert s.jobs[f"{__name__}.test_add_checks_its_arguments.<locals>.nightly"].trigger.describe()["timezone"] == "Europe/London"


# -- locks ------------------------------------------------------------------------------------------


def test_memory_lock():
    async def main():
        lock = MemoryLock()
        assert await lock.acquire("k", "a", 10)
        assert not await lock.acquire("k", "b", 10)
        assert await lock.acquire("k", "a", 10)  # the holder can renew
        await lock.release("k", "b")  # not the holder: no effect
        assert not await lock.acquire("k", "b", 10)
        await lock.release("k", "a")
        assert await lock.acquire("k", "b", 0.01)
        await asyncio.sleep(0.02)
        assert await lock.acquire("k", "a", 10)  # expired

    asyncio.run(main())


def test_sqlite_lock_expiry_and_release(tmp_path):
    async def main():
        a, b = SQLiteLock(tmp_path / "l.db"), SQLiteLock(tmp_path / "l.db")
        await a.connect()
        assert await a.acquire("k", "a", 10)
        assert not await b.acquire("k", "b", 10)
        await b.release("k", "b")
        assert not await b.acquire("k", "b", 10)
        await a.release("k", "a")
        assert await b.acquire("k", "b", 0.01)
        await asyncio.sleep(0.02)
        assert await a.acquire("k", "a", 10)
        await a.close()
        await b.close()
        await a.close()

    asyncio.run(main())
    with pytest.raises(ValueError):
        SQLiteLock(tmp_path / "x.db", table="bad name")


def test_four_workers_share_a_sqlite_lock_and_run_each_slot_once(tmp_path):
    taken = []

    class RecordingLock(SQLiteLock):
        async def acquire(self, key, owner, ttl):
            ok = await super().acquire(key, owner, ttl)
            if ok and key.startswith("slot:"):
                taken.append(key)
            return ok

    async def main():
        hits = []
        schedulers = []
        for worker in range(4):
            s = Scheduler(lock=RecordingLock(tmp_path / "s.db"))

            async def tick(worker=worker):
                hits.append(worker)

            s.add(tick, Every(0.1), name="tick")
            schedulers.append(s)
        began = time.time()
        for s in schedulers:
            await s.start()
        # A slow machine skips slots, so wait for the runs rather than for a fixed time.
        while (len(hits) < 4 or time.time() - began < 0.55) and time.time() - began < 30:
            await asyncio.sleep(0.01)
        for s in schedulers:
            await s.close()
        return hits, schedulers, time.time() - began

    hits, schedulers, window = asyncio.run(main())
    # Each slot is taken by exactly one worker and runs at most once. A taken slot can also end
    # without a run: on a slow machine the previous run may still hold the shared "running"
    # lock (that slot is skipped), and close() can stop a worker right after it took a slot.
    assert len(taken) == len(set(taken))
    skipped = sum(s.jobs["tick"].skipped for s in schedulers)
    assert len(hits) <= len(taken) <= len(hits) + skipped + len(schedulers)
    assert sum(s.jobs["tick"].runs for s in schedulers) == len(hits)
    # How many slots fall in the window depends on how fast the machine is, not on the workers.
    assert 4 <= len(hits) <= int(window / 0.1) + 1


def test_four_workers_run_on_start_once(tmp_path):
    async def main():
        hits = []
        schedulers = []
        for _ in range(4):
            s = Scheduler(lock=SQLiteLock(tmp_path / "s.db"))
            s.add(lambda: hits.append(1), Every(3600), name="warm", run_on_start=True)
            schedulers.append(s)
        for s in schedulers:
            await s.start()
        await asyncio.sleep(0.1)
        for s in schedulers:
            await s.close()
        return hits

    assert asyncio.run(main()) == [1]


class _FakeRedis:
    def __init__(self):
        self.data: dict[str, tuple[bytes, float]] = {}
        self.closed = False

    def _live(self, key):
        item = self.data.get(key)
        if item and item[1] <= time.time():
            del self.data[key]
            return None
        return item

    async def set(self, key, value, nx=False, px=None):
        if nx and self._live(key):
            return None
        self.data[key] = (value.encode(), time.time() + px / 1000)
        return True

    async def get(self, key):
        item = self._live(key)
        return item[0] if item else None

    async def pexpire(self, key, px):
        item = self._live(key)
        if item:
            self.data[key] = (item[0], time.time() + px / 1000)

    async def eval(self, script, numkeys, key, owner):
        item = self._live(key)
        if item and item[0] == owner.encode():
            del self.data[key]
            return 1
        return 0

    async def aclose(self):
        self.closed = True


def test_redis_lock_with_a_client():
    async def main():
        client = _FakeRedis()
        lock = RedisLock(client=client, prefix="p")
        assert await lock.acquire("k", "a", 10) and "p:k" in client.data
        assert not await lock.acquire("k", "b", 10)
        assert await lock.acquire("k", "a", 10)
        await lock.release("k", "b")
        assert "p:k" in client.data
        await lock.release("k", "a")
        assert "p:k" not in client.data
        await lock.close()
        assert not client.closed  # a client you pass stays yours
        await lock.release("k", "a")  # after close: nothing to do

    asyncio.run(main())
    with pytest.raises(TypeError):
        RedisLock()


def test_redis_lock_with_a_database_and_a_url(monkeypatch):
    class DB:
        client = None

    async def main():
        lock = RedisLock(database=DB())
        with pytest.raises(RuntimeError, match="isn't connected"):
            await lock.connect()
        DB.client = _FakeRedis()
        assert await lock.acquire("k", "a", 1)

        made = _FakeRedis()
        fake_module = type(sys)("redis.asyncio")
        fake_module.from_url = lambda url: made  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "redis.asyncio", fake_module)
        monkeypatch.setitem(sys.modules, "redis", type(sys)("redis"))
        by_url = RedisLock("redis://localhost")
        await by_url.connect()
        await by_url.connect()
        assert await by_url.acquire("k", "a", 1)
        await by_url.close()
        assert made.closed

    asyncio.run(main())


def test_a_failing_lock_skips_the_run_and_logs(caplog):
    class Broken:
        async def acquire(self, key, owner, ttl):
            raise ConnectionError("down")

        async def release(self, key, owner):
            raise ConnectionError("down")

    async def main():
        s = Scheduler(lock=Broken())
        ran = []
        s.add(lambda: ran.append(1), Every(0.03), name="j")
        await s.start()
        await asyncio.sleep(0.1)
        await s.stop()
        return ran

    with caplog.at_level("ERROR", logger="cheema.events"):
        assert asyncio.run(main()) == []
    assert any(getattr(r, "event", "") == "scheduler.lock_failed" for r in caplog.records)


def test_stop_cancels_runs_that_outlast_the_shutdown_timeout():
    async def main():
        s = Scheduler(shutdown_timeout=0.05)
        s.add(lambda: None, Every(3600), name="idle")

        async def forever():
            await asyncio.sleep(10)

        s.add(forever, Every(3600), name="forever", run_on_start=True)
        await s.start()
        await asyncio.sleep(0.02)
        began = time.perf_counter()
        await s.stop()
        return time.perf_counter() - began, s

    took, s = asyncio.run(main())
    assert took < 1 and s.jobs["forever"].last_status == "cancelled"


# -- the app ------------------------------------------------------------------------------------------


def test_app_starts_and_stops_its_scheduler():
    app = Cheema()
    hits = []

    @app.every(0.03)
    async def ping():
        hits.append(1)

    @app.cron("@daily", name="nightly")
    def nightly():
        pass

    async def main():
        await app._run_startup()
        await asyncio.sleep(0.15)
        running = app.schedulers["scheduler"].running
        await app._run_shutdown()
        return running

    assert asyncio.run(main()) is True
    assert len(hits) >= 2 and not app.schedulers["scheduler"].running
    assert set(app.schedulers["scheduler"].jobs) == {f"{__name__}.test_app_starts_and_stops_its_scheduler.<locals>.ping", "nightly"}


def test_add_scheduler_run_false_and_names():
    app = Cheema()
    s = app.add_scheduler(Scheduler(name="cron"), run=False)
    assert app.add_scheduler(s) is s  # adding the same one again only updates run
    assert app.add_scheduler(s, run=False) is s
    with pytest.raises(ValueError, match="already added"):
        app.add_scheduler(Scheduler(name="cron"))
    hits = []
    s.add(lambda: hits.append(1), Every(0.02), name="x")

    async def main():
        await app._run_startup()
        await asyncio.sleep(0.08)
        await app._run_shutdown()

    asyncio.run(main())
    assert hits == [] and app.every(60)(lambda: None)  # app.every uses the first scheduler added
    assert len(s.jobs) == 2


def test_actuator_scheduledtasks_metrics_and_prometheus():
    app = Cheema()
    s = app.add_scheduler(Scheduler(name="main"), run=False)
    s.add(lambda: None, Every(60), name='quote"d')
    app.add_actuator(include="*", auth=lambda req: req.headers.get("authorization") == "Bearer t")
    with TestClient(app) as client:
        assert client.get("/actuator/scheduledtasks").status_code in (401, 403)
        body = client.get("/actuator/scheduledtasks", headers={"Authorization": "Bearer t"}).json()
        job = body["schedulers"]["main"]["jobs"][0]
        assert job["name"] == 'quote"d' and job["trigger"] == {"type": "every", "seconds": 60.0}
        assert body["schedulers"]["main"]["lock"] == "memory" and body["schedulers"]["main"]["running"] is False
        metrics = client.get("/actuator/metrics", headers={"Authorization": "Bearer t"}).json()
        assert metrics["schedulers"]["main"]["jobs"][0]["runs"] == 0
        text = client.get("/actuator/prometheus", headers={"Authorization": "Bearer t"}).text
        assert 'cheema_scheduled_runs_total{scheduler="main",job="quote\\"d"} 0' in text
        assert "cheema_scheduled_failures_total" in text and "cheema_scheduled_skipped_total" in text
        links = client.get("/actuator", headers={"Authorization": "Bearer t"}).json()
        assert "scheduledtasks" in str(links)
        page = client.get("/actuator/admin").text
        assert 'scheduledtasks:"Scheduled"' in page


def test_worker_command_runs_schedulers(tmp_path, capsys):
    (tmp_path / "schedapp.py").write_text(
        "from cheema import Cheema, Scheduler\n"
        "app = Cheema()\n"
        "app.add_scheduler(Scheduler(name='cron'), run=False)\n"
        "@app.every(3600)\n"
        "def tick():\n"
        "    pass\n"
    )
    assert cli.main(["worker", "schedapp:app", "--app-dir", str(tmp_path), "--scheduler", "nope"]) == 1
    assert "no scheduler named nope" in capsys.readouterr().err
    assert cli.main(["worker", "schedapp:app", "--app-dir", str(tmp_path), "--burst"]) == 1  # burst needs a queue
    app = sys.modules["schedapp"].app
    started = []

    async def fake_main(app_, queues, names, *, burst, running=None):
        started.append((dict(app_._scheduler_run), running))
        return 0

    original = cli._worker_main
    cli._worker_main = fake_main
    try:
        assert cli.main(["worker", "schedapp:app", "--app-dir", str(tmp_path)]) == 0
    finally:
        cli._worker_main = original
    assert started == [({"cron": True}, ["scheduler cron"])]
    assert app is not None
    sys.modules.pop("schedapp", None)


# -- fixes found in the 1.1.0 release check ---------------------------------------------------------


def test_a_job_that_raises_its_own_timeout_error_is_a_failure():
    async def main():
        s = Scheduler()

        def job():
            raise TimeoutError("upstream took too long")

        s.add(job, Every(3600), name="t")
        return s, await s.run_now("t")

    s, status = asyncio.run(main())
    job = _by_name(s)["t"]
    assert status == "failed" and job["last_error"] == "TimeoutError: upstream took too long"


def test_two_runs_in_one_process_never_overlap():
    async def main():
        s = Scheduler()
        live, peak = [0], [0]

        async def job():
            live[0] += 1
            peak[0] = max(peak[0], live[0])
            await asyncio.sleep(0.05)
            live[0] -= 1

        s.add(job, Every(3600), name="once")
        return await asyncio.gather(s.run_now("once"), s.run_now("once"), s.run_now("once")), peak[0]

    statuses, peak = asyncio.run(main())
    assert peak == 1 and sorted(statuses) == ["skipped", "skipped", "succeeded"]


def test_a_timed_out_thread_still_counts_as_running_until_it_ends():
    async def main():
        s = Scheduler()
        live, peak = [0], [0]

        def job():
            live[0] += 1
            peak[0] = max(peak[0], live[0])
            time.sleep(0.2)
            live[0] -= 1

        s.add(job, Every(3600), name="slow", timeout=0.05)
        first = asyncio.create_task(s.run_now("slow"))
        await asyncio.sleep(0.1)  # timed out by now, but the thread is still working
        second = await s.run_now("slow")
        return await first, second, peak[0], s.jobs["slow"].running

    first, second, peak, running = asyncio.run(main())
    assert first == "timed_out" and second == "skipped" and peak == 1 and running == 0


def test_the_running_lock_is_refreshed_during_a_long_run(monkeypatch):
    import cheema.scheduler as mod

    monkeypatch.setattr(mod, "_renew_interval", lambda ttl: 0.01)

    async def main():
        s = Scheduler()
        taken = []
        real = s._take

        async def take(key, ttl):
            taken.append(key)
            return await real(key, ttl)

        s._take = take

        async def job():
            await asyncio.sleep(0.1)

        s.add(job, Every(3600), name="long")
        await s.run_now("long")
        return taken

    taken = asyncio.run(main())
    assert taken.count("running:long") >= 3
