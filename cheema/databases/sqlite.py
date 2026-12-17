"""SQLite backend on the standard library's ``sqlite3``, with calls run in worker threads."""
from __future__ import annotations

import asyncio
import sqlite3
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Iterable, Mapping, Optional, Sequence, Union

from .base import BaseDatabase

Params = Union[Sequence[Any], Mapping[str, Any], None]

_DEFAULT_PRAGMAS = {"foreign_keys": "on", "busy_timeout": 5000}


class SQLiteConnection:
    """One pooled ``sqlite3`` connection. Every call runs in a worker thread, so the event loop never waits on disk.

    Rows come back as dicts. Placeholders are SQLite's own: ``?`` or ``:name``.
    """

    __slots__ = ("raw", "_db", "_depth")

    def __init__(self, raw: sqlite3.Connection, db: "SQLiteDatabase"):
        self.raw = raw
        self._db = db
        self._depth = 0

    async def _run(self, statement: str, fn, *args):
        started = time.perf_counter()
        error: Optional[BaseException] = None
        try:
            return await asyncio.to_thread(fn, *args)
        except BaseException as exc:
            error = exc
            raise
        finally:
            self._db._record(statement, started, error)

    async def execute(self, sql: str, params: Params = None) -> int:
        """Run one statement; returns the number of rows changed (``-1`` for statements that change none)."""

        def run():
            cur = self.raw.execute(sql, params or ())
            try:
                return cur.rowcount
            finally:
                cur.close()

        return await self._run(sql, run)

    async def execute_returning_id(self, sql: str, params: Params = None) -> Optional[int]:
        """Run an INSERT and return the new row's id (``lastrowid``)."""

        def run():
            cur = self.raw.execute(sql, params or ())
            try:
                return cur.lastrowid
            finally:
                cur.close()

        return await self._run(sql, run)

    async def executemany(self, sql: str, seq_of_params: Iterable[Params]) -> int:
        rows: list[Any] = [p or () for p in seq_of_params]

        def run():
            cur = self.raw.executemany(sql, rows)
            try:
                return cur.rowcount
            finally:
                cur.close()

        return await self._run(sql, run)

    async def executescript(self, script: str) -> None:
        def run():
            self.raw.executescript(script).close()

        await self._run(script, run)

    async def fetch_all(self, sql: str, params: Params = None) -> list[dict[str, Any]]:
        def run():
            cur = self.raw.execute(sql, params or ())
            try:
                return [dict(row) for row in cur.fetchall()]
            finally:
                cur.close()

        return await self._run(sql, run)

    async def fetch_one(self, sql: str, params: Params = None) -> Optional[dict[str, Any]]:
        def run():
            cur = self.raw.execute(sql, params or ())
            try:
                row = cur.fetchone()
                return dict(row) if row is not None else None
            finally:
                cur.close()

        return await self._run(sql, run)

    async def fetch_val(self, sql: str, params: Params = None, default: Any = None) -> Any:
        def run():
            cur = self.raw.execute(sql, params or ())
            try:
                row = cur.fetchone()
                return row[0] if row is not None else default
            finally:
                cur.close()

        return await self._run(sql, run)

    async def iterate(self, sql: str, params: Params = None, *, batch_size: int = 500) -> AsyncIterator[dict[str, Any]]:
        """Yield rows in batches, so a large result never sits in memory at once."""
        cur = await asyncio.to_thread(self.raw.execute, sql, params or ())
        started = time.perf_counter()
        error: Optional[BaseException] = None
        try:
            while True:
                rows = await asyncio.to_thread(cur.fetchmany, batch_size)
                if not rows:
                    break
                for row in rows:
                    yield dict(row)
        except BaseException as exc:
            error = exc
            raise
        finally:
            await asyncio.to_thread(cur.close)
            self._db._record(sql, started, error)

    @property
    def in_transaction(self) -> bool:
        return self.raw.in_transaction

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator["SQLiteConnection"]:
        """Commit when the block ends, roll back on an error. Nested blocks use savepoints."""
        self._depth += 1
        savepoint = f"cheema_sp_{self._depth}" if self._depth > 1 else None
        begin = f"SAVEPOINT {savepoint}" if savepoint else self._db.begin_statement
        await self._run(begin, self.raw.execute, begin)
        try:
            yield self
        except BaseException:
            undo = f"ROLLBACK TO SAVEPOINT {savepoint}" if savepoint else "ROLLBACK"
            await self._run(undo, self.raw.execute, undo)
            if savepoint:
                await self._run("RELEASE", self.raw.execute, f"RELEASE SAVEPOINT {savepoint}")
            raise
        else:
            done = f"RELEASE SAVEPOINT {savepoint}" if savepoint else "COMMIT"
            await self._run(done, self.raw.execute, done)
        finally:
            self._depth -= 1


class SQLiteDatabase(BaseDatabase):
    """A pool of ``sqlite3`` connections that needs nothing installed.

    ``path`` is a file path, ``":memory:"`` (one shared in-memory database) or a ``file:`` URI.
    Connections use autocommit; wrap writes that belong together in ``async with conn.transaction()``.
    """

    kind = "sqlite"

    def __init__(
        self,
        path: str = ":memory:",
        *,
        name: str = "main",
        pool_size: int = 5,
        acquire_timeout: float = 10.0,
        pragmas: Optional[Mapping[str, Any]] = None,
        begin: str = "BEGIN",
        timeout: float = 5.0,
        slow_query_ms: Optional[float] = None,
        on_connect: Optional[Any] = None,
    ):
        super().__init__(name=name, slow_query_ms=slow_query_ms)
        if pool_size < 1:
            raise ValueError("pool_size must be at least 1")
        self.path = path
        self.memory = path == ":memory:" or "mode=memory" in path
        self.pool_size = 1 if self.memory else int(pool_size)
        self.acquire_timeout = acquire_timeout
        self.pragmas: dict[str, Any] = dict(_DEFAULT_PRAGMAS if pragmas is None else pragmas)
        if not self.memory and pragmas is None:
            self.pragmas.setdefault("journal_mode", "wal")
        if begin.upper() not in ("BEGIN", "BEGIN DEFERRED", "BEGIN IMMEDIATE", "BEGIN EXCLUSIVE"):
            raise ValueError("begin must be BEGIN, BEGIN DEFERRED, BEGIN IMMEDIATE or BEGIN EXCLUSIVE")
        self.begin_statement = begin.upper()
        self.timeout = timeout
        self.on_connect = on_connect
        self._idle: Optional[asyncio.Queue[SQLiteConnection]] = None
        self._all: list[SQLiteConnection] = []

    def _new_connection(self) -> sqlite3.Connection:
        raw = sqlite3.connect(
            self.path,
            timeout=self.timeout,
            check_same_thread=False,
            isolation_level=None,
            uri=self.path.startswith("file:"),
        )
        try:
            raw.row_factory = sqlite3.Row
            for key, value in self.pragmas.items():
                if not str(key).replace("_", "").isalnum():
                    raise ValueError(f"invalid pragma name: {key!r}")
                _pragma(raw, f"PRAGMA {key} = {value!r}" if isinstance(value, str) else f"PRAGMA {key} = {int(value)}", self.timeout)
            if self.on_connect is not None:
                self.on_connect(raw)
        except BaseException:
            raw.close()
            raise
        return raw

    async def _open(self) -> None:
        self._idle = asyncio.Queue()
        self._all = []
        try:
            for _ in range(self.pool_size):
                raw = await asyncio.to_thread(self._new_connection)
                conn = SQLiteConnection(raw, self)
                self._all.append(conn)
                self._idle.put_nowait(conn)
        except BaseException:
            await self._shutdown()
            raise

    async def _shutdown(self) -> None:
        conns, self._all = self._all, []
        self._idle = None
        for conn in conns:
            await asyncio.to_thread(conn.raw.close)

    async def _checkout(self) -> SQLiteConnection:
        assert self._idle is not None
        if self._idle.empty():
            self.stats.waits += 1
        try:
            return await asyncio.wait_for(self._idle.get(), self.acquire_timeout)
        except asyncio.TimeoutError:
            raise TimeoutError(f"no free connection in database {self.name!r} after {self.acquire_timeout}s") from None

    async def _checkin(self, conn: SQLiteConnection) -> None:
        if conn.raw.in_transaction:
            # A transaction left open by the request: never hand it to the next one.
            await asyncio.to_thread(conn.raw.rollback)
        conn._depth = 0
        if self._idle is not None:
            self._idle.put_nowait(conn)

    async def _ping(self) -> bool:
        async with self.acquire() as conn:
            return await asyncio.to_thread(lambda: conn.raw.execute("SELECT 1").fetchone()[0] == 1)

    def info(self) -> dict[str, Any]:
        data = super().info()
        data.update({"pool_size": self.pool_size, "idle": self._idle.qsize() if self._idle is not None else 0})
        return data


def _pragma(raw: sqlite3.Connection, sql: str, timeout: float) -> None:
    # Switching a new file to WAL needs an exclusive lock, and SQLite answers "database is
    # locked" at once (without waiting) when several processes open the file together. Retry.
    deadline = time.monotonic() + max(timeout, 0.1)
    delay = 0.005
    while True:
        try:
            raw.execute(sql).close()
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.1)
