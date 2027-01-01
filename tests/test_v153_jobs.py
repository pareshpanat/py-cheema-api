"""Job queues: cancelled handlers, leases, shared stores, results that can't be saved and old jobs."""
import asyncio
import json
import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest

from cheema import (
    CeleryQueueAdapter,
    InMemoryJobQueue,
    JobQueue,
    MemoryJobStore,
    RedisJobStore,
    RedisQueueAdapter,
    RetryPolicy,
    RQQueueAdapter,
    SQLiteJobStore,
)
from cheema.jobs import JobRecord
from tests.test_job_store import FakeRedis


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 20))


def events(caplog):
    return [getattr(r, "event", "") for r in caplog.records]


@pytest.fixture(params=["memory", "sqlite", "redis"])
def make_store(request, tmp_path):
    """Opens the same jobs each time it is called, like a second process would."""
    memory, redis = MemoryJobStore(), FakeRedis()
    return {
        "memory": lambda: memory,
        "sqlite": lambda: SQLiteJobStore(str(tmp_path / "jobs.db")),
        "redis": lambda: RedisJobStore(client=redis),
    }[request.param]


async def awaits_a_cancelled_task(payload):
    task = asyncio.ensure_future(asyncio.sleep(10))
    await asyncio.sleep(0)
    task.cancel()
    await task


# --- handlers that end in CancelledError -------------------------------------------------------


def test_a_cancelled_error_from_inside_a_handler_is_a_failure():
    async def scenario():
        queue, seen = JobQueue(poll_interval=0.01), []
        queue.register("bad", awaits_a_cancelled_task)
        queue.register("ok", lambda payload: seen.append(payload))
        await queue.start()
        bad = await queue.enqueue("bad")
        await queue.enqueue("ok", 1)
        for _ in range(200):
            if seen:
                break
            await asyncio.sleep(0.01)
        job = await queue.get_job(bad)
        await queue.close()
        return seen, job.status, job.error

    seen, status, error = run(scenario())
    assert seen == [1] and status == "failed" and "CancelledError" in error


def test_the_in_memory_queue_survives_a_cancelled_error_too():
    async def scenario():
        queue, seen = InMemoryJobQueue(), []
        queue.register("bad", awaits_a_cancelled_task)
        queue.register("ok", lambda payload: seen.append(payload))
        bad = await queue.enqueue("bad")
        await queue.enqueue("ok", 1)
        await queue.start()
        await queue.join(timeout=2)
        await queue.stop()
        return seen, queue.get_job(bad).status

    assert run(scenario()) == ([1], "failed")


def test_stopping_still_cancels_a_job_and_keeps_its_lease():
    async def scenario():
        queue = JobQueue(poll_interval=0.01, stop_timeout=0.05)
        started = asyncio.Event()

        async def slow(payload):
            started.set()
            await asyncio.sleep(10)

        queue.register("slow", slow)
        job_id = await queue.enqueue("slow")
        await queue.start()
        await started.wait()
        await queue.stop()
        return (await queue.get_job(job_id)).status

    assert run(scenario()) == "running"


# --- leases ------------------------------------------------------------------------------------


def test_an_error_while_renewing_a_lease_is_tried_again(caplog):
    class Flaky(MemoryJobStore):
        calls = 0

        async def extend(self, job_id, worker, lease_until):
            self.calls += 1
            if self.calls == 1:
                raise ConnectionError("blip")
            return await super().extend(job_id, worker, lease_until)

    async def scenario():
        store = Flaky()
        queue = JobQueue(store, lease_seconds=0.3)

        async def slow(payload, job):
            await asyncio.sleep(0.4)  # longer than the lease

        queue.register("slow", slow)
        await queue.enqueue("slow")
        running = asyncio.ensure_future(queue.run_once())
        await asyncio.sleep(0.35)
        again = await store.claim("other", time.time() + 1, time.time())
        await running
        return store.calls, again

    with caplog.at_level(logging.WARNING, logger="cheema.events"):
        calls, again = run(scenario())
    assert calls >= 2 and again is None
    assert "job.lease_not_renewed" in events(caplog)


def test_plain_handlers_that_fill_the_thread_pool_do_not_block_the_sqlite_store(tmp_path):
    async def scenario():
        store = SQLiteJobStore(str(tmp_path / "jobs.db"))
        await store.connect()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        busy = [loop.run_in_executor(None, release.wait, 5) for _ in range(40)]
        began = time.perf_counter()
        await store.counts()
        took = time.perf_counter() - began
        release.set()
        await asyncio.gather(*busy)
        await store.close()
        with pytest.raises(RuntimeError, match="isn't connected"):
            await store.counts()
        await store.connect()  # and it opens again
        counts = await store.counts()
        await store.close()
        return took, counts

    took, counts = run(scenario())
    assert took < 1 and counts["queued"] == 0


# --- queues that share a store -----------------------------------------------------------------


def test_queues_on_one_store_leave_each_others_jobs_alone(make_store, caplog):
    async def scenario():
        mail, reports = JobQueue(make_store(), name="mail"), JobQueue(make_store(), name="reports")
        sent, built = [], []
        mail.register("send", lambda payload: sent.append(payload))
        reports.register("build", lambda payload: built.append(payload))
        for i in range(12):
            await mail.enqueue("send", i)
        await reports.enqueue("build", "r")
        first = await reports.run_until_empty()
        waiting = (await mail.counts())["queued"]
        second = await mail.run_until_empty()
        failed = await mail.failed_jobs()
        await mail.close()
        await reports.close()
        return first, waiting, second, sorted(sent), built, failed

    with caplog.at_level(logging.WARNING, logger="cheema.events"):
        assert run(scenario()) == (1, 12, 12, list(range(12)), ["r"], [])
    assert events(caplog).count("job.no_handler") == 1  # said once, not for each job


def test_an_expired_lease_of_another_queue_is_left_to_that_queue(make_store):
    async def scenario():
        mail, reports = JobQueue(make_store(), lease_seconds=0.05), JobQueue(make_store())
        ran = []
        mail.register("send", lambda payload: ran.append(payload))
        reports.register("build", lambda payload: None)
        await mail.connect()
        job_id = await mail.enqueue("send", 1, retry=RetryPolicy(max_retries=2))
        await mail.store.claim("dead worker", time.time() + 0.01, time.time(), ("send",))
        await asyncio.sleep(0.05)
        assert not await reports.run_once()
        assert await mail.run_once()
        job = await mail.get_job(job_id)
        await mail.close()
        await reports.close()
        return ran, job.status, job.attempts

    assert run(scenario()) == ([1], "succeeded", 2)


def test_a_job_nobody_handles_for_a_week_ends_on_the_failed_list(make_store):
    async def scenario():
        queue = JobQueue(make_store())
        queue.register("known", lambda: None)
        await queue.connect()
        now, week = time.time(), 8 * 86400
        await queue.store.add(JobRecord(id="old", name="gone", payload=None, run_at=now - week, retry_policy=RetryPolicy(), created_at=now - week, updated_at=now - week))
        await queue.store.add(JobRecord(id="new", name="gone", payload=None, run_at=0, retry_policy=RetryPolicy()))
        ran = await queue.run_until_empty()
        failed = [(j.id, j.error) for j in await queue.failed_jobs()]
        status = (await queue.get_job("new")).status
        await queue.close()
        return ran, failed, status

    ran, failed, status = run(scenario())
    assert ran == 1 and failed == [("old", "no handler registered for 'gone'")] and status == "queued"


def test_a_store_with_the_older_claim_signature_still_works():
    class Older(MemoryJobStore):
        async def claim(self, worker, lease_until, now):
            return await super().claim(worker, lease_until, now)

    async def scenario():
        queue, seen = JobQueue(Older()), []
        queue.register("x", lambda payload: seen.append(payload))
        await queue.enqueue("x", 1)
        await queue.store.add(JobRecord(id="other", name="other", payload=None, run_at=0, retry_policy=RetryPolicy()))
        await queue.run_until_empty()
        return seen, [j.id for j in await queue.failed_jobs()]

    assert run(scenario()) == ([1], ["other"])


# --- what is saved -----------------------------------------------------------------------------


@pytest.mark.parametrize("result", [{("a", 1): 2}, "\ud800"])
def test_a_result_that_cannot_be_saved_does_not_run_the_job_again(make_store, caplog, result):
    async def scenario():
        queue, runs = JobQueue(make_store(), lease_seconds=0.05), []

        def work(payload):
            runs.append(1)
            return result

        queue.register("work", work)
        job_id = await queue.enqueue("work", retry=RetryPolicy(max_retries=3))
        await queue.run_until_empty()
        await asyncio.sleep(0.06)
        await queue.run_until_empty()
        job = await queue.get_job(job_id)
        await queue.close()
        return len(runs), job.status, job.result, queue.store.kind

    with caplog.at_level(logging.WARNING, logger="cheema.events"):
        runs, status, saved, kind = run(scenario())
    assert runs == 1 and status == "succeeded"
    if kind != "memory":
        assert saved is None and "job.result_dropped" in events(caplog)


def test_an_error_text_that_is_not_valid_unicode_is_saved(make_store):
    async def scenario():
        queue = JobQueue(make_store())

        def fails(payload):
            raise ValueError("bad name \ud800")

        queue.register("fails", fails)
        await queue.enqueue("fails")
        await queue.run_until_empty()
        jobs = await queue.failed_jobs()
        await queue.close()
        return jobs

    jobs = run(scenario())
    assert len(jobs) == 1 and jobs[0].error.startswith("bad name")


def test_an_enqueue_that_failed_leaves_its_key_free(make_store):
    async def scenario():
        queue, charged = JobQueue(make_store()), []
        queue.register("charge", lambda payload: charged.append(payload))
        if queue.store.kind != "memory":  # which keeps the payload as it is
            with pytest.raises(TypeError):
                await queue.enqueue("charge", {("a", 1): 2}, idempotency_key="order-7")
        job_id = await queue.enqueue("charge", {"order": 7}, idempotency_key="order-7")
        assert await queue.enqueue("charge", {"order": 7}, idempotency_key="order-7") == job_id
        await queue.run_until_empty()
        job = await queue.get_job(job_id)
        await queue.close()
        return charged, job.status

    assert run(scenario()) == ([{"order": 7}], "succeeded")


@dataclass
class Item:
    id: int
    at: datetime


def test_dataclasses_are_saved_as_objects(tmp_path):
    async def scenario():
        queue, seen = JobQueue(SQLiteJobStore(str(tmp_path / "j.db"))), []
        queue.register("x", lambda payload: seen.append(payload))
        await queue.enqueue("x", {"item": Item(1, datetime(2027, 1, 1))})
        await queue.run_until_empty()
        await queue.close()
        return seen

    assert run(scenario()) == [{"item": {"id": 1, "at": "2027-01-01 00:00:00"}}]


def test_a_burst_removes_old_jobs(make_store):
    async def scenario():
        queue = JobQueue(make_store(), keep_succeeded=3600)
        queue.register("x", lambda: None)
        await queue.connect()
        old = time.time() - 7200
        await queue.store.add(JobRecord(id="old", name="x", payload=None, run_at=old, retry_policy=RetryPolicy(), created_at=old, updated_at=old))
        job = await queue.store.claim(queue.worker_id, time.time() + 9, time.time())
        job.status, job.updated_at = "succeeded", old
        assert await queue.store.complete(job, queue.worker_id)
        new = await queue.enqueue("x")
        await queue.run_until_empty()
        left = await queue.get_job("old"), (await queue.get_job(new)).status
        await queue.close()
        return left

    assert run(scenario()) == (None, "succeeded")


def test_redis_prune_goes_on_past_a_thousand_jobs():
    async def scenario():
        store = RedisJobStore(client=FakeRedis())
        await store.connect()
        for i in range(1500):
            await store._save(JobRecord(id=str(i), name="x", payload=None, run_at=0, retry_policy=RetryPolicy(), status="succeeded", idempotency_key=f"k{i}"))
            await store.client.zadd(store._k("succeeded"), {str(i): 1.0})
        return await store.prune(5.0), store.client.kv

    assert run(scenario()) == (1500, {})


# --- the in-memory queue -----------------------------------------------------------------------


def test_the_in_memory_queue_forgets_the_oldest_finished_jobs():
    async def scenario():
        queue = InMemoryJobQueue(keep_finished=2)
        queue.register("x", lambda: None)

        def fails():
            raise ValueError("no")

        queue.register("fails", fails)
        await queue.start()
        failed = await queue.enqueue("fails")
        ids = []
        for i in range(4):
            ids.append(await queue.enqueue("x", idempotency_key=f"k{i}"))
            await queue.join(timeout=2)
        again = await queue.enqueue("x", idempotency_key="k3")
        await queue.stop()
        return [queue.get_job(i) is not None for i in ids], again == ids[3], [j.id for j in queue.failed_jobs()] == [failed]

    assert run(scenario()) == ([False, False, True, True], True, True)
    assert InMemoryJobQueue().keep_finished == 100_000
    with pytest.raises(ValueError):
        InMemoryJobQueue(keep_finished=-1)


def test_backoff_after_very_many_attempts_is_the_longest_delay():
    assert RetryPolicy(max_retries=5000).next_delay(5000) == 60.0
    assert RetryPolicy(base_delay=0).next_delay(5000) == 0.0
    assert [RetryPolicy().next_delay(n) for n in (1, 2, 3)] == [1.0, 2.0, 4.0]


# --- adapters ----------------------------------------------------------------------------------


def test_rq_delays_and_schedules_with_its_own_methods():
    calls = []

    class Queue:  # the signatures of rq.Queue
        def enqueue_call(self, func, args=None, kwargs=None, job_id=None, at_front=False):
            calls.append(("now", kwargs, job_id))

        def enqueue_in(self, time_delta, func, *args, **kwargs):
            calls.append(("in", time_delta, func, kwargs))

        def enqueue_at(self, datetime, f, *args, **kwargs):
            calls.append(("at", datetime, f, kwargs))

    async def scenario():
        rq, when = RQQueueAdapter(Queue()), datetime(2030, 1, 1, tzinfo=timezone.utc)
        await rq.enqueue(print, 1, idempotency_key="k")
        await rq.enqueue(print, 1, delay_seconds=0)
        await rq.enqueue(print, 1, delay_seconds=30, idempotency_key="k")
        await rq.enqueue(print, 1, run_at=when)
        await rq.enqueue(print, 1, run_at=when.timestamp())
        return when

    when = run(scenario())
    assert calls == [
        ("now", {"payload": 1}, "k"),
        ("now", {"payload": 1}, None),
        ("in", timedelta(seconds=30), print, {"kwargs": {"payload": 1}, "job_id": "k"}),
        ("at", when, print, {"kwargs": {"payload": 1}}),
        ("at", when, print, {"kwargs": {"payload": 1}}),
    ]


def test_adapters_take_a_timestamp():
    redis, sent = FakeRedis(), []

    class Celery:
        def send_task(self, name, **options):
            sent.append(options)

    async def scenario():
        when = time.time() + 3600
        await RedisQueueAdapter(redis).enqueue("x", 1, run_at=when)
        await CeleryQueueAdapter(Celery()).enqueue("x", 1, run_at=when)
        naive = datetime(2030, 1, 1)
        await RedisQueueAdapter(redis, list_name="other").enqueue("x", 1, run_at=naive)
        body = json.loads(redis.lists["cheema:jobs"][0])
        assert abs(datetime.fromisoformat(body["run_at"]).timestamp() - when) < 0.001
        assert abs(sent[0]["eta"].timestamp() - when) < 0.001
        assert json.loads(redis.lists["other"][0])["run_at"] == naive.isoformat()
        queue = JobQueue(RedisJobStore(client=redis))
        queue.register("x", lambda payload: None)
        return await queue.run_once()

    assert run(scenario()) is False  # an hour too early
