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
import random
import re
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime
from typing import Any, Callable, Collection, Optional, Protocol

from ._handlers import json_default, run_handler
from .annotations import signature
from .databases.extras import _maybe_await, _need
from .jobs import JobRecord, RetryPolicy, _call_job_handler, _run_at_timestamp
from .logs import log_event

__all__ = ["JobQueue", "JobStore", "MemoryJobStore", "SQLiteJobStore", "RedisJobStore"]

STATUSES = ("queued", "running", "succeeded", "failed")
# How long a job waits for a worker that handles its name before any worker may put it on the failed list.
UNHANDLED_AFTER = 7 * 86400.0


def _dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=json_default)


def _storable(job: JobRecord) -> JobRecord:
    """``job`` with a result and error that can be written down.

    The work is done by now: failing to save what the handler returned would run it all again.
    """
    if job.result is not None:
        try:
            _dumps(job.result).encode("utf-8")
        except Exception as exc:
            log_event("job.result_dropped", level=30, job_id=job.id, job_name=job.name, error_kind=type(exc).__name__, error_message=str(exc))
            job.result = None
    if job.error is not None:
        job.error = job.error.encode("utf-8", "replace").decode("utf-8")
    return job


def _for_others(job: JobRecord, names: Optional[Collection[str]], now: float) -> bool:
    """True when a worker that handles ``names`` should leave ``job`` alone."""
    return names is not None and job.name not in names and max(job.run_at, job.updated_at) > now - UNHANDLED_AFTER


def _note_waiting(seen: set[str], name: str) -> None:
    if name not in seen:
        seen.add(name)
        log_event("job.no_handler", level=30, job_name=name, message=f"a job named {name!r} is due, but no handler with that name is registered here; it waits for a worker that has one")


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

    With ``names``, ``claim`` only hands out jobs with one of those names, so queues with different
    handlers can share a store. A store whose ``claim`` doesn't take it is asked without.
    """

    kind: str

    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    async def add(self, job: JobRecord) -> str: ...

    async def claim(self, worker: str, lease_until: float, now: float, names: Optional[Collection[str]] = None) -> Optional[JobRecord]: ...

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
        self._waiting: set[str] = set()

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

    async def claim(self, worker: str, lease_until: float, now: float, names: Optional[Collection[str]] = None) -> Optional[JobRecord]:
        async with self._lock:
            due = [
                j for j in self._jobs.values()
                if (j.status == "queued" and j.run_at <= now) or (j.status == "running" and (j.lease_until or 0) < now)
            ]
            if not due:
                return None
            job = min(due, key=lambda j: (j.run_at, j.created_at))
            if _for_others(job, names, now):
                _note_waiting(self._waiting, job.name)
                due = [j for j in due if not _for_others(j, names, now)]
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


def open_sqlite(path: str, timeout: float, *statements: str) -> sqlite3.Connection:
    """Open ``path`` in WAL mode and run ``statements``, waiting up to ``timeout`` seconds for other processes.

    Switching a new file to WAL doesn't wait for SQLite's busy timeout, so several workers that start
    together would see "database is locked".
    """
    deadline = time.monotonic() + timeout
    while True:
        conn = sqlite3.connect(path, timeout=timeout, isolation_level=None, check_same_thread=False)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            for statement in statements:
                conn.execute(statement)
            return conn
        except BaseException as exc:
            conn.close()
            if not isinstance(exc, sqlite3.OperationalError) or "locked" not in str(exc) or time.monotonic() > deadline:
                raise
        time.sleep(random.uniform(0.01, 0.05))


class OwnThread:
    """One worker thread for a store's blocking calls.

    asyncio's shared pool also runs plain handlers. When those fill it, a lease or a lock couldn't be
    renewed until one of them ends.
    """

    def __init__(self, name: str) -> None:
        self._name = name
        self._pool: Optional[ThreadPoolExecutor] = None

    async def run(self, fn: Callable[..., Any], *args: Any) -> Any:
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=self._name)
        return await asyncio.get_running_loop().run_in_executor(self._pool, fn, *args)

    def stop(self) -> None:
        pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=False)


class SQLiteJobStore:
    """Jobs in a SQLite file, with the standard library's ``sqlite3``.

    Every process on the machine that opens the same file shares the queue: the API and any number
    of ``cheema worker`` processes. Claims use ``BEGIN IMMEDIATE`` so two workers never get the same
    job. Calls run in a thread of the store's own. ``table`` names the table (default ``cheema_jobs``).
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
        self._thread = OwnThread("cheema-jobs")
        self._waiting: set[str] = set()

    async def connect(self) -> None:
        await self._thread.run(self._open)

    def _open(self) -> None:
        if self._conn is not None:
            return
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        t = self.table
        conn = open_sqlite(
            self.path,
            self.busy_timeout,
            f"PRAGMA busy_timeout={int(self.busy_timeout * 1000)}",
            f"CREATE TABLE IF NOT EXISTS {t} ("
            "id TEXT PRIMARY KEY, name TEXT NOT NULL, payload TEXT, status TEXT NOT NULL, "
            "attempts INTEGER NOT NULL DEFAULT 0, retry TEXT NOT NULL, run_at REAL NOT NULL, "
            "lease_until REAL, worker TEXT, idempotency_key TEXT UNIQUE, error TEXT, result TEXT, "
            "created_at REAL NOT NULL, updated_at REAL NOT NULL)",
            f"CREATE INDEX IF NOT EXISTS {t}_due ON {t} (status, run_at)",
        )
        conn.row_factory = sqlite3.Row
        self._conn = conn

    async def close(self) -> None:
        def _close() -> None:
            with self._lock:
                conn, self._conn = self._conn, None
                if conn is not None:
                    conn.close()

        await self._thread.run(_close)
        self._thread.stop()

    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("SQLiteJobStore isn't connected: add the queue with app.add_job_queue() or call connect()")
        return self._conn

    async def _run(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        def _call() -> Any:
            with self._lock:
                return fn(self._db())

        self._db()  # say "isn't connected" here, without starting a thread for it
        return await self._thread.run(_call)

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

    async def claim(self, worker: str, lease_until: float, now: float, names: Optional[Collection[str]] = None) -> Optional[JobRecord]:
        t = self.table

        def _claim(conn: sqlite3.Connection) -> Optional[JobRecord]:
            conn.execute("BEGIN IMMEDIATE")
            try:
                due = "((status = 'queued' AND run_at <= ?) OR (status = 'running' AND lease_until < ?))"
                row = conn.execute(f"SELECT id, name FROM {t} WHERE {due} ORDER BY run_at, created_at LIMIT 1", (now, now)).fetchone()
                if row is not None and names is not None and row["name"] not in names:
                    # Another queue's job is first: look past those, but not past one nobody took for days.
                    _note_waiting(self._waiting, row["name"])
                    row = conn.execute(
                        f"SELECT id FROM {t} WHERE {due} AND (name IN ({', '.join('?' * len(names))}) OR max(run_at, updated_at) <= ?) ORDER BY run_at, created_at LIMIT 1",
                        (now, now, *names, now - UNHANDLED_AFTER),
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
        _storable(job)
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


# A job's record is one key and each status has a sorted set of job ids. These scripts change both in one
# step, so a worker that dies half way can't leave a job in no set at all.
_ADD_SCRIPT = """
if ARGV[4] ~= '' then  -- an entry of the adapter's list
  if redis.call('lindex', KEYS[4], 0) ~= ARGV[4] then return false end
  redis.call('lpop', KEYS[4])
end
if KEYS[3] ~= KEYS[1] then
  local first = redis.call('get', KEYS[3])
  if first then return first end
  redis.call('set', KEYS[3], ARGV[1])
end
redis.call('set', KEYS[1], ARGV[2])
redis.call('zadd', KEYS[2], ARGV[3], ARGV[1])
return ARGV[1]
"""
_MOVE_SCRIPT = """
if redis.call('get', KEYS[1]) ~= ARGV[2] then return -1 end
if redis.call('zrem', KEYS[2], ARGV[1]) + redis.call('zrem', KEYS[3], ARGV[1]) == 0 then return 0 end
if ARGV[3] ~= '' then
  redis.call('set', KEYS[1], ARGV[3])
  redis.call('zadd', KEYS[4], ARGV[4], ARGV[1])
end
return 1
"""
_SKIP_SCRIPT = """
if redis.call('lindex', KEYS[1], 0) ~= ARGV[1] then return 0 end
redis.call('lpop', KEYS[1])
return 1
"""
_EXPIRE_SCRIPT = """
local lease = redis.call('zscore', KEYS[1], ARGV[1])
if not lease or tonumber(lease) > tonumber(ARGV[2]) then return 0 end
redis.call('zrem', KEYS[1], ARGV[1])
redis.call('zadd', KEYS[2], ARGV[2], ARGV[1])
return 1
"""
_NO_SCRIPT = object()
_BAD_RECORD = (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError)
_NO_SCRIPT_SIGNS = ("same slot", "same key slot", "crossslot", "unknown command", "no permission", "noperm", "can't run")


class RedisJobStore:
    """Jobs in Redis (``pip install 'py-cheema-api[redis]'``), shared by workers on any machine.

    Pass a ``url``, a redis-py asyncio ``client`` or a connected ``RedisDatabase``. Keys start with
    ``prefix``. Jobs that ``RedisQueueAdapter`` pushed onto ``adapter_list`` (``"cheema:jobs"`` by
    default) are picked up too; pass ``adapter_list=None`` to leave that list alone.

    Each change of a job is one Lua script, so a worker that dies can't lose it half way. Where Redis
    refuses scripts the steps run one by one. On Redis Cluster, put the prefix in braces
    (``prefix="{jobs}"``) so the keys share a slot and the scripts work.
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
        self._no_scripts: set[str] = set()
        self._waiting: set[str] = set()
        self._others: dict[str, tuple[str, float]] = {}  # jobs of other queues: id -> name, when they stop waiting
        self._rest_until = 0.0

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
        return (await self._read(job_id))[1]

    async def _read(self, job_id: str) -> tuple[Any, Optional[JobRecord]]:
        """A job's record as stored, and as a ``JobRecord``."""
        raw = await _maybe_await(self.client.get(self._k("job", job_id)))
        return raw, self._parse(raw)

    @staticmethod
    def _parse(raw: Any) -> Optional[JobRecord]:
        return None if raw is None else _record_from_dict(json.loads(_text(raw)))

    async def _each(self, command: str, calls: list[tuple[Any, ...]]) -> list[Any]:
        """Run one command with each of ``calls``' arguments, in few round trips where the client has pipelines."""
        open_pipeline = getattr(self.client, "pipeline", None)
        if open_pipeline is None:
            return [await _maybe_await(getattr(self.client, command)(*args)) for args in calls]
        out: list[Any] = []
        for at in range(0, len(calls), 100):
            pipe = open_pipeline(transaction=False)
            for args in calls[at: at + 100]:
                getattr(pipe, command)(*args)
            out.extend(await pipe.execute())
        return out

    async def _save(self, job: JobRecord) -> None:
        await _maybe_await(self.client.set(self._k("job", job.id), _dumps(_record_to_dict(job))))

    async def _script(self, name: str, script: str, keys: list[str], *args: Any) -> Any:
        """Run a script, or return ``_NO_SCRIPT`` when this client or server can't."""
        run = getattr(self.client, "eval", None)
        if run is None or name in self._no_scripts:
            return _NO_SCRIPT
        try:
            return await _maybe_await(run(script, len(keys), *keys, *args))
        except Exception as exc:
            if not self._refused(name, exc):
                raise
            return _NO_SCRIPT

    def _refused(self, step: str, exc: Exception) -> bool:
        """True if Redis won't run ``step`` as a script here, now or later."""
        reason = str(exc).lower()
        if not any(sign in reason for sign in _NO_SCRIPT_SIGNS):
            return False
        self._no_scripts.add(step)
        log_event("job.redis_scripts_refused", level=30, step=step, error_kind=type(exc).__name__, error_message=str(exc), message="Redis refused a script, so jobs move in separate steps and a worker killed at the wrong moment can lose one")
        return True

    async def add(self, job: JobRecord) -> str:
        body = _dumps(_record_to_dict(job)).encode("utf-8")  # before anything is written, so a payload that can't be saved uses up no key
        c, record = self.client, self._k("job", job.id)
        key = self._k("idem", job.idempotency_key) if job.idempotency_key else record
        done = await self._script("add", _ADD_SCRIPT, [record, self._k("queued"), key], job.id, body, job.run_at, "")
        if done is not _NO_SCRIPT:
            return str(_text(done))
        if job.idempotency_key and not await _maybe_await(c.set(key, job.id, nx=True)):
            existing = await _maybe_await(c.get(key))
            return str(_text(existing)) if existing is not None else job.id
        await _maybe_await(c.set(record, body))
        await _maybe_await(c.zadd(self._k("queued"), {job.id: job.run_at}))
        return job.id

    async def _drain_adapter_list(self) -> None:
        if not self.adapter_list:
            return
        for _ in range(100):
            # An entry stays on the list until its job is saved, in one step with taking it off.
            peek = "take" not in self._no_scripts and getattr(self.client, "eval", None) is not None
            try:
                raw = await _maybe_await(self.client.lindex(self.adapter_list, 0) if peek else self.client.lpop(self.adapter_list))
            except Exception as exc:
                if not peek or not self._refused("take", exc):
                    raise
                continue
            if raw is None:
                return
            try:
                value = json.loads(_text(raw))
                run_at_text = value.get("run_at")
                run_at = _run_at_timestamp(delay_seconds=value.get("delay_seconds"), run_at=datetime.fromisoformat(run_at_text) if run_at_text else None)
                job = JobRecord(id=uuid.uuid4().hex, name=str(value["job_name"]), payload=value.get("payload"), run_at=run_at, retry_policy=RetryPolicy(), idempotency_key=value.get("idempotency_key"))
                body = _dumps(_record_to_dict(job)).encode("utf-8")
                record = self._k("job", job.id)
                key = self._k("idem", job.idempotency_key) if job.idempotency_key else record
            except _BAD_RECORD as exc:
                if peek and await self._script("take", _SKIP_SCRIPT, [self.adapter_list], raw) != 1:
                    continue  # another worker took it
                log_event("job.invalid", level=30, source=self.adapter_list, error_kind=type(exc).__name__, error_message=str(exc))
                continue
            if peek:
                await self._script("take", _ADD_SCRIPT, [record, self._k("queued"), key, self.adapter_list], job.id, body, job.run_at, raw)
            else:
                await self.add(job)

    async def claim(self, worker: str, lease_until: float, now: float, names: Optional[Collection[str]] = None) -> Optional[JobRecord]:
        c, queued, running = self.client, self._k("queued"), self._k("running")
        await self._drain_adapter_list()
        now = max(now, time.time())  # jobs taken from the adapter list just now are due
        expired = await _maybe_await(c.zrangebyscore(running, "-inf", now, start=0, num=20))
        for raw_id in expired or []:
            job_id = str(_text(raw_id))
            if await self._script("expire", _EXPIRE_SCRIPT, [running, queued], job_id, now) is _NO_SCRIPT:
                if await _maybe_await(c.zrem(running, job_id)):
                    await _maybe_await(c.zadd(queued, {job_id: now}))
        if names is not None and time.monotonic() < self._rest_until:
            return None
        began, start, size = time.monotonic(), 0, 10
        while True:
            due = await _maybe_await(c.zrangebyscore(queued, "-inf", now, start=start, num=size)) or []
            ids = [str(_text(raw_id)) for raw_id in due]
            if names is not None:
                ids = [i for i in ids if not (i in self._others and self._others[i][1] > now and self._others[i][0] not in names)]
            # Beyond the first few, everything so far was another queue's: read the rest in bulk.
            bulk = dict(zip(ids, await self._each("get", [(self._k("job", i),) for i in ids]))) if start else {}
            for job_id in ids:
                try:
                    raw, job = (bulk[job_id], self._parse(bulk[job_id])) if start else await self._read(job_id)
                except _BAD_RECORD as exc:
                    log_event("job.invalid", level=40, job_id=job_id, error_kind=type(exc).__name__, error_message=str(exc))
                    await _maybe_await(c.zrem(queued, job_id))
                    continue
                if job is None:
                    await _maybe_await(c.zrem(queued, job_id))
                    continue
                if job.status == "running" and (job.lease_until or 0) > now:
                    continue  # its worker renewed the lease just now
                if _for_others(job, names, now):
                    if len(self._others) >= 100_000:
                        self._others.clear()
                    self._others[job_id] = (job.name, max(job.run_at, job.updated_at) + UNHANDLED_AFTER)
                    _note_waiting(self._waiting, job.name)
                    continue
                job = await self._take(job_id, raw, job, worker, lease_until + time.monotonic() - began, now)
                if job is not None:
                    return job
            if len(due) < size:
                break
            start, size = start + len(due), 1000
        # Reading past a long line of other queues' jobs is work: rest in proportion to it.
        took = time.monotonic() - began
        if took > 0.05:
            self._rest_until = time.monotonic() + min(10 * took, 5.0)
        return None

    async def _take(self, job_id: str, raw: Any, job: JobRecord, worker: str, lease_until: float, now: float) -> Optional[JobRecord]:
        """Move a queued job to ``running`` under ``worker``'s lease. None when another worker was first."""
        queued, running = self._k("queued"), self._k("running")
        keys = [self._k("job", job_id), queued, queued, running]
        if job.status in ("succeeded", "failed"):  # done already; only a stray entry is left
            if await self._script("move", _MOVE_SCRIPT, keys, job_id, raw, "", 0) is _NO_SCRIPT:
                await _maybe_await(self.client.zrem(queued, job_id))
            return None

        def lease(j: JobRecord) -> JobRecord:
            j.status, j.attempts, j.lease_until, j.worker, j.updated_at = "running", j.attempts + 1, lease_until, worker, now
            return j

        lease(job)
        moved = await self._script("move", _MOVE_SCRIPT, keys, job_id, raw, _dumps(_record_to_dict(job)), lease_until)
        if moved is not _NO_SCRIPT:
            return job if moved == 1 else None
        if not await _maybe_await(self.client.zrem(queued, job_id)):
            return None
        fresh = await self._load(job_id)
        if fresh is None:
            return None
        await self._save(lease(fresh))
        await _maybe_await(self.client.zadd(running, {job_id: lease_until}))
        return fresh

    def _owns(self, job: Optional[JobRecord], worker: str) -> bool:
        return job is not None and job.status == "running" and job.worker == worker

    async def _update(self, job_id: str, worker: str, change: Callable[[JobRecord], tuple[bytes, float]], to: str) -> Any:
        """Write a new record for a job this worker holds and put it in the set ``to``: True, False, or ``_NO_SCRIPT``."""
        keys = [self._k("job", job_id), self._k("running"), self._k("queued"), self._k(to)]
        for _ in range(5):
            raw, current = await self._read(job_id)
            if current is None or not self._owns(current, worker):
                return False
            body, score = change(current)
            moved = await self._script("move", _MOVE_SCRIPT, keys, job_id, raw, body, score)
            if moved is _NO_SCRIPT or moved >= 0:
                return moved if moved is _NO_SCRIPT else moved == 1
            # The record changed since it was read, by our own lease renewal most likely.
        return False

    async def extend(self, job_id: str, worker: str, lease_until: float) -> bool:
        def change(current: JobRecord) -> tuple[bytes, float]:
            current.lease_until = lease_until
            return _dumps(_record_to_dict(current)).encode("utf-8"), lease_until

        done = await self._update(job_id, worker, change, "running")
        if done is not _NO_SCRIPT:
            return bool(done)
        current = await self._load(job_id)
        if current is None or not self._owns(current, worker):
            return False
        current.lease_until = lease_until
        await self._save(current)
        await _maybe_await(self.client.zadd(self._k("running"), {job_id: lease_until}))
        return True

    async def _finish(self, job: JobRecord, worker: str) -> bool:
        _storable(job)
        job.lease_until = None
        job.worker = worker if job.status == "succeeded" else None
        score = job.run_at if job.status == "queued" else job.updated_at

        def change(current: JobRecord) -> tuple[bytes, float]:
            try:
                return _dumps(_record_to_dict(job)).encode("utf-8"), score
            except Exception:  # the handler put something in the payload that JSON can't hold
                job.payload = current.payload
                return _dumps(_record_to_dict(job)).encode("utf-8"), score

        done = await self._update(job.id, worker, change, job.status)
        if done is not _NO_SCRIPT:
            return bool(done)
        current = await self._load(job.id)
        if current is None or not self._owns(current, worker) or not await _maybe_await(self.client.zrem(self._k("running"), job.id)):
            return False
        body, score = change(current)
        await _maybe_await(self.client.set(self._k("job", job.id), body))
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
        failed, queued = self._k("failed"), self._k("queued")
        raw, job = await self._read(job_id)
        if job is None or job.status != "failed":
            return False
        job.status, job.attempts, job.error, job.run_at, job.updated_at = "queued", 0, None, now, now
        moved = await self._script("move", _MOVE_SCRIPT, [self._k("job", job_id), failed, failed, queued], job_id, raw, _dumps(_record_to_dict(job)), now)
        if moved is not _NO_SCRIPT:
            return bool(moved == 1)
        if not await _maybe_await(self.client.zrem(failed, job_id)):
            return False
        await self._save(job)
        await _maybe_await(self.client.zadd(self._k("queued"), {job_id: now}))
        return True

    async def counts(self) -> dict[str, int]:
        return {s: int(await _maybe_await(self.client.zcard(self._k(s))) or 0) for s in STATUSES}

    async def prune(self, before: float) -> int:
        removed, started = 0, time.monotonic()
        while True:
            ids = await _maybe_await(self.client.zrangebyscore(self._k("succeeded"), "-inf", before, start=0, num=1000)) or []
            old = [str(_text(raw_id)) for raw_id in ids]
            jobs = []
            for raw in await self._each("get", [(self._k("job", i),) for i in old]):
                try:
                    jobs.append(self._parse(raw))
                except _BAD_RECORD:
                    continue
            await self._each("delete", [(self._k("job", i),) for i in old])
            await self._each("delete", [(self._k("idem", j.idempotency_key),) for j in jobs if j is not None and j.idempotency_key])
            await self._each("zrem", [(self._k("succeeded"), i) for i in old])
            removed += len(old)
            # A worker does this between two jobs: leave the rest of a very long list for next time.
            if len(ids) < 1000 or time.monotonic() - started > 5.0:
                return removed


# --- the queue ----------------------------------------------------------------------------


class JobQueue:
    """A job queue backed by a ``JobStore``, with workers, leases, retries and a failed list.

    - ``@queue.job("name")`` or ``queue.register("name", fn)`` adds a handler. Handlers take the
      payload (or ``payload``, ``job`` and ``queue`` by name), like ``InMemoryJobQueue``.
    - Workers only take jobs they have a handler for, so several queues can share a store. A job
      whose name no worker knows waits, with a warning in the log, and fails after 7 days.
    - ``await queue.enqueue("name", payload, delay_seconds=..., retry=RetryPolicy(...), idempotency_key=...)``
    - A job that runs out of retries is ``"failed"``: list them with ``failed_jobs()`` and run one
      again with ``replay(job_id)``.
    - Workers hold a lease of ``lease_seconds`` on a job and renew it while the handler runs. If a
      worker dies, the job is handed out again once the lease runs out. That counts as an attempt, so
      it needs ``max_retries`` of at least 1: without, the job goes to the failed list instead.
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
        self._claim_takes_names: Optional[bool] = None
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

        A cancelled job keeps its lease and is handed out again once the lease runs out, or goes to the
        failed list if it has no retries left.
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
        if self._claim_takes_names is None:
            try:
                self._claim_takes_names = "names" in signature(self.store.claim).parameters
            except (TypeError, ValueError):
                self._claim_takes_names = False
        more = {"names": tuple(self._handlers)} if self._claim_takes_names else {}
        job = await self.store.claim(self.worker_id, now + self.lease_seconds, now, **more)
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
        try:
            await self._maybe_prune()
        except Exception as exc:  # the jobs are done; old ones can go next time
            log_event("job.store_error", level=40, queue=self.name, error_kind=type(exc).__name__, error_message=str(exc))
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
        wait = interval
        while True:
            await asyncio.sleep(wait)
            try:
                if not await self.store.extend(job.id, self.worker_id, time.time() + self.lease_seconds):
                    return
                wait = interval
            except Exception as exc:  # the lease still has time left: try again soon
                log_event("job.lease_not_renewed", level=30, queue=self.name, job_id=job.id, job_name=job.name, error_kind=type(exc).__name__, error_message=str(exc))
                wait = max(0.05, min(interval / 4.0, 2.0))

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
                result = await run_handler(_call_job_handler(handler, job.payload, job=job, queue=self))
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
