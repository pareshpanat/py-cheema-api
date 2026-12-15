"""Durable job queue: memory, SQLite and Redis stores, retries, dead letters, replay and leases."""
import asyncio
import json
import time

import pytest

from cheema import (
    Cheema,
    InMemoryJobQueue,
    JobQueue,
    MemoryJobStore,
    RedisJobStore,
    RetryPolicy,
    SQLiteJobStore,
    TestClient,
)


def run(coro):
    return asyncio.run(coro)


class FakeRedis:
    """Just the Redis commands RedisJobStore uses, kept in dicts."""

    def __init__(self):
        self.kv = {}
        self.z = {}
        self.lists = {}

    async def get(self, key):
        return self.kv.get(key)

    async def set(self, key, value, nx=False):
        if nx and key in self.kv:
            return None
        self.kv[key] = value.encode() if isinstance(value, str) else value
        return True

    async def delete(self, key):
        return 1 if self.kv.pop(key, None) is not None else 0

    async def zadd(self, key, mapping):
        self.z.setdefault(key, {}).update(mapping)
        return len(mapping)

    async def zrem(self, key, member):
        return 1 if self.z.get(key, {}).pop(member, None) is not None else 0

    async def zcard(self, key):
        return len(self.z.get(key, {}))

    async def zrangebyscore(self, key, low, high, start=0, num=None):
        hi = float("inf") if high == "+inf" else float(high)
        items = sorted((s, m) for m, s in self.z.get(key, {}).items() if s <= hi)
        out = [m.encode() for _, m in items][start:]
        return out[:num] if num is not None else out

    async def zrevrange(self, key, start, stop):
        items = sorted(((s, m) for m, s in self.z.get(key, {}).items()), reverse=True)
        return [m.encode() for _, m in items][start: stop + 1]

    async def rpush(self, key, value):
        self.lists.setdefault(key, []).append(value.encode())
        return len(self.lists[key])

    async def lpop(self, key):
        items = self.lists.get(key) or []
        return items.pop(0) if items else None


def make_stores(tmp_path):
    return [
        ("memory", lambda: MemoryJobStore()),
        ("sqlite", lambda: SQLiteJobStore(str(tmp_path / "jobs.db"))),
        ("redis", lambda: RedisJobStore(client=FakeRedis())),
    ]


@pytest.fixture(params=["memory", "sqlite", "redis"])
def store_factory(request, tmp_path):
    return dict(make_stores(tmp_path))[request.param]


def test_jobs_run_retry_and_dead_letter(store_factory):
    queue = JobQueue(store_factory(), poll_interval=0.01)
    calls = []

    @queue.job("email")
    async def send(payload):
        calls.append(payload)
        return {"sent": payload}

    @queue.job()
    async def flaky(payload, job):
        if job.attempts < 2:
            raise RuntimeError("try again")
        return job.attempts

    @queue.job()
    def always_fails(payload):
        raise ValueError("broken")

    async def scenario():
        await queue.connect()
        try:
            a = await queue.enqueue("email", "ana@example.com")
            b = await queue.enqueue("flaky", None, retry=RetryPolicy(max_retries=2, base_delay=0))
            c = await queue.enqueue("always_fails", None, retry=RetryPolicy(max_retries=1, base_delay=0))
            ran = await queue.run_until_empty(timeout=5)
            assert ran >= 4
            assert (await queue.get_job(a)).status == "succeeded"
            assert (await queue.get_job(a)).result == {"sent": "ana@example.com"}
            job_b = await queue.get_job(b)
            assert job_b.status == "succeeded" and job_b.result == 2
            failed = await queue.failed_jobs()
            assert [j.id for j in failed] == [c] and failed[0].error == "broken" and failed[0].attempts == 2
            counts = await queue.counts()
            assert counts["succeeded"] == 2 and counts["failed"] == 1
            assert await queue.replay(c)
            assert not await queue.replay(c)
            assert (await queue.get_job(c)).status == "queued"
            stats = await queue.stats()
            assert stats["failed"] == 1 and stats["handlers"] == ["always_fails", "email", "flaky"]
        finally:
            await queue.close()

    run(scenario())
    assert calls == ["ana@example.com"]


def test_idempotency_and_unknown_handler(store_factory):
    queue = JobQueue(store_factory())
    queue.register("noop", lambda: None)

    async def scenario():
        await queue.connect()
        try:
            first = await queue.enqueue("noop", idempotency_key="k1")
            again = await queue.enqueue("noop", idempotency_key="k1")
            assert first == again
            assert len(await queue.jobs("queued")) == 1
            with pytest.raises(ValueError):
                await queue.enqueue("missing")
        finally:
            await queue.close()

    run(scenario())


def test_delayed_jobs_wait_until_due(store_factory):
    queue = JobQueue(store_factory())
    queue.register("later", lambda: "done")

    async def scenario():
        await queue.connect()
        try:
            job_id = await queue.enqueue("later", delay_seconds=60)
            assert not await queue.run_once()
            assert (await queue.get_job(job_id)).status == "queued"
        finally:
            await queue.close()

    run(scenario())


def test_expired_lease_is_claimed_again(store_factory):
    store = store_factory()

    async def scenario():
        from cheema.jobs import JobRecord

        await store.connect()
        try:
            now = time.time()
            await store.add(JobRecord(id="j1", name="x", payload=None, run_at=now - 1, retry_policy=RetryPolicy()))
            first = await store.claim("w1", now + 0.05, now)
            assert first.id == "j1" and first.attempts == 1
            assert await store.claim("w2", now + 30, now) is None
            assert await store.extend("j1", "w1", now + 0.1)
            later = now + 1
            second = await store.claim("w2", later + 30, later)
            assert second.id == "j1" and second.attempts == 2 and second.worker == "w2"
            second.status = "succeeded"
            assert not await store.complete(second, "w1")
            assert await store.complete(second, "w2")
            assert await store.prune(time.time() + 1) == 1
            assert await store.get("j1") is None
        finally:
            await store.close()

    run(scenario())


def test_job_lost_on_last_attempt_is_dead_lettered():
    store = MemoryJobStore()
    queue = JobQueue(store)
    queue.register("x", lambda: None)

    async def scenario():
        from cheema.jobs import JobRecord

        await queue.connect()
        await store.add(JobRecord(id="j", name="x", payload=None, run_at=0, retry_policy=RetryPolicy(max_retries=0), attempts=1))
        assert await queue.run_once()
        job = await queue.get_job("j")
        assert job.status == "failed" and "lease" in job.error

    run(scenario())


def test_sqlite_store_survives_reopen(tmp_path):
    path = str(tmp_path / "keep.db")

    async def scenario():
        q1 = JobQueue(SQLiteJobStore(path))
        q1.register("x", lambda: None)
        await q1.connect()
        job_id = await q1.enqueue("x", {"a": 1})
        await q1.close()
        q2 = JobQueue(SQLiteJobStore(path))
        q2.register("x", lambda payload: payload["a"])
        await q2.connect()
        assert (await q2.get_job(job_id)).payload == {"a": 1}
        assert await q2.run_until_empty() == 1
        assert (await q2.get_job(job_id)).result == 1
        await q2.close()

    run(scenario())
    with pytest.raises(ValueError):
        SQLiteJobStore(":memory:")


def test_redis_store_picks_up_redis_queue_adapter_jobs():
    redis = FakeRedis()
    queue = JobQueue(RedisJobStore(client=redis))
    got = []
    queue.register("report", lambda payload: got.append(payload))

    async def scenario():
        await queue.connect()
        await redis.rpush("cheema:jobs", json.dumps({"job_name": "report", "payload": {"m": 3}}))
        await redis.rpush("cheema:jobs", "not json")
        assert await queue.run_until_empty() == 1
        await queue.close()

    run(scenario())
    assert got == [{"m": 3}]


def test_workers_run_in_the_background_and_stop():
    queue = JobQueue(poll_interval=0.01, workers=2)
    seen = []
    queue.register("work", lambda payload: seen.append(payload))

    async def scenario():
        await queue.connect()
        await queue.start()
        assert queue.running
        for i in range(5):
            await queue.enqueue("work", i)
        for _ in range(100):
            if len(seen) == 5:
                break
            await asyncio.sleep(0.01)
        await queue.stop()
        assert not queue.running
        await queue.close()

    run(scenario())
    assert sorted(seen) == [0, 1, 2, 3, 4]


def test_app_job_queue_workers_and_status_route():
    app = Cheema()
    queue = app.add_job_queue(JobQueue(name="mail", poll_interval=0.01))
    sent = []
    queue.register("send", lambda payload: sent.append(payload))
    app.add_status_route()

    @app.post("/send")
    async def send():
        return {"id": await app.job_queues["mail"].enqueue("send", "hi")}

    @app.get("/wait")
    async def wait_for_job():
        # the workers run on the app's event loop, so wait on that loop for the job to finish
        for _ in range(200):
            if sent:
                break
            await asyncio.sleep(0.01)
        return {"sent": len(sent)}

    with TestClient(app) as client:
        client.post("/send")
        assert client.get("/wait").json() == {"sent": 1}
        status = client.get("/admin/status").json()
        assert status["job_queues"]["mail"]["succeeded"] == 1
    assert sent == ["hi"] and not queue.running


def test_app_job_queue_without_workers():
    app = Cheema()
    queue = app.add_job_queue(JobQueue(), workers=False)
    with TestClient(app):
        assert not queue.running


def test_in_memory_queue_failed_jobs_and_replay():
    queue = InMemoryJobQueue()

    async def boom(payload):
        raise RuntimeError("x")

    queue.register("boom", boom)

    async def scenario():
        job_id = await queue.enqueue("boom")
        await queue.start()
        await queue.join(timeout=2)
        await queue.stop()
        assert [j.id for j in queue.failed_jobs()] == [job_id]
        assert await queue.replay(job_id)
        assert not await queue.replay("missing")

    run(scenario())
