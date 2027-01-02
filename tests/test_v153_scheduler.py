"""Scheduler: locks that fit the run, the server's own zone, cancelled callers and jobs that hand back a coroutine."""
from __future__ import annotations

import asyncio
import sqlite3
import sys
import textwrap
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from cheema import (
    Cron,
    CronExpression,
    Every,
    MemoryLock,
    Scheduler,
    SQLiteLock,
    jobstore,
)

UTC = timezone.utc


class Recording(MemoryLock):
    def __init__(self):
        super().__init__()
        self.taken = {}

    async def acquire(self, key, owner, ttl):
        ok = await super().acquire(key, owner, ttl)
        if ok:
            self.taken[key] = ttl
        return ok


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 20))


# --- locks ---------------------------------------------------------------------------------------


def test_a_slots_lock_outlives_the_longest_jitter():
    async def main():
        lock = Recording()
        s = Scheduler(lock=lock, misfire_grace=500)
        job = s.add(lambda: None, Cron("0 2 * * *"), name="nightly", jitter=1800)
        plain = Scheduler(lock=lock)
        every = plain.add(lambda: None, Every(1000), name="every")
        await s._run(job, 1000.0)
        await plain._run(every, 1000.0)
        return lock.taken

    taken = run(main())
    assert taken["slot:nightly:1000000"] >= 1800 + 500
    assert taken["slot:every:1000000"] == 2000  # as before


def test_the_running_lock_is_short_whatever_the_interval():
    async def main():
        lock = Recording()
        s = Scheduler(lock=lock)
        s.add(lambda: None, Every(86400), name="daily")
        s.add(lambda: None, Every(86400), name="slow", timeout=3600)
        await s.run_now("daily")
        await s.run_now("slow")
        return lock.taken

    taken = run(main())
    assert taken == {"running:daily": 60.0, "running:slow": 60.0}


def test_only_a_name_of_its_own_goes_into_a_schedulers_keys():
    async def main():
        lock = Recording()
        for name in ("scheduler", "mail"):
            s = Scheduler(lock=lock, name=name)
            s.add(lambda: None, Every(10), name="cleanup")
            assert await s._run(s.jobs["cleanup"], 10.0) == "succeeded"
        return sorted(lock.taken)

    assert run(main()) == ["mail:running:cleanup", "mail:slot:cleanup:10000", "running:cleanup", "slot:cleanup:10000"]


def test_plain_functions_that_fill_the_thread_pool_do_not_block_the_sqlite_lock(tmp_path):
    async def main():
        lock = SQLiteLock(tmp_path / "s.db")
        await lock.connect()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        busy = [loop.run_in_executor(None, release.wait, 5) for _ in range(40)]
        began = time.perf_counter()
        assert await lock.acquire("k", "a", 10)
        took = time.perf_counter() - began
        release.set()
        await asyncio.gather(*busy)
        await lock.close()
        return took

    assert run(main()) < 1


def test_opening_a_sqlite_file_waits_for_another_process(tmp_path, monkeypatch):
    real, tries = sqlite3.connect, []

    class Busy:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, *args):
            if "journal_mode" in sql and len(tries) < 3:
                raise sqlite3.OperationalError("database is locked")
            return self.conn.execute(sql, *args)

        def close(self):
            self.conn.close()

    def connect(*args, **kwargs):
        tries.append(1)
        return Busy(real(*args, **kwargs))

    monkeypatch.setattr(jobstore.sqlite3, "connect", connect)
    jobstore.open_sqlite(str(tmp_path / "a.db"), 5.0, "CREATE TABLE t (a)").close()
    assert len(tries) == 3
    tries.clear()
    with pytest.raises(sqlite3.OperationalError, match="locked"):  # but not for ever
        jobstore.open_sqlite(str(tmp_path / "b.db"), 0.0)
    with pytest.raises(sqlite3.OperationalError):  # and not for other errors
        jobstore.open_sqlite(str(tmp_path / "missing" / "c.db"), 5.0)


# --- runs ----------------------------------------------------------------------------------------


def test_a_thread_whose_caller_was_cancelled_still_counts_as_running():
    async def main():
        lock = MemoryLock()
        s, other = Scheduler(lock=lock), Scheduler(lock=lock)
        release, runs = threading.Event(), []

        def job():
            runs.append(1)
            release.wait(5)

        for sched in (s, other):
            sched.add(job, Every(3600), name="report")
        caller = asyncio.ensure_future(s.run_now("report"))
        while not runs:
            await asyncio.sleep(0.01)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        again = await s.run_now("report"), await other.run_now("report")
        running = s.jobs["report"].info()["running"]
        release.set()
        while s.jobs["report"].running:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0)
        after = await other.run_now("report"), await s.run_now("report")
        return again, running, after, len(runs)

    again, running, after, runs = run(main())
    assert again == ("skipped", "skipped") and running is True
    assert after == ("succeeded", "succeeded") and runs == 3


def test_closing_does_not_wait_for_a_thread_that_goes_on():
    async def main():
        s = Scheduler(shutdown_timeout=0.05)
        release = threading.Event()
        s.add(lambda: release.wait(5) and None, Every(3600), name="slow", run_on_start=True)
        await s.start()
        while not s.jobs["slow"].running:
            await asyncio.sleep(0.01)
        began = time.perf_counter()
        await s.close()
        took = time.perf_counter() - began
        await asyncio.sleep(0)
        left = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        release.set()
        return took, s.jobs["slow"].last_status, s.jobs["slow"].running, [t for t in left if "wait_for" not in repr(t)]

    took, status, running, left = run(main())
    assert took < 1 and status == "cancelled" and running == 0 and left == []


def test_a_cancelled_error_from_inside_a_job_is_a_failure():
    async def main():
        s = Scheduler()

        async def job():
            task = asyncio.ensure_future(asyncio.sleep(10))
            await asyncio.sleep(0)
            task.cancel()
            await task

        s.add(job, Every(3600), name="j")
        return await s.run_now("j"), s.jobs["j"].last_error, s.jobs["j"].failures

    status, error, failures = run(main())
    assert status == "failed" and "CancelledError" in error and failures == 1


def test_timeout_covers_a_coroutine_that_a_plain_callable_returns():
    async def main():
        s, done = Scheduler(), []

        async def refresh(seconds):
            await asyncio.sleep(seconds)
            done.append(seconds)

        s.add(lambda: refresh(5), Every(3600), name="slow", timeout=0.05)
        s.add(lambda: refresh(0), Every(3600), name="quick", timeout=5)
        s.add(lambda: refresh(0.01), Every(3600), name="no limit")

        async def hands_back():
            return refresh(0.02)

        s.add(hands_back, Every(3600), name="async")
        began = time.perf_counter()
        statuses = [await s.run_now(n) for n in ("slow", "quick", "no limit", "async")]
        return statuses, done, time.perf_counter() - began

    statuses, done, took = run(main())
    assert statuses == ["timed_out", "succeeded", "succeeded", "succeeded"] and done == [0, 0.01, 0.02] and took < 2


def test_a_paused_job_does_not_run_at_start():
    async def main():
        s, ran = Scheduler(), []
        s.add(lambda: ran.append("paused"), Every(3600), name="paused", run_on_start=True)
        s.add(lambda: ran.append("on"), Every(3600), name="on", run_on_start=True)
        s.pause("paused")
        await s.start()
        await asyncio.sleep(0.05)
        await s.close()
        return ran

    assert run(main()) == ["on"]


@pytest.mark.skipif(sys.version_info < (3, 14), reason="deferred annotations are Python 3.14+")
def test_a_job_annotated_with_a_type_checking_name_can_be_added():
    space = {"__name__": "jobs_of_someone"}
    source = textwrap.dedent("""
        def job(limit: OnlyForTheTypeChecker = None): ...
        def needs(limit: OnlyForTheTypeChecker): ...
    """)
    exec(compile(source, "jobs", "exec", dont_inherit=True), space)  # this file's __future__ import would make text of them
    s = Scheduler()
    s.add(space["job"], Every(10))
    with pytest.raises(TypeError, match="limit"):
        s.add(space["needs"], Every(10))


# --- cron ----------------------------------------------------------------------------------------


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="no time.tzset here")
@pytest.mark.parametrize("zone", ["America/New_York", "Australia/Lord_Howe", "UTC"])
def test_local_follows_the_clock_changes(monkeypatch, zone):
    monkeypatch.setenv("TZ", zone)
    time.tzset()
    try:
        for line in ("0 9 * * *", "30 2 * * *", "30 1 * * *"):
            local, named = CronExpression(line, "local"), CronExpression(line, zone)
            t = datetime(2027, 1, 1, tzinfo=UTC)
            for _ in range(366):
                t = named.next_after(t)
                assert local.next_after(t - timedelta(hours=1)) == named.next_after(t - timedelta(hours=1))
                assert local.next_after(t - timedelta(minutes=1)) == t
        assert local.timezone == "local"
    finally:
        monkeypatch.undo()
        time.tzset()


def test_a_step_of_one_is_no_restriction():
    def days(line):
        c, t, out = CronExpression(line), datetime(2027, 1, 1, tzinfo=UTC), []
        for _ in range(6):
            t = c.next_after(t)
            out.append(t.day)
        return out

    assert days("0 9 */1 * mon-fri") == days("0 9 * * mon-fri")
    assert days("0 9 5,6 * */1") == days("0 9 5,6 * *")
    assert days("0 9 */2 * mon") == [1, 3, 4, 5, 7, 9]  # a real step counts as set: either day field matches
