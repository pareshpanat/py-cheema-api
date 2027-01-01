"""Jobs, schedules, broadcasts and brokers, with workers that are killed and connections that end."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Iterator

from tools.release_check.common import (
    POSTGRES,
    RABBITMQ,
    REDIS,
    WebSocketClient,
    background,
    cheema,
    environment,
    need,
    need_server,
    open_stream,
    read_until,
    start_server,
    stop,
    wait_until,
    write_app,
)


def lines(path: Path) -> list[str]:
    return path.read_text().split("\n")[:-1] if path.exists() else []


@contextlib.contextmanager
def redis_prefix() -> Iterator[str]:
    """A prefix of our own in a Redis that answers. Its keys are removed at the end."""
    redis = need("redis")
    need_server(REDIS, "CHEEMA_TEST_REDIS")
    prefix = f"cheema_check:{uuid.uuid4().hex[:8]}"
    try:
        yield prefix
    finally:
        with redis.from_url(REDIS) as client:
            for key in client.scan_iter(f"{prefix}*", count=1000):
                client.delete(key)


JOBS = """
    import asyncio, os, time
    from cheema import Cheema, JobQueue, RedisJobStore, RetryPolicy, SQLiteJobStore

    def ran(text):
        with open("ran", "a") as f:
            f.write(f"{text}\\n")

    def store():
        prefix = os.environ.get("PREFIX")
        return RedisJobStore(os.environ["REDIS"], prefix=prefix, adapter_list=None) if prefix else SQLiteJobStore("jobs.db")

    app = Cheema()
"""


def check_job_of_a_killed_worker() -> None:
    """A job whose worker is killed half way is run again by the next worker"""
    source = JOBS + """
    jobs = app.add_job_queue(JobQueue(store(), lease_seconds=0.6, poll_interval=0.05), workers=False)

    @jobs.job("long")
    async def long(payload, job):
        ran(f"start {job.attempts}")
        await asyncio.sleep(30 if job.attempts == 1 else 0.1)
        ran(f"end {job.attempts}")

    @app.command()
    async def add():
        await jobs.enqueue("long", retry=RetryPolicy(max_retries=1, base_delay=0))
    """
    with tempfile.TemporaryDirectory() as folder:
        write_app(folder, source)
        ran = Path(folder) / "ran"
        assert cheema("cmd", "add", cwd=folder).returncode == 0
        with background("worker", "main:app", cwd=folder) as worker:
            wait_until(lambda: lines(ran) == ["start 1"], what="the job to start")
            worker.kill()
            worker.wait()
        with background("worker", "main:app", cwd=folder):
            wait_until(lambda: len(lines(ran)) >= 3, what="the second run")
        assert lines(ran) == ["start 1", "start 2", "end 2"]


def check_redis_job_of_a_worker_lost_at_any_step() -> None:
    """A job in Redis survives a worker that is killed after any of its commands"""
    need("redis")
    with redis_prefix() as prefix, tempfile.TemporaryDirectory() as folder:
        write_app(folder, """
            import asyncio, os, signal, sys
            import redis.asyncio
            from cheema import JobQueue, RedisJobStore, RetryPolicy

            class Dies:
                "A client whose process ends right after its n-th command was answered."

                def __init__(self, client, left):
                    self.client, self.left = client, left

                def __getattr__(self, name):
                    command = getattr(self.client, name)

                    def call(*args, **kwargs):
                        async def run():
                            answer = await command(*args, **kwargs)
                            self.left -= 1
                            if self.left == 0:
                                os.kill(os.getpid(), signal.SIGKILL)
                            return answer

                        return run()

                    return call

            async def main(prefix, n):
                client = redis.asyncio.from_url(os.environ["REDIS"])
                plain = JobQueue(RedisJobStore(client=client, prefix=prefix, adapter_list=None))
                plain.register("pay", print)
                await plain.connect()
                await plain.enqueue("pay", 1, retry=RetryPolicy(max_retries=3, base_delay=0))
                dies = Dies(client, 0)
                queue = JobQueue(RedisJobStore(client=dies, prefix=prefix, adapter_list=None), lease_seconds=0.3)
                queue.register("pay", lambda payload: print("ran", flush=True))
                await queue.connect()
                dies.left = n
                await queue.run_once()

            asyncio.run(main(sys.argv[1], int(sys.argv[2])))
        """)
        env = environment(REDIS=REDIS)
        workers = [subprocess.Popen([sys.executable, "main.py", f"{prefix}:{n}", str(n)], cwd=folder, env=env, stdout=subprocess.PIPE, text=True) for n in range(1, 8)]
        outputs = [w.communicate(timeout=30)[0] for w in workers]
        killed = [w.returncode == -signal.SIGKILL for w in workers]
        assert killed[0] and killed[1], "the workers weren't killed"
        time.sleep(0.4)

        async def rest() -> None:
            from cheema import JobQueue, RedisJobStore

            for n, output in enumerate(outputs, 1):
                queue = JobQueue(RedisJobStore(REDIS, prefix=f"{prefix}:{n}", adapter_list=None))
                ran: list[int] = []
                queue.register("pay", ran.append)
                await queue.run_until_empty()
                counts = await queue.counts()
                await queue.close()
                assert (ran or "ran" in output) and counts["succeeded"] == 1 and counts["queued"] == counts["running"] == 0, f"killed after command {n}: {counts}"

        asyncio.run(rest())


def check_worker_goes_on() -> None:
    """A worker goes on after jobs that are cancelled, exit, overflow or return what can't be saved"""
    source = JOBS + """
    jobs = app.add_job_queue(JobQueue(store(), poll_interval=0.05), workers=False)

    @jobs.job("cancelled")
    async def cancelled():
        task = asyncio.ensure_future(asyncio.sleep(5))
        await asyncio.sleep(0)
        task.cancel()
        await task

    @jobs.job("odd_result")
    def odd_result():
        ran("odd_result")
        return {("a", 1): 2}

    @jobs.job("odd_error")
    def odd_error():
        raise ValueError("half a pair: \\ud800")

    @jobs.job("last")
    def last():
        ran("last")

    @app.command()
    async def add():
        for name in ("cancelled", "odd_result", "odd_error", "last"):
            await jobs.enqueue(name, retry=RetryPolicy(max_retries=1, base_delay=0))

    @app.command()
    async def counts():
        import json
        return json.dumps(await jobs.counts())
    """
    with tempfile.TemporaryDirectory() as folder:
        write_app(folder, source)
        assert cheema("cmd", "add", cwd=folder).returncode == 0
        with background("worker", "main:app", "--concurrency", "1", cwd=folder) as worker:
            wait_until(lambda: "last" in lines(Path(folder) / "ran"), what="the last job")
            time.sleep(0.3)
            assert worker.poll() is None
        assert sorted(lines(Path(folder) / "ran")) == ["last", "odd_result"]
        counts = json.loads(cheema("cmd", "counts", cwd=folder).stdout)
        assert (counts["succeeded"], counts["failed"], counts["queued"], counts["running"]) == (2, 2, 0, 0), counts


def check_long_plain_jobs_run_once() -> None:
    """Plain jobs that take all threads, longer than their lease, run once across two workers"""
    source = JOBS + """
    jobs = app.add_job_queue(JobQueue(store(), lease_seconds=1.0, poll_interval=0.05), workers=False)

    @jobs.job("report")
    def report(payload):
        ran(payload)
        time.sleep(2.5)

    @app.command()
    async def add(n: int):
        for i in range(n):
            await jobs.enqueue("report", i, retry=RetryPolicy(max_retries=3))
    """
    threads = min(32, (os.cpu_count() or 1) + 4)  # as many as a pool has
    with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as other:
        write_app(folder, source)
        ran = Path(folder) / "ran"
        assert cheema("cmd", "add", str(threads), cwd=folder).returncode == 0
        with background("worker", "main:app", "--concurrency", str(threads), cwd=folder):
            wait_until(lambda: len(lines(ran)) == threads, what="all jobs to start")
            # a second worker on the same file, while no thread of the first is free
            (Path(other) / "main.py").write_text((Path(folder) / "main.py").read_text().replace('"jobs.db"', repr(f"{folder}/jobs.db")))
            with background("worker", "main:app", cwd=other):
                time.sleep(2.2)
        assert lines(Path(other) / "ran") == [], "the second worker ran a job again"
        assert sorted(map(int, lines(ran))) == list(range(threads))


def _two_queues(folder: str, **env: str) -> None:
    write_app(folder, JOBS + """
    mail = app.add_job_queue(JobQueue(store(), name="mail", poll_interval=0.05), workers=False)
    reports = app.add_job_queue(JobQueue(store(), name="reports", poll_interval=0.05), workers=False)
    mail.register("send", lambda payload: ran(f"send {payload}"))
    reports.register("build", lambda payload: ran(f"build {payload}"))

    @app.command()
    async def add():
        for i in range(5):
            await mail.enqueue("send", i, idempotency_key=f"send-{i}")
        try:
            await reports.enqueue("build", {("not", "json"): 1}, idempotency_key="build-0")
        except TypeError:
            await reports.enqueue("build", 0, idempotency_key="build-0")
    """)
    ran = Path(folder) / "ran"
    assert cheema("cmd", "add", cwd=folder, **env).returncode == 0
    with background("worker", "main:app", "--queue", "reports", cwd=folder, **env):
        wait_until(lambda: lines(ran), what="the report")
        time.sleep(0.3)
        assert lines(ran) == ["build 0"]
        with background("worker", "main:app", "--queue", "mail", cwd=folder, **env):
            wait_until(lambda: len(lines(ran)) >= 6, what="the mails")
    assert sorted(lines(ran)) == ["build 0", *(f"send {i}" for i in range(5))]


def check_two_queues_in_one_sqlite_file() -> None:
    """Two queues in one SQLite file leave each other's jobs alone"""
    with tempfile.TemporaryDirectory() as folder:
        _two_queues(folder)


def check_two_queues_in_one_redis() -> None:
    """Two queues in one Redis leave each other's jobs alone, and a refused job keeps no key"""
    with redis_prefix() as prefix, tempfile.TemporaryDirectory() as folder:
        _two_queues(folder, PREFIX=prefix, REDIS=REDIS)


def check_burst_worker_cleans_up() -> None:
    """cheema worker --burst runs what is due, removes old jobs and exits"""
    source = JOBS + """
    jobs = app.add_job_queue(JobQueue(store(), keep_succeeded=0.2), workers=False)
    jobs.register("x", lambda payload: ran(payload))

    @app.command()
    async def add(text: str):
        await jobs.enqueue("x", text)
        await jobs.enqueue("x", "later", delay_seconds=600)
    """
    with tempfile.TemporaryDirectory() as folder:
        write_app(folder, source)
        for text in ("one", "two"):
            assert cheema("cmd", "add", text, cwd=folder).returncode == 0
            done = cheema("worker", "main:app", "--burst", cwd=folder)
            assert done.returncode == 0, done.stderr
            time.sleep(0.3)
        assert lines(Path(folder) / "ran") == ["one", "two"]
        db = sqlite3.connect(f"{folder}/jobs.db")
        table, = (name for name, in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'") if "jobs" in name)
        kept = db.execute(f"SELECT status, count(*) FROM {table} GROUP BY status ORDER BY status").fetchall()
        db.close()
        assert kept == [("queued", 2), ("succeeded", 1)], kept


SCHEDULES = """
    import asyncio, os, time
    from cheema import Cheema, Scheduler, SQLiteLock

    def ran(text):
        with open("ran", "a") as f:
            f.write(f"{text}\\n")

    app = Cheema()
"""


def check_schedules_run_once() -> None:
    """Two workers that share a lock file run each slot once, for two schedulers with equal job names"""
    source = SCHEDULES + """
    for name in ("mail", "reports"):
        scheduler = app.add_scheduler(Scheduler(name=name, lock=SQLiteLock("locks.db")), run=False)

        @scheduler.every(0.5, name="cleanup")
        async def cleanup(name=name):
            ran(f"{name} {int(time.time() * 2)}")
    """
    with tempfile.TemporaryDirectory() as folder:
        write_app(folder, source)
        ran = Path(folder) / "ran"
        with background("worker", "main:app", cwd=folder), background("worker", "main:app", cwd=folder):
            wait_until(lambda: len(lines(ran)) >= 14, 15, "the runs")
        runs = lines(ran)
        assert len(runs) == len(set(runs)), f"a slot ran twice: {runs}"
        slots = {name: [int(r.split()[1]) for r in runs if r.startswith(name)] for name in ("mail", "reports")}
        for name, seen in slots.items():
            missed = set(range(min(seen), max(seen) + 1)) - set(seen)
            assert len(seen) >= 5 and len(missed) <= 1, f"{name} missed {missed} of {sorted(seen)}"


def check_schedule_of_a_killed_worker() -> None:
    """A worker killed during a scheduled run holds the job up for a minute at most"""
    source = SCHEDULES + """
    scheduler = app.add_scheduler(Scheduler(lock=SQLiteLock("locks.db")), run=False)

    @scheduler.every(hours=24, run_on_start=True, name="nightly")
    async def nightly():
        ran("start")
        await asyncio.sleep(30)
    """
    with tempfile.TemporaryDirectory() as folder:
        write_app(folder, source)
        with background("worker", "main:app", cwd=folder) as worker:
            wait_until(lambda: lines(Path(folder) / "ran"), what="the run")
            worker.kill()
            worker.wait()
        db = sqlite3.connect(f"{folder}/locks.db")
        left = {key: expires - time.time() for key, expires in db.execute("SELECT key, expires FROM cheema_scheduler_locks")}
        db.close()
        running = [seconds for key, seconds in left.items() if key.startswith("running:")]
        assert running and all(0 < seconds <= 61 for seconds in running), left


ROOMS = """
    import os
    from cheema import Broadcast, Cheema, EventSourceResponse

    app = Cheema()
    broadcast = app.add_broadcast(Broadcast(os.environ["BROADCAST"]))

    @app.get("/rooms")
    async def listen(name: str):
        async def events():
            async with broadcast.subscribe(name) as messages:
                yield {"data": "listening"}
                async for message in messages:
                    yield {"data": message.data}
        return EventSourceResponse(events(), ping_interval=0.5)  # so that the server can stop soon

    @app.post("/rooms")
    async def say(name: str, text: str):
        await broadcast.publish(name, text)
        return {"ok": True}
"""


def _rooms(broadcast: str, names: list[str], drop_connections) -> None:
    """Listeners on one server, publishers on two, and every connection to the backend ended in between."""
    from urllib.parse import quote

    with start_server(ROOMS, env={"BROADCAST": broadcast}) as one, start_server(ROOMS, env={"BROADCAST": broadcast}) as two:
        listeners = {}
        for name in names:
            listeners[name] = open_stream(f"{one.url}/rooms?name={quote(name)}")
            read_until(listeners[name], b"listening")

        def say(server, name: str, text: str) -> int:
            return server.request(f"/rooms?name={quote(name)}&text={text}", "POST").status

        for name, sock in listeners.items():
            assert say(two, name, "first") == 200
            read_until(sock, b"data: first\n")
        drop_connections()
        for server, text in ((one, "second"), (two, "third")):
            for name, sock in listeners.items():
                # a message that is sent while a connection is down may be lost, so ask until it comes through
                sock.settimeout(1)

                def heard() -> bool:
                    if say(server, name, text) != 200:
                        return False
                    try:
                        read_until(sock, text.encode())
                    except TimeoutError:
                        return False
                    return True

                wait_until(heard, 8, f"{text!r} in {name[:20]!r}")
        for sock in listeners.values():
            sock.close()
        assert one.request("/rooms?name=a&text=x", "POST").status == 200


def check_postgres_broadcast() -> None:
    """A Postgres broadcast reaches another server again after its connections were ended, whatever the channel's name"""
    asyncpg = need("asyncpg")
    need_server(POSTGRES, "CHEEMA_TEST_POSTGRES")
    mark = "cheema_check_" + uuid.uuid4().hex[:8]

    def drop() -> None:
        async def end() -> None:
            admin = await asyncpg.connect(POSTGRES)
            # the connections that listen to our channels
            ended = await admin.fetch("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name = $1 AND pid <> pg_backend_pid()", mark)
            await admin.close()
            assert len(ended) >= 2, f"ended {len(ended)} connections"

        asyncio.run(end())

    joint = "&" if "?" in POSTGRES else "?"
    _rooms(f"{POSTGRES}{joint}application_name={mark}", [f"{mark}", f"{mark}:" + "é" * 50, f'{mark} "odd"; --'], drop)


def check_redis_broadcast() -> None:
    """A Redis broadcast reaches another server again after its connections were ended"""
    redis = need("redis")
    need_server(REDIS, "CHEEMA_TEST_REDIS")
    mark = "cheema_check_" + uuid.uuid4().hex[:8]

    def drop() -> None:
        with redis.from_url(REDIS) as client:
            ours = [c for c in client.client_list() if c.get("name") == mark]
            assert len(ours) >= 2, f"found {len(ours)} connections"
            for c in ours:
                client.client_kill_filter(_id=c["id"])

    joint = "&" if "?" in REDIS else "?"
    _rooms(f"{REDIS}{joint}client_name={mark}", [mark, f"{mark}:" + "é" * 50], drop)


def check_client_that_stops_reading() -> None:
    """A WebSocket client that stops reading holds up no other client of a relay"""
    need("websockets")
    source = """
    from cheema import Broadcast, Cheema, ConnectionManager, WebSocket

    app = Cheema()
    broadcast = app.add_broadcast(Broadcast())
    manager = ConnectionManager()

    @app.startup
    async def start():
        broadcast.relay("chat", manager)

    @app.websocket("/ws")
    async def ws(socket: WebSocket):
        await manager.connect(socket)
        try:
            while True:
                await socket.receive_text()
        finally:
            manager.remove(socket)

    @app.post("/say")
    async def say(n: int):
        await broadcast.publish("chat", f"{n:04}" + "x" * 32_000)
        return {"ok": True}
    """
    with start_server(source) as server:
        stuck = WebSocketClient(f"{server.url}/ws")  # says hello and never reads again
        got: list[str] = []
        with WebSocketClient(f"{server.url}/ws") as healthy:
            def read() -> None:
                with contextlib.suppress(OSError):
                    while True:
                        got.append(healthy.receive()[:4])

            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            for n in range(300):
                assert server.request(f"/say?n={n}", "POST").status == 200
            wait_until(lambda: len(got) == 300, 15, "all messages")
            assert got == [f"{n:04}" for n in range(300)]
        stuck.socket.close()


def check_rabbitmq_restart() -> None:
    """RabbitMQ: messages sent before the first worker wait for it, and a worker that is stopped finishes its message"""
    need("aio_pika")
    need_server(RABBITMQ, "CHEEMA_TEST_RABBITMQ")
    queue = "cheema_check_" + uuid.uuid4().hex[:8]
    source = """
    import asyncio, os
    from cheema import Cheema, RabbitMQBroker

    app = Cheema()
    broker = app.add_broker(RabbitMQBroker(os.environ["RABBIT"], prefetch=1), consume=False)

    @broker.subscriber(os.environ["QUEUE"])
    async def handle(data):
        with open("ran", "a") as f:
            f.write(f"start {data}\\n")
        await asyncio.sleep(0.6)
        with open("ran", "a") as f:
            f.write(f"end {data}\\n")

    @app.post("/orders")
    async def order(n: int):
        await broker.publish(os.environ["QUEUE"], n)
        return {"ok": True}
    """
    env = {"RABBIT": RABBITMQ, "QUEUE": queue}
    try:
        with start_server(source, env=env) as server:
            for n in range(3):
                assert server.request(f"/orders?n={n}", "POST").status == 200
            ran = server.directory / "ran"
            with background("worker", "main:app", cwd=server.directory, **env) as worker:
                wait_until(lambda: lines(ran), what="the first message")
                assert stop(worker, 15) == 0
            first = lines(ran)
            assert first[-1].startswith("end"), f"the worker was stopped and left its message: {first}"
            with background("worker", "main:app", cwd=server.directory, **env):
                wait_until(lambda: "end 2" in lines(ran), what="the last message")
            assert lines(ran) == [f"{what} {n}" for n in range(3) for what in ("start", "end")]
    finally:
        async def remove() -> None:
            import aio_pika

            async with await aio_pika.connect(RABBITMQ) as connection:
                channel = await connection.channel()
                await channel.queue_delete(queue)

        asyncio.run(remove())
