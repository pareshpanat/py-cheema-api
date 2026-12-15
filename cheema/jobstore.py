"""Durable job queue: jobs survive restarts, retry with backoff, and land in a failed list you can replay.

    queue = JobQueue(SQLiteJobStore("jobs.db"))

    @queue.job("send_email")
    async def send_email(payload): ...

    app.add_job_queue(queue)                    # workers run inside the API process
    app.add_job_queue(queue, workers=False)     # or run them apart with: cheema worker main:app

Stores: ``MemoryJobStore`` (one process, for tests), ``SQLiteJobStore`` (stdlib ``sqlite3``,
shared by every process on one machine) and ``RedisJobStore`` (``[redis]`` extra, shared across
machines; it also picks up jobs pushed by ``RedisQueueAdapter``).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import asdict
from datetime import datetime
from typing import Any, Callable, Optional, Protocol

from .databases.extras import _maybe_await, _need
from .jobs import JobRecord, RetryPolicy, _call_job_handler, _run_at_timestamp
from .logs import log_event

__all__ = ["JobQueue", "JobStore", "MemoryJobStore", "SQLiteJobStore", "RedisJobStore"]

STATUSES = ("queued", "running", "succeeded", "failed")


def _dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str)


def _policy_to_dict(policy: RetryPolicy) -> dict[str, Any]:
    return asdict(policy)


def _policy_from_dict(value: Any) -> RetryPolicy:
    if isinstance(value, RetryPolicy):
        return value
    if isinstance(value, str):
        value = json.loads(value)
    fields = {k: value[k] for k in ("max_retries", "base_delay", "backoff", "max_delay", "jitter") if isinstance(value, dict) and k in value}
    return RetryPolicy(**fields)


def _record_to_dict(job: JobRecord) -> dict[str, Any]:
    return {
        "id": job.id,
        "name": job.name,
        "payload": job.payload,
        "run_at": job.run_at,
        "retry_policy": _policy_to_dict(job.retry_policy),
        "idempotency_key": job.idempotency_key,
        "status": job.status,
        "attempts": job.attempts,
        "result": job.result,
        "error": job.error,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
        "lease_until": job.lease_until,
        "worker": job.worker,
    }


def _record_from_dict(value: dict[str, Any]) -> JobRecord:
    return JobRecord(
        id=str(value["id"]),
        name=str(value["name"]),
        payload=value.get("payload"),
        run_at=float(value.get("run_at") or 0.0),
        retry_policy=_policy_from_dict(value.get("retry_policy") or {}),
        idempotency_key=value.get("idempotency_key"),
        status=str(value.get("status") or "queued"),
        attempts=int(value.get("attempts") or 0),
        result=value.get("result"),
        error=value.get("error"),
        created_at=float(value.get("created_at") or time.time()),
        updated_at=float(value.get("updated_at") or time.time()),
        lease_until=value.get("lease_until"),
        worker=value.get("worker"),
    )


class JobStore(Protocol):
    """Where a ``JobQueue`` keeps its jobs. Every method is a coroutine.

    ``claim`` hands one due job to one worker and leases it until ``lease_until``; a job whose lease
    runs out (its worker died) is due again. ``complete``, ``retry`` and ``fail`` only apply while
    ``worker`` still holds the lease, and return False otherwise.
    """

    kind: str

    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    async def add(self, job: JobRecord) -> str: ...

    async def claim(self, worker: str, lease_until: float, now: float) -> Optional[JobRecord]: ...

    async def extend(self, job_id: str, worker: str, lease_until: float) -> bool: ...

    async def complete(self, job: JobRecord, worker: str) -> bool: ...

    async def retry(self, job: JobRecord, worker: str) -> bool: ...

    async def fail(self, job: JobRecord, worker: str) -> bool: ...

    async def get(self, job_id: str) -> Optional[JobRecord]: ...

    async def list(self, status: str, limit: int = 100) -> list[JobRecord]: ...

    async def replay(self, job_id: str, now: float) -> bool: ...

    async def counts(self) -> dict[str, int]: ...

    async def prune(self, before: float) -> int: ...


# --- memory -------------------------------------------------------------------------------


class MemoryJobStore:
    """Jobs in a dict. They don't survive a restart; use it for tests and single-process apps."""

    kind = "memory"

    def __init__(self) -> None:
        self._jobs: dict[str, JobRecord] = {}
        self._idempotency: dict[str, str] = {}
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def add(self, job: JobRecord) -> str:
        async with self._lock:
            if job.idempotency_key and job.idempotency_key in self._idempotency:
                return self._idempotency[job.idempotency_key]
            self._jobs[job.id] = job
            if job.idempotency_key:
                self._idempotency[job.idempotency_key] = job.id
            return job.id

    async def claim(self, worker: str, lease_until: float, now: float) -> Optional[JobRecord]:
        async with self._lock:
            due = [
                j for j in self._jobs.values()
                if (j.status == "queued" and j.run_at <= now) or (j.status == "running" and (j.lease_until or 0) < now)
            ]
            if not due:
                return None
            job = min(due, key=lambda j: (j.run_at, j.created_at))
            job.status = "running"
            job.attempts += 1
            job.lease_until = lease_until
            job.worker = worker
            job.updated_at = now
            return _record_from_dict(_record_to_dict(job))

    def _owned(self, job_id: str, worker: str) -> Optional[JobRecord]:
        current = self._jobs.get(job_id)
        if current is None or current.status != "running" or current.worker != worker:
            return None
        return current

    async def extend(self, job_id: str, worker: str, lease_until: float) -> bool:
        async with self._lock:
            current = self._owned(job_id, worker)
            if current is None:
                return False
            current.lease_until = lease_until
            return True

    async def _finish(self, job: JobRecord, worker: str) -> bool:
        async with self._lock:
            current = self._owned(job.id, worker)
            if current is None:
                return False
            current.status = job.status
            current.result = job.result
            current.error = job.error
            current.run_at = job.run_at
            current.updated_at = job.updated_at
            current.lease_until = None
            current.worker = None if job.status != "succeeded" else worker
            return True

    complete = retry = fail = _finish

    async def get(self, job_id: str) -> Optional[JobRecord]:
        job = self._jobs.get(job_id)
        return None if job is None else _record_from_dict(_record_to_dict(job))

    async def list(self, status: str, limit: int = 100) -> list[JobRecord]:
        jobs = sorted((j for j in self._jobs.values() if j.status == status), key=lambda j: j.updated_at, reverse=True)
        return [_record_from_dict(_record_to_dict(j)) for j in jobs[: max(0, int(limit))]]

    async def replay(self, job_id: str, now: float) -> bool:
        async with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != "failed":
                return False
            job.status, job.attempts, job.error, job.run_at, job.updated_at = "queued", 0, None, now, now
            return True

    async def counts(self) -> dict[str, int]:
        out = {s: 0 for s in STATUSES}
        for job in self._jobs.values():
            out[job.status] = out.get(job.status, 0) + 1
        return out

    async def prune(self, before: float) -> int:
        async with self._lock:
            old = [j for j in self._jobs.values() if j.status == "succeeded" and j.updated_at < before]
            for job in old:
                self._jobs.pop(job.id, None)
                if job.idempotency_key:
                    self._idempotency.pop(job.idempotency_key, None)
            return len(old)


# --- sqlite -------------------------------------------------------------------------------

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
_SQLITE_COLUMNS = "id, name, payload, status, attempts, retry, run_at, lease_until, worker, idempotency_key, error, result, created_at, updated_at"


class SQLiteJobStore:
    """Jobs in a SQLite file, with the standard library's ``sqlite3``.

    Every process on the machine that opens the same file shares the queue: the API and any number
    of ``cheema worker`` processes. Claims use ``BEGIN IMMEDIATE`` so two workers never get the same
    job. Calls run in worker threads. ``table`` names the table (default ``cheema_jobs``).
    """

    kind = "sqlite"

    def __init__(self, path: str = "cheema_jobs.db", *, table: str = "cheema_jobs", busy_timeout: float = 5.0):
        if path == ":memory:":
            raise ValueError("SQLiteJobStore needs a file so other processes can share it; use MemoryJobStore for in-memory jobs")
        if not _IDENT.match(table):
            raise ValueError(f"invalid table name {table!r}")
        self.path = path
        self.table = table
        self.busy_timeout = float(busy_timeout)
        self._conn: Optional[sqlite3.Connection] = None
        self._lock = threading.Lock()

    async def connect(self) -> None:
        await asyncio.to_thread(self._open)

    def _open(self) -> None:
        if self._conn is not None:
            return
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=self.busy_timeout, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(f"PRAGMA busy_timeout={int(self.busy_timeout * 1000)}")
        t = self.table
        conn.execute(
            f"CREATE TABLE IF NOT EXISTS {t} ("
            "id TEXT PRIMARY KEY, name TEXT NOT NULL, payload TEXT, status TEXT NOT NULL, "
            "attempts INTEGER NOT NULL DEFAULT 0, retry TEXT NOT NULL, run_at REAL NOT NULL, "
            "lease_until REAL, worker TEXT, idempotency_key TEXT UNIQUE, error TEXT, result TEXT, "
            "created_at REAL NOT NULL, updated_at REAL NOT NULL)"
        )
        conn.execute(f"CREATE INDEX IF NOT EXISTS {t}_due ON {t} (status, run_at)")
        self._conn = conn

    async def close(self) -> None:
        def _close() -> None:
            with self._lock:
                conn, self._conn = self._conn, None
                if conn is not None:
                    conn.close()

        await asyncio.to_thread(_close)

    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("SQLiteJobStore isn't connected: add the queue with app.add_job_queue() or call connect()")
        return self._conn

    async def _run(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        def _call() -> Any:
            with self._lock:
                return fn(self._db())

        return await asyncio.to_thread(_call)

    @staticmethod
    def _row(row: Optional[sqlite3.Row]) -> Optional[JobRecord]:
        if row is None:
            return None
        return _record_from_dict(
            {
                "id": row["id"],
                "name": row["name"],
                "payload": json.loads(row["payload"]) if row["payload"] is not None else None,
                "status": row["status"],
                "attempts": row["attempts"],
                "retry_policy": json.loads(row["retry"]),
                "run_at": row["run_at"],
                "lease_until": row["lease_until"],
                "worker": row["worker"],
                "idempotency_key": row["idempotency_key"],
                "error": row["error"],
                "result": json.loads(row["result"]) if row["result"] is not None else None,
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
        )

    async def add(self, job: JobRecord) -> str:
        t = self.table

        def _add(conn: sqlite3.Connection) -> str:
            if job.idempotency_key:
                row = conn.execute(f"SELECT id FROM {t} WHERE idempotency_key = ?", (job.idempotency_key,)).fetchone()
                if row is not None:
                    return str(row["id"])
            try:
                conn.execute(
                    f"INSERT INTO {t} ({_SQLITE_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (job.id, job.name, _dumps(job.payload), job.status, job.attempts, _dumps(_policy_to_dict(job.retry_policy)), job.run_at, None, None, job.idempotency_key, job.error, None, job.created_at, job.updated_at),
                )
            except sqlite3.IntegrityError:
                row = conn.execute(f"SELECT id FROM {t} WHERE idempotency_key = ?", (job.idempotency_key,)).fetchone()
                if row is None:
                    raise
                return str(row["id"])
            return job.id

        return await self._run(_add)

    async def claim(self, worker: str, lease_until: float, now: float) -> Optional[JobRecord]:
        t = self.table

        def _claim(conn: sqlite3.Connection) -> Optional[JobRecord]:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    f"SELECT id FROM {t} WHERE (status = 'queued' AND run_at <= ?) OR (status = 'running' AND lease_until < ?) ORDER BY run_at, created_at LIMIT 1",
                    (now, now),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return None
                conn.execute(
                    f"UPDATE {t} SET status = 'running', attempts = attempts + 1, lease_until = ?, worker = ?, updated_at = ? WHERE id = ?",
                    (lease_until, worker, now, row["id"]),
                )
                job = self._row(conn.execute(f"SELECT * FROM {t} WHERE id = ?", (row["id"],)).fetchone())
                conn.execute("COMMIT")
                return job
            except BaseException:
                conn.execute("ROLLBACK")
                raise

        return await self._run(_claim)

    async def extend(self, job_id: str, worker: str, lease_until: float) -> bool:
        t = self.table
        return await self._run(lambda conn: conn.execute(f"UPDATE {t} SET lease_until = ? WHERE id = ? AND worker = ? AND status = 'running'", (lease_until, job_id, worker)).rowcount == 1)

    async def _finish(self, job: JobRecord, worker: str) -> bool:
        t = self.table
        keep_worker = worker if job.status == "succeeded" else None
        return await self._run(
            lambda conn: conn.execute(
                f"UPDATE {t} SET status = ?, result = ?, error = ?, run_at = ?, updated_at = ?, lease_until = NULL, worker = ? WHERE id = ? AND worker = ? AND status = 'running'",
                (job.status, None if job.result is None else _dumps(job.result), job.error, job.run_at, job.updated_at, keep_worker, job.id, worker),
            ).rowcount == 1
        )

    complete = retry = fail = _finish

    async def get(self, job_id: str) -> Optional[JobRecord]:
        t = self.table
        return await self._run(lambda conn: self._row(conn.execute(f"SELECT * FROM {t} WHERE id = ?", (job_id,)).fetchone()))

    async def list(self, status: str, limit: int = 100) -> list[JobRecord]:
        t = self.table
        rows = await self._run(lambda conn: conn.execute(f"SELECT * FROM {t} WHERE status = ? ORDER BY updated_at DESC LIMIT ?", (status, max(0, int(limit)))).fetchall())
        return [job for job in (self._row(r) for r in rows) if job is not None]

    async def replay(self, job_id: str, now: float) -> bool:
        t = self.table
        return await self._run(lambda conn: conn.execute(f"UPDATE {t} SET status = 'queued', attempts = 0, error = NULL, run_at = ?, updated_at = ? WHERE id = ? AND status = 'failed'", (now, now, job_id)).rowcount == 1)

    async def counts(self) -> dict[str, int]:
        t = self.table
        rows = await self._run(lambda conn: conn.execute(f"SELECT status, COUNT(*) AS n FROM {t} GROUP BY status").fetchall())
        out = {s: 0 for s in STATUSES}
        for row in rows:
            out[str(row["status"])] = int(row["n"])
        return out

    async def prune(self, before: float) -> int:
        t = self.table
        return await self._run(lambda conn: conn.execute(f"DELETE FROM {t} WHERE status = 'succeeded' AND updated_at < ?", (before,)).rowcount)


# --- redis --------------------------------------------------------------------------------


def _text(value: Any) -> Any:
    return value.decode("utf-8") if isinstance(value, bytes) else value


class RedisJobStore:
    """Jobs in Redis (``pip install 'py-cheema-api[redis]'``), shared by workers on any machine.

    Pass a ``url``, a redis-py asyncio ``client`` or a connected ``RedisDatabase``. Keys start with
    ``prefix``. Jobs that ``RedisQueueAdapter`` pushed onto ``adapter_list`` (``"cheema:jobs"`` by
    default) are picked up too; pass ``adapter_list=None`` to leave that list alone.
    """

    kind = "redis"

    def __init__(self, url: Optional[str] = None, *, client: Any = None, database: Any = None, prefix: str = "cheema:queue", adapter_list: Optional[str] = "cheema:jobs"):
        if url is None and client is None and database is None:
            raise TypeError("RedisJobStore needs a url, a client or a database")
        self.url = url
        self.prefix = prefix
        self.adapter_list = adapter_list
        self._given_client = client
        self._database = database
        self._client: Any = None
        self._owns_client = False

    def _k(self, *parts: str) -> str:
        return ":".join((self.prefix, *parts))

    async def connect(self) -> None:
        if self._given_client is not None:
            self._client = self._given_client
        elif self._database is not None:
            self._client = getattr(self._database, "client", None)
            if self._client is None:
                raise RuntimeError("the Redis database isn't connected yet: add it with app.add_database() before the job queue")
        else:
            redis_asyncio = _need("redis.asyncio", "redis", "RedisJobStore")
            self._client = redis_asyncio.from_url(self.url)
            self._owns_client = True

    async def close(self) -> None:
        client, self._client = self._client, None
        if client is not None and self._owns_client:
            closer = getattr(client, "aclose", None) or getattr(client, "close", None)
            if closer is not None:
                await _maybe_await(closer())
        self._owns_client = False

    @property
    def client(self) -> Any:
        if self._client is None:
            raise RuntimeError("RedisJobStore isn't connected: add the queue with app.add_job_queue() or call connect()")
        return self._client

    async def _load(self, job_id: str) -> Optional[JobRecord]:
        raw = await _maybe_await(self.client.get(self._k("job", job_id)))
        if raw is None:
            return None
        return _record_from_dict(json.loads(_text(raw)))

    async def _save(self, job: JobRecord) -> None:
        await _maybe_await(self.client.set(self._k("job", job.id), _dumps(_record_to_dict(job))))

    async def add(self, job: JobRecord) -> str:
        c = self.client
        if job.idempotency_key:
            key = self._k("idem", job.idempotency_key)
            if not await _maybe_await(c.set(key, job.id, nx=True)):
                existing = await _maybe_await(c.get(key))
                return str(_text(existing)) if existing is not None else job.id
        await self._save(job)
        await _maybe_await(c.zadd(self._k("queued"), {job.id: job.run_at}))
        return job.id

    async def _drain_adapter_list(self) -> None:
        if not self.adapter_list:
            return
        for _ in range(100):
            raw = await _maybe_await(self.client.lpop(self.adapter_list))
            if raw is None:
                return
            try:
                body = json.loads(_text(raw))
                run_at_text = body.get("run_at")
                run_at = _run_at_timestamp(delay_seconds=body.get("delay_seconds"), run_at=datetime.fromisoformat(run_at_text) if run_at_text else None)
                job = JobRecord(id=uuid.uuid4().hex, name=str(body["job_name"]), payload=body.get("payload"), run_at=run_at, retry_policy=RetryPolicy(), idempotency_key=body.get("idempotency_key"))
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                log_event("job.invalid", level=30, source=self.adapter_list, error_kind=type(exc).__name__, error_message=str(exc))
                continue
            await self.add(job)

    async def claim(self, worker: str, lease_until: float, now: float) -> Optional[JobRecord]:
        c = self.client
        await self._drain_adapter_list()
        now = max(now, time.time())  # jobs taken from the adapter list just now are due
        expired = await _maybe_await(c.zrangebyscore(self._k("running"), "-inf", now, start=0, num=20))
        for raw_id in expired or []:
            job_id = str(_text(raw_id))
            if await _maybe_await(c.zrem(self._k("running"), job_id)):
                await _maybe_await(c.zadd(self._k("queued"), {job_id: now}))
        due = await _maybe_await(c.zrangebyscore(self._k("queued"), "-inf", now, start=0, num=10))
        for raw_id in due or []:
            job_id = str(_text(raw_id))
            if not await _maybe_await(c.zrem(self._k("queued"), job_id)):
                continue
            job = await self._load(job_id)
            if job is None:
                continue
            job.status, job.attempts, job.lease_until, job.worker, job.updated_at = "running", job.attempts + 1, lease_until, worker, now
            await self._save(job)
            await _maybe_await(c.zadd(self._k("running"), {job_id: lease_until}))
            return job
        return None

    async def _owned(self, job_id: str, worker: str) -> Optional[JobRecord]:
        current = await self._load(job_id)
        if current is None or current.status != "running" or current.worker != worker:
            return None
        return current

    async def extend(self, job_id: str, worker: str, lease_until: float) -> bool:
        current = await self._owned(job_id, worker)
        if current is None:
            return False
        current.lease_until = lease_until
        await self._save(current)
        await _maybe_await(self.client.zadd(self._k("running"), {job_id: lease_until}))
        return True

    async def _finish(self, job: JobRecord, worker: str) -> bool:
        if await self._owned(job.id, worker) is None:
            return False
        if not await _maybe_await(self.client.zrem(self._k("running"), job.id)):
            return False
        job.lease_until = None
        job.worker = worker if job.status == "succeeded" else None
        await self._save(job)
        score = job.run_at if job.status == "queued" else job.updated_at
        await _maybe_await(self.client.zadd(self._k(job.status), {job.id: score}))
        return True

    complete = retry = fail = _finish

    async def get(self, job_id: str) -> Optional[JobRecord]:
        return await self._load(job_id)

    async def list(self, status: str, limit: int = 100) -> list[JobRecord]:
        if status not in STATUSES or limit <= 0:
            return []
        ids = await _maybe_await(self.client.zrevrange(self._k(status), 0, int(limit) - 1))
        out = []
        for raw_id in ids or []:
            job = await self._load(str(_text(raw_id)))
            if job is not None:
                out.append(job)
        return out

    async def replay(self, job_id: str, now: float) -> bool:
        if not await _maybe_await(self.client.zrem(self._k("failed"), job_id)):
            return False
        job = await self._load(job_id)
        if job is None:
            return False
        job.status, job.attempts, job.error, job.run_at, job.updated_at = "queued", 0, None, now, now
        await self._save(job)
        await _maybe_await(self.client.zadd(self._k("queued"), {job_id: now}))
        return True

    async def counts(self) -> dict[str, int]:
        return {s: int(await _maybe_await(self.client.zcard(self._k(s))) or 0) for s in STATUSES}

    async def prune(self, before: float) -> int:
        ids = await _maybe_await(self.client.zrangebyscore(self._k("succeeded"), "-inf", before, start=0, num=1000))
        removed = 0
        for raw_id in ids or []:
            job_id = str(_text(raw_id))
            job = await self._load(job_id)
            await _maybe_await(self.client.delete(self._k("job", job_id)))
            if job is not None and job.idempotency_key:
                await _maybe_await(self.client.delete(self._k("idem", job.idempotency_key)))
            await _maybe_await(self.client.zrem(self._k("succeeded"), job_id))
            removed += 1
        return removed


# --- the queue ----------------------------------------------------------------------------


class JobQueue:
    """A job queue backed by a ``JobStore``, with workers, leases, retries and a failed list.

    - ``@queue.job("name")`` or ``queue.register("name", fn)`` adds a handler. Handlers take the
      payload (or ``payload``, ``job`` and ``queue`` by name), like ``InMemoryJobQueue``.
    - ``await queue.enqueue("name", payload, delay_seconds=..., retry=RetryPolicy(...), idempotency_key=...)``
    - A job that runs out of retries is ``"failed"``: list them with ``failed_jobs()`` and run one
      again with ``replay(job_id)``.
    - Workers hold a lease of ``lease_seconds`` on a job and renew it while the handler runs. If a
      worker dies, the job is handed out again once the lease runs out.
    - Succeeded jobs are deleted ``keep_succeeded`` seconds after they finish (``None`` keeps them).
    """

    def __init__(self, store: Any = None, *, name: str = "jobs", workers: int = 1, lease_seconds: float = 60.0, poll_interval: float = 0.5, stop_timeout: float = 30.0, keep_succeeded: Optional[float] = 86400.0):
        self.store = store if store is not None else MemoryJobStore()
        self.name = name
        self.workers = max(1, int(workers))
        self.lease_seconds = float(lease_seconds)
        self.poll_interval = float(poll_interval)
        self.stop_timeout = float(stop_timeout)
        self.keep_succeeded = keep_succeeded
        self._handlers: dict[str, Callable[..., Any]] = {}
        self._tasks: list[asyncio.Task] = []
        self._wake: Optional[asyncio.Event] = None
        self._running = False
        self._connected = False
        self._active = 0
        self._last_prune = 0.0
        self.worker_id = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.processed = 0
        self.succeeded = 0
        self.retried = 0
        self.failed = 0

    # -- handlers -------------------------------------------------------------------------
    def register(self, name: str, handler: Callable[..., Any]) -> None:
        self._handlers[name] = handler

    def job(self, name: Optional[str] = None):
        def deco(fn: Callable[..., Any]):
            self.register(name or fn.__name__, fn)
            return fn

        return deco

    @property
    def handlers(self) -> list[str]:
        return sorted(self._handlers)

    # -- lifecycle ------------------------------------------------------------------------
    async def connect(self) -> None:
        if not self._connected:
            await self.store.connect()
            self._connected = True

    async def close(self) -> None:
        await self.stop()
        if self._connected:
            self._connected = False
            await self.store.close()

    @property
    def running(self) -> bool:
        return self._running

    async def start(self, workers: Optional[int] = None) -> None:
        if self._running:
            return
        await self.connect()
        self._running = True
        self._wake = asyncio.Event()
        for idx in range(max(1, int(workers or self.workers))):
            self._tasks.append(asyncio.ensure_future(self._worker_loop(idx)))
        log_event("job.workers_started", queue=self.name, workers=len(self._tasks), store=getattr(self.store, "kind", type(self.store).__name__))

    async def stop(self) -> None:
        """Stop taking jobs; wait up to ``stop_timeout`` for running ones, then cancel them.

        A cancelled job keeps its lease and is handed out again once the lease runs out.
        """
        if not self._running and not self._tasks:
            return
        self._running = False
        if self._wake is not None:
            self._wake.set()
        tasks, self._tasks = self._tasks, []
        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=self.stop_timeout)
            for task in pending:
                task.cancel()
            for task in pending:
                try:
                    await task
                except BaseException:
                    pass

    # -- enqueueing -----------------------------------------------------------------------
    async def enqueue(self, name: str, payload: Any = None, *, delay_seconds: float | None = None, run_at: datetime | float | None = None, retry: RetryPolicy | None = None, idempotency_key: Optional[str] = None) -> str:
        if name not in self._handlers:
            raise ValueError(f"Unknown job handler: {name}")
        await self.connect()
        now = time.time()
        record = JobRecord(id=uuid.uuid4().hex, name=name, payload=payload, run_at=_run_at_timestamp(delay_seconds=delay_seconds, run_at=run_at), retry_policy=retry or RetryPolicy(), idempotency_key=idempotency_key, created_at=now, updated_at=now)
        job_id = await self.store.add(record)
        if self._wake is not None:
            self._wake.set()
        return job_id

    async def get_job(self, job_id: str) -> Optional[JobRecord]:
        return await self.store.get(job_id)

    async def jobs(self, status: str = "queued", *, limit: int = 100) -> list[JobRecord]:
        if status not in STATUSES:
            raise ValueError(f"status must be one of {', '.join(STATUSES)}")
        return await self.store.list(status, limit)

    async def failed_jobs(self, *, limit: int = 100) -> list[JobRecord]:
        """Jobs that ran out of retries (the dead-letter list), newest first."""
        return await self.store.list("failed", limit)

    async def replay(self, job_id: str) -> bool:
        """Queue a failed job again, with its attempts reset. Returns False if it isn't in the failed list."""
        ok = await self.store.replay(job_id, time.time())
        if ok:
            log_event("job.replayed", queue=self.name, job_id=job_id)
            if self._wake is not None:
                self._wake.set()
        return bool(ok)

    async def counts(self) -> dict[str, int]:
        return await self.store.counts()

    async def stats(self) -> dict[str, Any]:
        try:
            counts: Any = await self.counts()
        except Exception as exc:  # the status route shouldn't fail because the store is down
            counts = {"error": type(exc).__name__}
        return {
            "store": getattr(self.store, "kind", type(self.store).__name__),
            "running": self._running,
            "workers": len(self._tasks),
            "active": self._active,
            "handlers": self.handlers,
            "jobs": counts,
            "processed": self.processed,
            "succeeded": self.succeeded,
            "retried": self.retried,
            "failed": self.failed,
        }

    # -- running --------------------------------------------------------------------------
    async def run_once(self) -> bool:
        """Claim and run one due job. Returns False when no job was due."""
        await self.connect()
        now = time.time()
        job = await self.store.claim(self.worker_id, now + self.lease_seconds, now)
        if job is None:
            return False
        await self._run_job(job)
        return True

    async def run_until_empty(self, *, timeout: Optional[float] = None) -> int:
        """Run due jobs one after another until none is due. Returns how many ran."""
        deadline = None if timeout is None else time.monotonic() + float(timeout)
        count = 0
        while await self.run_once():
            count += 1
            if deadline is not None and time.monotonic() > deadline:
                break
        return count

    async def _worker_loop(self, _idx: int) -> None:
        while self._running:
            try:
                await self._maybe_prune()
                ran = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_event("job.store_error", level=40, queue=self.name, error_kind=type(exc).__name__, error_message=str(exc))
                ran = False
            if ran or not self._running:
                continue
            wake = self._wake
            if wake is None:
                await asyncio.sleep(self.poll_interval)
                continue
            wake.clear()
            try:
                await asyncio.wait_for(wake.wait(), timeout=self.poll_interval)
            except TimeoutError:
                pass

    async def _maybe_prune(self) -> None:
        if self.keep_succeeded is None:
            return
        now = time.time()
        if now - self._last_prune < 60.0:
            return
        self._last_prune = now
        removed = await self.store.prune(now - float(self.keep_succeeded))
        if removed:
            log_event("job.pruned", level=10, queue=self.name, removed=removed)

    async def _heartbeat(self, job: JobRecord) -> None:
        interval = max(0.05, self.lease_seconds / 3.0)
        while True:
            await asyncio.sleep(interval)
            if not await self.store.extend(job.id, self.worker_id, time.time() + self.lease_seconds):
                return

    async def _run_job(self, job: JobRecord) -> None:
        self._active += 1
        self.processed += 1
        try:
            handler = self._handlers.get(job.name)
            allowed = int(job.retry_policy.max_retries) + 1
            if handler is None:
                await self._fail(job, f"no handler registered for {job.name!r}", "LookupError")
                return
            if job.attempts > allowed:
                await self._fail(job, "the worker stopped during the last attempt (lease ran out)", "LeaseExpired")
                return
            heartbeat = asyncio.ensure_future(self._heartbeat(job))
            try:
                result = await _call_job_handler(handler, job.payload, job=job, queue=self)
            except Exception as exc:
                heartbeat.cancel()
                if job.attempts <= int(job.retry_policy.max_retries):
                    now = time.time()
                    job.status, job.error, job.run_at, job.updated_at = "queued", str(exc), now + job.retry_policy.next_delay(job.attempts), now
                    if await self.store.retry(job, self.worker_id):
                        self.retried += 1
                        log_event("job.retry", level=30, queue=self.name, job_id=job.id, job_name=job.name, attempts=job.attempts, error_kind=type(exc).__name__, error_message=str(exc))
                else:
                    await self._fail(job, str(exc), type(exc).__name__)
                return
            finally:
                heartbeat.cancel()
            job.status, job.result, job.error, job.updated_at = "succeeded", result, None, time.time()
            if await self.store.complete(job, self.worker_id):
                self.succeeded += 1
        finally:
            self._active -= 1

    async def _fail(self, job: JobRecord, error: str, kind: str) -> None:
        job.status, job.error, job.updated_at = "failed", error, time.time()
        if await self.store.fail(job, self.worker_id):
            self.failed += 1
            log_event("job.failed", level=40, queue=self.name, job_id=job.id, job_name=job.name, attempts=job.attempts, error_kind=kind, error_message=error, dead_letter=True)
