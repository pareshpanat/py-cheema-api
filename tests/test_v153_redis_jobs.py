"""RedisJobStore on a real Redis: every move of a job is one step. Skipped when no Redis answers."""
import asyncio
import json
import os
import time
import uuid

import pytest

from cheema import JobQueue, RedisJobStore, RedisQueueAdapter, RetryPolicy

redis_asyncio = pytest.importorskip("redis.asyncio")
URL = os.environ.get("CHEEMA_TEST_REDIS", "redis://127.0.0.1:6379/0")


def with_redis(scenario):
    """Run ``scenario(client, prefix)`` and remove its keys."""

    async def main():
        client = redis_asyncio.from_url(URL, socket_connect_timeout=0.5)
        prefix = f"cheema-test:{uuid.uuid4().hex[:8]}"
        try:
            await client.ping()
        except Exception as exc:
            await client.aclose()
            return pytest.skip.Exception(f"no Redis at {URL}: {exc}")
        try:
            return await asyncio.wait_for(scenario(client, prefix), 20)
        finally:
            async for key in client.scan_iter(f"{prefix}*", count=1000):
                await client.delete(key)
            await client.aclose()

    result = asyncio.run(main())
    if isinstance(result, pytest.skip.Exception):
        raise result
    return result


class Dies:
    """A client whose connection is lost for good after its ``n``-th command was answered."""

    def __init__(self, client, n):
        self.client, self.left = client, n

    def __getattr__(self, name):
        command = getattr(self.client, name)

        async def call(*args, **kwargs):
            if self.left <= 0:
                raise ConnectionError("gone")
            self.left -= 1
            return await command(*args, **kwargs)

        return call


@pytest.mark.parametrize("keep_old_entry", [False, True])
def test_a_worker_lost_at_any_command_loses_no_job(keep_old_entry):
    async def scenario(client, prefix):
        for n in range(12):
            p = f"{prefix}:{n}"
            ran = []
            queue = JobQueue(RedisJobStore(client=client, prefix=p, adapter_list=f"{p}:list"))
            queue.register("x", lambda payload: ran.append(payload))
            await queue.enqueue("x", 1, retry=RetryPolicy(max_retries=5))
            await RedisQueueAdapter(client, list_name=f"{p}:list").enqueue("x", 2)
            if keep_old_entry:  # the lease of a worker that died ran out
                await queue.store.claim("dead", time.time() - 1, time.time())
            dying = JobQueue(RedisJobStore(client=Dies(client, n), prefix=p, adapter_list=f"{p}:list"), lease_seconds=0.01)
            dying.register("x", lambda payload: None)
            try:
                await dying.run_once()
            except ConnectionError:
                pass
            await asyncio.sleep(0.02)
            await queue.run_until_empty()
            counts = await queue.counts()
            assert sum(counts.values()) == 2, (n, counts)
            assert counts["queued"] == counts["running"] == 0, (n, counts)
            assert await client.llen(f"{p}:list") == 0

    with_redis(scenario)


def test_a_failed_enqueue_does_not_use_up_its_key():
    async def scenario(client, prefix):
        queue = JobQueue(RedisJobStore(client=client, prefix=prefix, adapter_list=None))
        queue.register("x", lambda payload: payload)
        with pytest.raises(TypeError):
            await queue.enqueue("x", {("a", 1): 1}, idempotency_key="order-7")
        ids = await asyncio.gather(*(queue.enqueue("x", i, idempotency_key="order-7") for i in range(20)))
        assert len(set(ids)) == 1 and (await queue.get_job(ids[0])).status == "queued"
        assert (await queue.counts())["queued"] == 1

    with_redis(scenario)


def test_a_job_finished_after_its_lease_ran_out_is_not_run_again():
    async def scenario(client, prefix):
        store = RedisJobStore(client=client, prefix=prefix, adapter_list=None)
        queue = JobQueue(store)
        queue.register("x", lambda payload: None)
        await queue.enqueue("x", 1, retry=RetryPolicy(max_retries=5))
        now = time.time()
        job = await store.claim("slow", now - 1, now)  # its lease is over already
        other = JobQueue(store)
        other.register("something else", lambda: None)
        assert not await other.run_once()  # puts the expired job back in the queue
        assert await store.extend(job.id, "slow", now + 30)  # nobody took it yet
        assert not await queue.run_once()
        job.status = "succeeded"
        assert await store.complete(job, "slow") and not await store.complete(job, "slow")
        assert not await store.extend(job.id, "slow", now + 60)
        assert await queue.counts() == {"queued": 0, "running": 0, "succeeded": 1, "failed": 0}

    with_redis(scenario)


def test_a_late_lease_renewal_cannot_bring_a_finished_job_back():
    async def scenario(client, prefix):
        store = RedisJobStore(client=client, prefix=prefix, adapter_list=None)
        queue = JobQueue(store)
        queue.register("x", lambda payload: None)
        await queue.enqueue("x")
        now = time.time()
        job = await store.claim("w", now + 30, now)
        read = store._read

        async def finish_first(job_id):
            raw, current = await read(job_id)
            store._read = read
            job.status = "succeeded"
            assert await store.complete(job, "w")
            return raw, current

        store._read = finish_first
        assert not await store.extend(job.id, "w", now + 60)
        assert (await store.get(job.id)).status == "succeeded"
        assert (await store.counts())["running"] == 0

    with_redis(scenario)


def test_bad_entries_on_the_adapter_list_are_passed_over():
    async def scenario(client, prefix):
        entries = f"{prefix}:list"
        await client.rpush(entries, "", "not json", "[1]", '{"payload": 1}', "[" * 100_000, '{"job_name": "x", "payload": "\\ud800"}', '{"job_name": "x", "payload": 7}')
        queue, seen = JobQueue(RedisJobStore(client=client, prefix=prefix, adapter_list=entries)), []
        queue.register("x", lambda payload: seen.append(payload))
        await queue.run_until_empty()
        assert seen == [7] and await client.llen(entries) == 0

    with_redis(scenario)


def test_a_long_line_of_another_queues_jobs_is_passed():
    async def scenario(client, prefix):
        mail, reports = (JobQueue(RedisJobStore(client=client, prefix=prefix, adapter_list=None)) for _ in range(2))
        mail.register("send", lambda payload: None)
        reports.register("build", lambda payload: built.append(payload))
        built = []
        for i in range(1100):
            await mail.enqueue("send", i)
        await reports.enqueue("build", 1)
        assert await reports.run_until_empty() == 1 and built == [1]
        assert (await mail.counts())["queued"] == 1100

    with_redis(scenario)


def test_without_scripts_the_steps_run_one_by_one(caplog):
    class NoScripts:
        def __init__(self, client):
            self.client = client

        def __getattr__(self, name):
            return getattr(self.client, name)

        async def eval(self, *args):
            raise RuntimeError("this user has no permissions to run the 'eval' command")

    async def scenario(client, prefix):
        queue = JobQueue(RedisJobStore(client=NoScripts(client), prefix=prefix, adapter_list=f"{prefix}:list"), lease_seconds=0.2)
        seen = []

        async def work(payload):
            seen.append(payload)
            await asyncio.sleep(0.1)
            if payload == "bad":
                raise ValueError("no")

        queue.register("x", work)
        first = await queue.enqueue("x", 1, idempotency_key="k")
        assert await queue.enqueue("x", 2, idempotency_key="k") == first
        bad = await queue.enqueue("x", "bad")
        await client.rpush(f"{prefix}:list", json.dumps({"job_name": "x", "payload": 3}))
        await queue.run_until_empty()
        await queue.run_until_empty()
        assert sorted(map(str, seen)) == ["1", "3", "bad"]
        assert await queue.counts() == {"queued": 0, "running": 0, "succeeded": 2, "failed": 1}
        assert await queue.replay(bad) and not await queue.replay(bad)

    with_redis(scenario)
