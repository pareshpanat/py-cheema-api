"""Scheduled jobs: run a function every N seconds or on a cron line, once across workers.

    from cheema import Cheema, Scheduler, SQLiteLock

    app = Cheema()
    scheduler = app.add_scheduler(Scheduler(lock=SQLiteLock("scheduler.db")))

    @scheduler.every(minutes=5)
    async def refresh_rates(): ...

    @scheduler.cron("0 2 * * *", timezone="America/Phoenix")
    def nightly_report(): ...          # plain functions run in a thread

Each run has a slot: the time it was due. Workers that share a lock agree on the slots and only
the one that takes a slot's lock runs it, so ``cheema run --workers 4`` runs each job once.
``MemoryLock`` (the default) covers one process, ``SQLiteLock`` every process on one machine
and ``RedisLock`` (``[redis]`` extra) every machine. Anything with the two ``SchedulerLock``
methods works too, such as a lock table in your own database.

Runs that were due while the app was down aren't caught up; a run that starts more than
``misfire_grace`` seconds late is skipped and logged. By default a job doesn't overlap itself:
if the last run is still going, anywhere, the next slot is skipped.
"""
from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import os
import random
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo
from datetime import timezone as dt_timezone
from typing import Any, Callable, Optional, Protocol, Union

from ._handlers import CANCELLED_INSIDE
from .annotations import signature
from .jobstore import OwnThread, open_sqlite
from .logs import log_event

__all__ = [
    "Scheduler",
    "ScheduledJob",
    "CronExpression",
    "Every",
    "Cron",
    "SchedulerLock",
    "MemoryLock",
    "SQLiteLock",
    "RedisLock",
]

# -- cron -----------------------------------------------------------------------------------------

_MONTHS = {name: i for i, name in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}
_DAYS = {name: i for i, name in enumerate(("sun", "mon", "tue", "wed", "thu", "fri", "sat"))}
_MACROS = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}
_FIELDS = (("minute", 0, 59, None), ("hour", 0, 23, None), ("day of month", 1, 31, None), ("month", 1, 12, _MONTHS), ("day of week", 0, 7, _DAYS))


class _LocalZone(tzinfo):
    """The server's own zone, asked for each date, so clock changes later in the year count."""

    def utcoffset(self, dt: Optional[datetime]) -> Optional[timedelta]:
        return None if dt is None else dt.replace(tzinfo=None).astimezone().utcoffset()

    def dst(self, dt: Optional[datetime]) -> Optional[timedelta]:
        return None

    def tzname(self, dt: Optional[datetime]) -> Optional[str]:
        return "local" if dt is None else dt.replace(tzinfo=None).astimezone().tzname()

    def fromutc(self, dt: datetime) -> datetime:
        local = dt.replace(tzinfo=dt_timezone.utc).astimezone()
        wall = local.replace(tzinfo=self, fold=0)
        # In the hour that the clocks repeat, fold=1 is the second time round.
        return wall if wall.utcoffset() == local.utcoffset() else wall.replace(fold=1)

    def __repr__(self) -> str:
        return "local"

    __str__ = __repr__


def _resolve_tz(value: Union[str, tzinfo, None]) -> tzinfo:
    if value is None:
        return dt_timezone.utc
    if isinstance(value, tzinfo):
        return value
    if str(value).upper() in ("UTC", "Z"):
        return dt_timezone.utc
    if str(value).lower() == "local":
        return _LocalZone()
    from zoneinfo import ZoneInfo

    try:
        return ZoneInfo(str(value))
    except Exception as exc:
        raise ValueError(f"unknown time zone {value!r}") from exc


def _parse_field(text: str, label: str, low: int, high: int, names: Optional[dict[str, int]]) -> set[int]:
    def number(token: str) -> int:
        lowered = token.lower()
        if names and lowered in names:
            return names[lowered]
        if not token.isdigit():
            raise ValueError(f"bad {label} value {token!r}")
        value = int(token)
        if not low <= value <= high:
            raise ValueError(f"{label} value {value} is outside {low}-{high}")
        return value

    values: set[int] = set()
    for part in text.split(","):
        if not part:
            raise ValueError(f"empty item in the {label} field")
        base, _, step_text = part.partition("/")
        step = 1
        if step_text:
            if not step_text.isdigit() or int(step_text) < 1:
                raise ValueError(f"bad step {step_text!r} in the {label} field")
            step = int(step_text)
        if base in ("*", "?"):
            start, end = low, high
        elif "-" in base:
            a, _, b = base.partition("-")
            start, end = number(a), number(b)
            if start > end:
                raise ValueError(f"range {base!r} in the {label} field runs backwards")
        else:
            start = number(base)
            end = high if step_text else start
        values.update(range(start, end + 1, step))
    return values


class CronExpression:
    """A five-field cron line: minute, hour, day of month, month, day of week.

    Fields take ``*``, numbers, ranges (``1-5``), lists (``1,15``), steps (``*/10``, ``8-18/2``)
    and names (``jan``, ``mon-fri``). Day of week runs 0-6 from Sunday, and 7 is Sunday too. As in
    classic cron, when both day fields are set a day matches either; ``*`` and ``*/1`` don't count as
    set, a step such as ``*/2`` does. ``@hourly``, ``@daily``,
    ``@weekly``, ``@monthly`` and ``@yearly`` work too. Times are wall-clock times in ``timezone``
    (UTC by default): a time the clocks skip in spring doesn't run that day, and a time the
    clocks repeat in autumn runs once.
    """

    def __init__(self, expression: str, timezone: Union[str, tzinfo, None] = None):
        text = " ".join(str(expression).split())
        self.expression = text
        text = _MACROS.get(text.lower(), text)
        parts = text.split(" ")
        if len(parts) != 5:
            raise ValueError(f"a cron line needs 5 fields (minute hour day month weekday), got {len(parts)} in {expression!r}")
        sets = [_parse_field(p, *spec) for p, spec in zip(parts, _FIELDS)]
        self.minutes, self.hours, self.days, self.months, weekdays = sets
        self.weekdays = {d % 7 for d in weekdays}
        self._any_day = parts[2] in ("*", "?", "*/1")
        self._any_weekday = parts[4] in ("*", "?", "*/1")
        self.tz = _resolve_tz(timezone)
        self.timezone = getattr(self.tz, "key", None) or str(self.tz)
        if not any(self._day_possible(m) for m in self.months):
            raise ValueError(f"cron line {expression!r} never runs")

    def _day_possible(self, month: int) -> bool:
        if not self._any_weekday:
            return True
        return min(self.days) <= (29 if month == 2 else 30 if month in (4, 6, 9, 11) else 31)

    def _day_matches(self, day: datetime) -> bool:
        dom = day.day in self.days
        dow = (day.weekday() + 1) % 7 in self.weekdays
        if self._any_day and self._any_weekday:
            return True
        if self._any_day:
            return dow
        if self._any_weekday:
            return dom
        return dom or dow

    def next_after(self, after: datetime) -> datetime:
        """The first run strictly after ``after`` (an aware datetime), as an aware datetime in UTC."""
        if after.tzinfo is None:
            raise ValueError("next_after needs an aware datetime")
        wall = after.astimezone(self.tz).replace(tzinfo=None, second=0, microsecond=0) + timedelta(minutes=1)
        limit = wall + timedelta(days=366 * 8)
        while wall < limit:
            if wall.month not in self.months:
                year, month = (wall.year + 1, 1) if wall.month == 12 else (wall.year, wall.month + 1)
                wall = datetime(year, month, 1)
                continue
            if not self._day_matches(wall):
                wall = datetime(wall.year, wall.month, wall.day) + timedelta(days=1)
                continue
            if wall.hour not in self.hours:
                wall = datetime(wall.year, wall.month, wall.day, wall.hour) + timedelta(hours=1)
                continue
            if wall.minute not in self.minutes:
                wall += timedelta(minutes=1)
                continue
            aware = wall.replace(tzinfo=self.tz, fold=0)
            utc = aware.astimezone(dt_timezone.utc)
            if utc.astimezone(self.tz).replace(tzinfo=None) == wall and utc > after:
                return utc
            wall += timedelta(minutes=1)
        raise ValueError(f"cron line {self.expression!r} has no run in the next 8 years")

    def __repr__(self) -> str:
        return f"CronExpression({self.expression!r}, timezone={self.timezone!r})"


# -- triggers ---------------------------------------------------------------------------------------


class Trigger(Protocol):
    def next_slot(self, after: float) -> float: ...

    def describe(self) -> dict[str, Any]: ...


class Every:
    """Every ``seconds``. Slots line up on multiples of the interval since ``offset`` (seconds after
    the Unix epoch), so every worker computes the same slots; ``every(hours=24, offset=3600*2)``
    runs at 02:00 UTC each day."""

    def __init__(self, seconds: float, *, offset: float = 0.0):
        seconds = float(seconds)
        if not seconds > 0:
            raise ValueError("the interval must be more than 0 seconds")
        self.seconds = seconds
        self.offset = float(offset) % seconds

    def next_slot(self, after: float) -> float:
        n = (after - self.offset) // self.seconds + 1
        slot = self.offset + n * self.seconds
        return slot if slot > after else slot + self.seconds

    def describe(self) -> dict[str, Any]:
        out: dict[str, Any] = {"type": "every", "seconds": self.seconds}
        if self.offset:
            out["offset"] = self.offset
        return out


class Cron:
    def __init__(self, expression: Union[str, CronExpression], *, timezone: Union[str, tzinfo, None] = None):
        self.expression = expression if isinstance(expression, CronExpression) else CronExpression(expression, timezone)

    def next_slot(self, after: float) -> float:
        return self.expression.next_after(datetime.fromtimestamp(after, dt_timezone.utc)).timestamp()

    def describe(self) -> dict[str, Any]:
        return {"type": "cron", "expression": self.expression.expression, "timezone": self.expression.timezone}


# -- locks ----------------------------------------------------------------------------------------


class SchedulerLock(Protocol):
    """What the scheduler needs from a lock. ``acquire`` returns True when this caller now holds
    ``key`` for ``ttl`` seconds (expired holders don't count) and False when someone else does.
    ``release`` gives up a key this caller holds. ``connect`` and ``close`` are optional."""

    async def acquire(self, key: str, owner: str, ttl: float) -> bool: ...

    async def release(self, key: str, owner: str) -> None: ...


class MemoryLock:
    """Locks inside this process only. Fine for one process; use ``SQLiteLock`` or ``RedisLock``
    when more than one process runs the app."""

    kind = "memory"

    def __init__(self) -> None:
        self._held: dict[str, tuple[str, float]] = {}

    async def acquire(self, key: str, owner: str, ttl: float) -> bool:
        now = time.time()
        if len(self._held) > 1024:
            self._held = {k: v for k, v in self._held.items() if v[1] > now}
        held = self._held.get(key)
        if held is not None and held[1] > now and held[0] != owner:
            return False
        self._held[key] = (owner, now + ttl)
        return True

    async def release(self, key: str, owner: str) -> None:
        held = self._held.get(key)
        if held is not None and held[0] == owner:
            del self._held[key]


class SQLiteLock:
    """Locks in a SQLite file (stdlib ``sqlite3``), shared by every process on one machine, such as
    the workers of ``cheema run --workers 4``. Don't put the file on a network drive."""

    kind = "sqlite"

    def __init__(self, path: Union[str, "os.PathLike[str]"] = "cheema-scheduler.db", *, table: str = "cheema_scheduler_locks"):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
            raise ValueError("table must be a plain SQL name")
        self.path = os.fspath(path)
        self.table = table
        self._conn: Optional[sqlite3.Connection] = None
        self._guard = threading.Lock()
        self._thread = OwnThread("cheema-lock")

    def _connection(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = open_sqlite(self.path, 10.0, f"CREATE TABLE IF NOT EXISTS {self.table} (key TEXT PRIMARY KEY, owner TEXT NOT NULL, expires REAL NOT NULL)")
        return self._conn

    def _acquire(self, key: str, owner: str, ttl: float) -> bool:
        with self._guard:
            conn = self._connection()
            now = time.time()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(f"DELETE FROM {self.table} WHERE expires <= ?", (now,))
                row = conn.execute(f"SELECT owner FROM {self.table} WHERE key = ?", (key,)).fetchone()
                if row is not None and row[0] != owner:
                    conn.execute("COMMIT")
                    return False
                conn.execute(f"INSERT OR REPLACE INTO {self.table} (key, owner, expires) VALUES (?, ?, ?)", (key, owner, now + ttl))
                conn.execute("COMMIT")
                return True
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def _release(self, key: str, owner: str) -> None:
        with self._guard:
            self._connection().execute(f"DELETE FROM {self.table} WHERE key = ? AND owner = ?", (key, owner))

    async def connect(self) -> None:
        await self._thread.run(self._connection)

    async def close(self) -> None:
        def _close() -> None:
            with self._guard:
                conn, self._conn = self._conn, None
                if conn is not None:
                    conn.close()

        await self._thread.run(_close)
        self._thread.stop()

    async def acquire(self, key: str, owner: str, ttl: float) -> bool:
        return await self._thread.run(self._acquire, key, owner, ttl)

    async def release(self, key: str, owner: str) -> None:
        await self._thread.run(self._release, key, owner)


_RELEASE_SCRIPT = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"


class RedisLock:
    """Locks in Redis (``pip install 'py-cheema-api[redis]'``), shared by workers on any machine.
    Pass a ``url``, a redis-py asyncio ``client`` or a connected ``RedisDatabase``."""

    kind = "redis"

    def __init__(self, url: Optional[str] = None, *, client: Any = None, database: Any = None, prefix: str = "cheema:scheduler"):
        if url is None and client is None and database is None:
            raise TypeError("RedisLock needs a url, a client or a database")
        self.url = url
        self.prefix = prefix
        self._given_client = client
        self._database = database
        self._client: Any = None
        self._owns_client = False

    async def connect(self) -> None:
        from .databases.extras import _need

        if self._client is not None:
            return
        if self._given_client is not None:
            self._client = self._given_client
        elif self._database is not None:
            self._client = getattr(self._database, "client", None)
            if self._client is None:
                raise RuntimeError("the Redis database isn't connected yet: add it with app.add_database() before the scheduler")
        else:
            redis_asyncio = _need("redis.asyncio", "redis", "RedisLock")
            self._client = redis_asyncio.from_url(self.url)
            self._owns_client = True

    async def close(self) -> None:
        from .databases.extras import _maybe_await

        client, self._client = self._client, None
        if client is not None and self._owns_client:
            closer = getattr(client, "aclose", None) or getattr(client, "close", None)
            if closer is not None:
                await _maybe_await(closer())
        self._owns_client = False

    async def acquire(self, key: str, owner: str, ttl: float) -> bool:
        if self._client is None:
            await self.connect()
        full = f"{self.prefix}:{key}"
        if await self._client.set(full, owner, nx=True, px=max(1, int(ttl * 1000))):
            return True
        current = await self._client.get(full)
        if isinstance(current, bytes):
            current = current.decode()
        if current == owner:
            await self._client.pexpire(full, max(1, int(ttl * 1000)))
            return True
        return False

    async def release(self, key: str, owner: str) -> None:
        if self._client is None:
            return
        await self._client.eval(_RELEASE_SCRIPT, 1, f"{self.prefix}:{key}", owner)


# -- jobs -----------------------------------------------------------------------------------------


@dataclass
class ScheduledJob:
    name: str
    fn: Callable[[], Any]
    trigger: Any
    timeout: Optional[float] = None
    overlap: bool = False
    jitter: float = 0.0
    run_on_start: bool = False
    paused: bool = False
    next_run: Optional[float] = None
    last_run: Optional[float] = None
    last_duration: Optional[float] = None
    last_status: Optional[str] = None
    last_error: Optional[str] = None
    runs: int = 0
    failures: int = 0
    skipped: int = 0
    running: int = 0
    _task: Optional["asyncio.Task[None]"] = field(default=None, repr=False)

    def info(self) -> dict[str, Any]:
        def iso(ts: Optional[float]) -> Optional[str]:
            return None if ts is None else datetime.fromtimestamp(ts, dt_timezone.utc).isoformat().replace("+00:00", "Z")

        return {
            "name": self.name,
            "target": f"{getattr(self.fn, '__module__', '?')}.{getattr(self.fn, '__qualname__', repr(self.fn))}",
            "trigger": self.trigger.describe(),
            "paused": self.paused,
            "running": self.running > 0,
            "next_run": iso(self.next_run),
            "last_run": iso(self.last_run),
            "last_duration_seconds": None if self.last_duration is None else round(self.last_duration, 6),
            "last_status": self.last_status,
            "last_error": self.last_error,
            "runs": self.runs,
            "failures": self.failures,
            "skipped": self.skipped,
        }


def _seconds(seconds: Optional[float], minutes: Optional[float], hours: Optional[float], days: Optional[float]) -> float:
    total = (seconds or 0) + (minutes or 0) * 60 + (hours or 0) * 3600 + (days or 0) * 86400
    if not total > 0:
        raise ValueError("give an interval: seconds=, minutes=, hours= or days=")
    return float(total)


class Scheduler:
    """Runs jobs on intervals and cron lines. Add it with ``app.add_scheduler(scheduler)``, which
    starts it once the app has started and stops it before shutdown; or call ``start``/``stop``.

    ``lock`` decides how far "once" reaches (see the module docs). ``misfire_grace`` is how late a
    run may start before it's skipped; ``shutdown_timeout`` is how long ``stop`` waits for running
    jobs before cancelling them.

    ``name`` tells schedulers that share a lock apart: give each its own (the default is ``"scheduler"``),
    or jobs with the same name share their runs. Apps that share a Redis set ``RedisLock(prefix=...)``.
    """

    def __init__(self, *, lock: Optional[Any] = None, name: str = "scheduler", misfire_grace: float = 60.0, shutdown_timeout: float = 30.0, clock: Callable[[], float] = time.time):
        self.name = name
        self.lock = lock if lock is not None else MemoryLock()
        self.misfire_grace = float(misfire_grace)
        self.shutdown_timeout = float(shutdown_timeout)
        self._clock = clock
        self._jobs: dict[str, ScheduledJob] = {}
        self._owner = f"{os.getpid()}-{uuid.uuid4().hex[:12]}"
        self._running = False
        self._runs: set["asyncio.Task[Any]"] = set()
        self._threads: set["asyncio.Task[Any]"] = set()  # threads whose run was cancelled and that still work
        self._connected = False

    # -- registering ----------------------------------------------------------------------------
    def add(self, fn: Callable[[], Any], trigger: Any, *, name: Optional[str] = None, timeout: Optional[float] = None, overlap: bool = False, jitter: float = 0.0, run_on_start: bool = False) -> ScheduledJob:
        """Add ``fn`` (async or plain, no arguments) to run on ``trigger`` (``Every`` or ``Cron``)."""
        if not callable(fn):
            raise TypeError("a scheduled job must be callable")
        try:
            required = [p for p in signature(fn).parameters.values() if p.default is p.empty and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)]
        except (TypeError, ValueError):
            required = []
        if required:
            raise TypeError(f"scheduled job {getattr(fn, '__name__', fn)!r} must take no arguments (it needs {', '.join(p.name for p in required)})")
        job_name = name or f"{getattr(fn, '__module__', '')}.{getattr(fn, '__qualname__', getattr(fn, '__name__', 'job'))}".lstrip(".")
        if job_name in self._jobs:
            raise ValueError(f"a scheduled job named {job_name!r} already exists")
        if timeout is not None and not timeout > 0:
            raise ValueError("timeout must be more than 0 seconds")
        if jitter < 0:
            raise ValueError("jitter can't be negative")
        job = ScheduledJob(job_name, fn, trigger, timeout=timeout, overlap=overlap, jitter=float(jitter), run_on_start=run_on_start)
        self._jobs[job_name] = job
        if self._running:
            job._task = asyncio.get_running_loop().create_task(self._loop(job), name=f"cheema-scheduler:{job_name}")
        return job

    def every(self, seconds: Optional[float] = None, *, minutes: Optional[float] = None, hours: Optional[float] = None, days: Optional[float] = None, offset: float = 0.0, name: Optional[str] = None, timeout: Optional[float] = None, overlap: bool = False, jitter: float = 0.0, run_on_start: bool = False) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Decorator: run the function every interval. ``jitter`` adds up to that many seconds of
        random delay to each run; ``run_on_start`` also runs it as the scheduler starts, once across the
        workers that share the lock and start within a minute of each other."""
        trigger = Every(_seconds(seconds, minutes, hours, days), offset=offset)

        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            self.add(fn, trigger, name=name, timeout=timeout, overlap=overlap, jitter=jitter, run_on_start=run_on_start)
            return fn

        return decorator

    def cron(self, expression: str, *, timezone: Union[str, tzinfo, None] = None, name: Optional[str] = None, timeout: Optional[float] = None, overlap: bool = False, jitter: float = 0.0, run_on_start: bool = False) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Decorator: run the function on a cron line (see ``CronExpression``), UTC by default."""
        trigger = Cron(expression, timezone=timezone)

        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            self.add(fn, trigger, name=name, timeout=timeout, overlap=overlap, jitter=jitter, run_on_start=run_on_start)
            return fn

        return decorator

    def remove(self, name: str) -> None:
        job = self._job(name)
        del self._jobs[name]
        if job._task is not None:
            job._task.cancel()

    def pause(self, name: str) -> None:
        self._job(name).paused = True

    def resume(self, name: str) -> None:
        self._job(name).paused = False

    def _job(self, name: str) -> ScheduledJob:
        try:
            return self._jobs[name]
        except KeyError:
            raise KeyError(f"no scheduled job named {name!r}") from None

    @property
    def jobs(self) -> dict[str, ScheduledJob]:
        return dict(self._jobs)

    @property
    def running(self) -> bool:
        return self._running

    def info(self) -> dict[str, Any]:
        return {
            "running": self._running,
            "lock": getattr(self.lock, "kind", type(self.lock).__name__),
            "jobs": [job.info() for job in self._jobs.values()],
        }

    # -- lifecycle ------------------------------------------------------------------------------
    async def connect(self) -> None:
        connect = getattr(self.lock, "connect", None)
        if connect is not None and not self._connected:
            await connect()
        self._connected = True

    async def close(self) -> None:
        await self.stop()
        for task in list(self._threads):
            task.cancel()  # no lock to keep or give back after this; what these threads hold runs out by itself
        closer = getattr(self.lock, "close", None)
        if closer is not None and self._connected:
            await closer()
        self._connected = False

    async def start(self) -> None:
        if self._running:
            return
        await self.connect()
        self._running = True
        loop = asyncio.get_running_loop()
        for job in self._jobs.values():
            job._task = loop.create_task(self._loop(job), name=f"cheema-scheduler:{job.name}")
        log_event("scheduler.started", scheduler=self.name, jobs=len(self._jobs), lock=getattr(self.lock, "kind", type(self.lock).__name__))

    async def stop(self, timeout: Optional[float] = None) -> None:
        """Stop starting runs, wait up to ``timeout`` (``shutdown_timeout``) for running ones, then cancel them."""
        if not self._running:
            return
        self._running = False
        loops = [job._task for job in self._jobs.values() if job._task is not None]
        for task in loops:
            task.cancel()
        await asyncio.gather(*loops, return_exceptions=True)
        for job in self._jobs.values():
            job._task = None
            job.next_run = None
        runs = list(self._runs)
        if runs:
            done, pending = await asyncio.wait(runs, timeout=self.shutdown_timeout if timeout is None else timeout)
            for task in pending:
                task.cancel()
            if pending:
                log_event("scheduler.cancelled", level=30, scheduler=self.name, jobs=len(pending))
                await asyncio.gather(*pending, return_exceptions=True)
        log_event("scheduler.stopped", scheduler=self.name)

    async def run_now(self, name: str) -> str:
        """Run a job here and now, outside its schedule, and return its status. It still won't
        overlap a running copy unless the job allows overlap."""
        job = self._job(name)
        return await self._run(job, self._clock(), manual=True)

    # -- the loop -------------------------------------------------------------------------------
    async def _loop(self, job: ScheduledJob) -> None:
        try:
            if job.run_on_start and not job.paused:
                self._spawn(job, self._clock(), key=self._key(f"start:{job.name}"))
            while self._running:
                now = self._clock()
                slot = job.trigger.next_slot(now)
                job.next_run = slot
                delay = slot - now + (random.uniform(0, job.jitter) if job.jitter else 0.0)
                await _sleep_until(self._clock, self._clock() + max(0.0, delay))
                await asyncio.sleep(0)  # always yield, even when the run is already due
                if not self._running:
                    return
                if job.paused:
                    continue
                late = self._clock() - slot - job.jitter
                if late > self.misfire_grace:
                    job.skipped += 1
                    job.last_status = "missed"
                    log_event("scheduler.missed", level=30, job=job.name, late_seconds=round(late, 3))
                    continue
                self._spawn(job, slot)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - a bug in a trigger
            log_event("scheduler.loop_failed", level=40, job=job.name, error=repr(exc))

    def _spawn(self, job: ScheduledJob, slot: float, *, manual: bool = False, key: Optional[str] = None) -> None:
        task = asyncio.get_running_loop().create_task(self._run(job, slot, manual=manual, key=key), name=f"cheema-scheduled:{job.name}")
        self._runs.add(task)
        task.add_done_callback(self._runs.discard)

    def _key(self, key: str) -> str:
        # Only other names go into the key, so workers on an older version still share the usual ones.
        return key if self.name == "scheduler" else f"{self.name}:{key}"

    async def _run(self, job: ScheduledJob, slot: float, *, manual: bool = False, key: Optional[str] = None) -> str:
        # Each worker draws its own jitter: the slot's lock must outlive the last one that may still try.
        ttl = max(_lock_ttl(job), job.jitter + self.misfire_grace + 60.0)
        if key is not None:
            if not await self._take(key, 60.0):
                return "taken"
        elif not manual and not await self._take(self._key(f"slot:{job.name}:{int(slot * 1000)}"), ttl):
            return "taken"
        running_key = self._key(f"running:{job.name}")
        lock_ttl = RUNNING_TTL
        renewer: Optional[asyncio.Task] = None
        if not job.overlap:
            # Count the run before waiting on the shared lock, so a second run in this process
            # (run on start, run now) can't slip in while the lock call is in flight.
            if job.running:
                return self._skip(job)
            job.running += 1
            try:
                taken = await self._take(running_key, lock_ttl)
            except BaseException:
                job.running -= 1
                raise
            if not taken:
                job.running -= 1
                return self._skip(job)
            renewer = asyncio.create_task(self._keep_lock(running_key, lock_ttl))
        else:
            job.running += 1
        started = self._clock()
        job.last_run = started
        perf = time.perf_counter()
        status = "succeeded"
        work: Optional["asyncio.Future[Any]"] = None
        in_thread = False
        try:
            work = _start(job.fn)
            in_thread = not isinstance(work, asyncio.Task)
            done, _ = await asyncio.wait({work}, timeout=job.timeout)
            if work in done:
                result = _result(work)
                if inspect.isawaitable(result):  # a function that handed back a coroutine, such as a lambda
                    work, in_thread = asyncio.ensure_future(result), False
                    left = None if job.timeout is None else max(0.0, job.timeout - (time.perf_counter() - perf))
                    done, _ = await asyncio.wait({work}, timeout=left)
            if work in done:
                _result(work)
                job.last_error = None
            else:
                status = "timed_out"
                job.failures += 1
                job.last_error = f"took longer than {job.timeout:g} s"
                log_event("scheduler.timed_out", level=40, job=job.name, timeout_seconds=job.timeout)
                if not in_thread:
                    work.cancel()
                # A thread can't be stopped. Keep the run counted, and the lock held, until it
                # ends, so the next slot doesn't start a second copy next to it.
                await asyncio.wait({work})
                if not work.cancelled():
                    work.exception()
        except asyncio.CancelledError:
            status = "cancelled"
            job.last_error = "cancelled at shutdown"
            if work is not None and not in_thread:
                work.cancel()
            raise
        except Exception as exc:
            status = "failed"
            job.failures += 1
            job.last_error = f"{type(exc).__name__}: {exc}"[:500]
            log_event("scheduler.failed", level=40, job=job.name, error_kind=type(exc).__name__, error_message=str(exc))
        finally:
            job.runs += 1
            job.last_duration = time.perf_counter() - perf
            job.last_status = status
            if status == "cancelled" and in_thread and work is not None and not work.done():
                # The caller is gone but the thread works on. Count it, and keep its lock, until it
                # ends, so no second copy starts next to it.
                rest = asyncio.create_task(self._outlast(job, work, renewer, running_key))
                self._threads.add(rest)
                rest.add_done_callback(self._threads.discard)
                if renewer is not None:
                    rest.add_done_callback(lambda _: renewer.cancel())
            else:
                await self._ended(job, renewer, running_key)
        if status == "succeeded":
            log_event("scheduler.ran", level=10, job=job.name, seconds=round(job.last_duration, 6), manual=manual)
        return status

    async def _ended(self, job: ScheduledJob, renewer: Optional["asyncio.Task[Any]"], running_key: str) -> None:
        if renewer is not None:
            renewer.cancel()
        job.running -= 1
        if not job.overlap:
            try:
                await asyncio.shield(self._give_back(running_key))
            except Exception:
                pass

    async def _outlast(self, job: ScheduledJob, work: "asyncio.Future[Any]", renewer: Optional["asyncio.Task[Any]"], running_key: str) -> None:
        try:
            await asyncio.wait({work})
        except asyncio.CancelledError:  # the scheduler closed
            job.running -= 1
            raise
        if not work.cancelled():
            work.exception()
        await self._ended(job, renewer, running_key)

    def _skip(self, job: ScheduledJob) -> str:
        job.skipped += 1
        job.last_status = "skipped"
        log_event("scheduler.skipped", job=job.name, reason="still running")
        return "skipped"

    async def _keep_lock(self, key: str, ttl: float) -> None:
        # Refresh the running lock while a long run goes on, so it doesn't expire mid-run.
        while True:
            await asyncio.sleep(_renew_interval(ttl))
            await self._take(key, ttl)

    async def _take(self, key: str, ttl: float) -> bool:
        try:
            return bool(await self.lock.acquire(key, self._owner, ttl))
        except Exception as exc:
            log_event("scheduler.lock_failed", level=40, key=key, error=repr(exc))
            return False

    async def _give_back(self, key: str) -> None:
        try:
            await self.lock.release(key, self._owner)
        except Exception as exc:
            log_event("scheduler.lock_failed", level=30, key=key, error=repr(exc))


# A run renews its lock every third of this, so a worker that was killed holds the job up for a minute at most.
RUNNING_TTL = 60.0


def _lock_ttl(job: ScheduledJob) -> float:
    period = job.trigger.seconds if isinstance(job.trigger, Every) else 60.0
    return float(min(max(2 * period, 300.0), 86400.0))


def _renew_interval(ttl: float) -> float:
    return max(ttl / 3.0, 1.0)


def _start(fn: Callable[[], Any]) -> "asyncio.Future[Any]":
    """Start a job: a task for a coroutine function, a thread for anything else."""
    if inspect.iscoroutinefunction(fn) or inspect.iscoroutinefunction(getattr(fn, "__call__", None)):
        return asyncio.ensure_future(fn())
    loop = asyncio.get_running_loop()
    return loop.run_in_executor(None, functools.partial(contextvars.copy_context().run, fn))


def _result(work: "asyncio.Future[Any]") -> Any:
    try:
        return work.result()
    except asyncio.CancelledError as exc:  # the job's own: this task isn't the one being cancelled
        raise RuntimeError(CANCELLED_INSIDE) from exc


async def _sleep_until(clock: Callable[[], float], deadline: float) -> None:
    # Sleep in steps of at most a minute, so a clock change or a suspended laptop catches up.
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            return
        await asyncio.sleep(min(remaining, 60.0))


