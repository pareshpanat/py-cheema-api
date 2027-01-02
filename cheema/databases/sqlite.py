"""SQLite backend on the standard library's ``sqlite3``, with calls run in worker threads."""
from __future__ import annotations

import asyncio
import sqlite3
import time
import weakref
from contextlib import asynccontextmanager, suppress
from typing import (
    Any,
    AsyncIterator,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Optional,
    Sequence,
    Union,
)

from .base import db_logger
from .pooled import Link, Step, ThreadedConnection, ThreadedDatabase

Params = Union[Sequence[Any], Mapping[str, Any], None]



class SQLiteConnection(ThreadedConnection):
    """One pooled ``sqlite3`` connection. Every call runs in a worker thread, so the event loop never waits on disk.

    Rows come back as dicts. Placeholders are SQLite's own: ``?`` or ``:name``.
    """

    __slots__ = ()

    async def execute(self, sql: str, params: Params = None) -> int:
        """Run one statement; returns the number of rows changed (``-1`` for statements that change none)."""

        def run(link: Link):
            cur = link.raw.execute(sql, params or ())
            try:
                return cur.rowcount
            finally:
                cur.close()

        return await self._run(sql, run)

    async def execute_returning_id(self, sql: str, params: Params = None) -> Optional[int]:
        """Run an INSERT and return the new row's id (``lastrowid``)."""

        def run(link: Link):
            cur = link.raw.execute(sql, params or ())
            try:
                return cur.lastrowid
            finally:
                cur.close()

        return await self._run(sql, run)

    async def executemany(self, sql: str, seq_of_params: Iterable[Params]) -> int:
        rows: list[Any] = [p or () for p in seq_of_params]

        def run(link: Link):
            cur = link.raw.executemany(sql, _until_stopped(link, rows))
            try:
                return cur.rowcount
            finally:
                cur.close()

        return await self._run(sql, run)

    async def executescript(self, script: str) -> None:
        def run(link: Link):
            link.raw.executescript(script).close()

        await self._run(script, run)

    async def fetch_all(self, sql: str, params: Params = None) -> list[dict[str, Any]]:
        def run(link: Link):
            cur = link.raw.execute(sql, params or ())
            try:
                return [dict(row) for row in cur.fetchall()]
            finally:
                cur.close()

        return await self._run(sql, run)

    async def fetch_one(self, sql: str, params: Params = None) -> Optional[dict[str, Any]]:
        def run(link: Link):
            cur = link.raw.execute(sql, params or ())
            try:
                row = cur.fetchone()
                return dict(row) if row is not None else None
            finally:
                cur.close()

        return await self._run(sql, run)

    async def fetch_val(self, sql: str, params: Params = None, default: Any = None) -> Any:
        def run(link: Link):
            cur = link.raw.execute(sql, params or ())
            try:
                row = cur.fetchone()
                return row[0] if row is not None else default
            finally:
                cur.close()

        return await self._run(sql, run)

    @property
    def in_transaction(self) -> bool:
        return self._link.raw.in_transaction

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator["SQLiteConnection"]:
        """Commit when the block ends, roll back on an error. Nested blocks use savepoints."""
        async with self._transaction():
            yield self


def _until_stopped(link: Link, rows: list[Any]) -> Iterator[Any]:
    # interrupt() stops a running statement, and each row here is a short statement of its own.
    for row in rows:
        if link.stop:
            raise sqlite3.OperationalError("interrupted")
        yield row


def _in_transaction(statement: str) -> Callable[[Link], None]:
    # An error can make SQLite roll back by itself; then there is nothing left to undo.
    def run(link: Link) -> None:
        if link.raw.in_transaction:
            link.raw.execute(statement).close()

    return run


class _Reader:
    """A cursor that a streamed reply still reads, on the connection that everyone else uses too."""

    def __init__(self, cur: sqlite3.Cursor, readers: "weakref.WeakSet[_Reader]"):
        self.fetchmany = cur.fetchmany
        self._close = cur.close
        self._readers = readers
        readers.add(self)

    def close(self) -> None:
        self._readers.discard(self)
        self._close()


class SQLiteDatabase(ThreadedDatabase):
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
        # Each connection to one of these would be a database of its own, unless it shares a cache.
        self.memory = path in (":memory:", "") or "mode=memory" in path or (path.startswith("file::memory:") and "cache=shared" not in path)
        self.pool_size = 1 if self.memory else int(pool_size)
        self._detaches = self.memory  # there is no second connection that a streamed reply could have
        self._lends = not self.memory
        self.acquire_timeout = acquire_timeout
        if pragmas is None:
            pragmas = {"foreign_keys": "on", "busy_timeout": int(timeout * 1000)}
            if not self.memory:
                pragmas["journal_mode"] = "wal"
        self.pragmas: dict[str, Any] = dict(pragmas)
        if begin.upper() not in ("BEGIN", "BEGIN DEFERRED", "BEGIN IMMEDIATE", "BEGIN EXCLUSIVE"):
            raise ValueError("begin must be BEGIN, BEGIN DEFERRED, BEGIN IMMEDIATE or BEGIN EXCLUSIVE")
        self.begin_statement = begin.upper()
        self.timeout = timeout
        self.on_connect = on_connect
        self._idle: Optional[asyncio.Queue[Link]] = None
        self._all: list[Link] = []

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
        self._start_threads(self.pool_size + 1)
        self._idle = asyncio.Queue()
        self._all = []
        try:
            for _ in range(self.pool_size):
                link = Link(await self._connect(self._new_connection))
                self._all.append(link)
                self._idle.put_nowait(link)
        except BaseException:
            await self._shutdown()
            raise

    async def _shutdown(self) -> None:
        links, self._all = self._all, []
        self._idle = None
        await self._close_links(links)
        await self._stop_threads()

    async def _checkout(self) -> SQLiteConnection:
        idle = self._idle
        assert idle is not None
        if not idle.empty():
            return SQLiteConnection(idle.get_nowait(), self)
        self.stats.waits += 1
        try:
            async with asyncio.timeout(self.acquire_timeout):
                return SQLiteConnection(await idle.get(), self)
        except TimeoutError:
            raise self._none_free(self.acquire_timeout) from None

    async def _checkin(self, conn: SQLiteConnection) -> None:
        link = conn._give_up()
        if link not in self._all:  # lent, or the database was closed meanwhile
            await self._clean_up(link, self._close_links([link]))
            return
        if link.cursors and conn._in_loop():  # still read, so its cursor stays open
            link.cursors = []
        if link.busy or link.undo or link.cursors or link.raw.in_transaction:
            await self._clean_up(link, self._clean(link))
        else:
            self._keep(link)

    def _all_taken(self) -> bool:
        return self._lends and self._idle is not None and self._idle.empty()

    async def _lend(self, link: Link) -> None:
        if not self._lends or link not in self._all:
            return
        try:
            raw = await self._connect(self._new_connection)
        except Exception:
            db_logger.warning("no extra connection for a streamed reply on database %s", self.name, exc_info=True)
            return
        if link in self._all:
            self._all[self._all.index(link)] = new = Link(raw)
            self._keep(new)
        else:  # the database was closed meanwhile
            self._threads.submit(raw.close)

    async def _clean(self, link: Link) -> None:
        try:
            async with link.lock:
                cursors, link.cursors = link.cursors, []  # nobody reads them now, so they needn't be spared
                await self._settle(link)
                link.cursors = cursors
                await self._close_left(link)
                if link.raw.in_transaction:
                    # A transaction left open by the request: never hand it to the next one.
                    await self._call(link, link.raw.rollback)
        except Exception:
            db_logger.warning("rollback failed on database %s", self.name, exc_info=True)
            if not self.memory:  # start again with a new connection
                with suppress(Exception):
                    raw = await self._connect(self._new_connection)
                    link.raw, raw = raw, link.raw
                    self._threads.submit(raw.close)
        self._keep(link)

    async def _close_left(self, link: Link) -> None:
        # An open read is a snapshot, which makes a transaction that wants to write fail at once.
        for cur in link.cursors:
            await self._call(link, cur.close)
        link.cursors = []

    def _keep(self, link: Link) -> None:
        link.reset()
        if self._idle is not None and link in self._all:
            self._idle.put_nowait(link)

    def _transaction_steps(self, link: Link, depth: int) -> tuple[Optional[Step], list[Step], Optional[Step]]:
        def step(statement: str) -> Step:
            return statement, lambda link: link.raw.execute(statement).close()

        if depth == 1:
            return step(self.begin_statement), [("ROLLBACK", _in_transaction("ROLLBACK"))], step("COMMIT")
        savepoint = f"cheema_sp_{depth}"
        undo = f"ROLLBACK TO SAVEPOINT {savepoint}"
        release = f"RELEASE SAVEPOINT {savepoint}"
        return step(f"SAVEPOINT {savepoint}"), [(undo, _in_transaction(undo)), ("RELEASE", _in_transaction(release))], step(release)

    def _cut_off(self, link: Link) -> None:
        link.cut = link.depth > 0 and not link.raw.in_transaction

    def _can_interrupt(self, link: Link) -> bool:
        # interrupt() stops everything on the connection, and until all of it has ended also what starts next.
        # A cursor of ``raw`` may be open without our knowing, also one of an earlier request that failed.
        return not (self._readers or link.raw_read or link.raw_seen) and all(cur is link.target for cur in link.cursors)

    def _detach(self, link: Link, cur: Any) -> Link:
        reader = Link(_Reader(cur, self._readers))
        reader.lock = link.lock
        return reader

    def _reader(self, link: Link) -> sqlite3.Cursor:
        return link.raw.cursor()

    def _read_query(self, link: Link, cur: Any, sql: str, params: Params) -> None:
        cur.execute(sql, params or ())

    def _next_rows(self, link: Link, cur: Any, batch_size: int) -> list[dict[str, Any]]:
        return [dict(row) for row in cur.fetchmany(batch_size)]

    async def _ping(self) -> bool:
        async with self.acquire() as conn:
            async with conn._link.lock:
                return await self._call(conn._link, lambda: conn._link.raw.execute("SELECT 1").fetchone()[0] == 1)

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
