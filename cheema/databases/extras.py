"""Backends for Postgres, Redis and MongoDB. Each driver is an optional extra, imported in ``connect()``."""
from __future__ import annotations

import asyncio
import inspect
import time
from contextlib import asynccontextmanager, nullcontext
from typing import Any, AsyncIterator, Iterable, Optional, Sequence

from .base import BaseDatabase, db_logger
from .pooled import CLOSE_TIMEOUT, PooledConnection


def _need(module: str, extra: str, what: str):
    try:
        return __import__(module, fromlist=["_"])
    except ImportError as exc:
        raise RuntimeError(f"{what} needs the {module} package: pip install 'py-cheema-api[{extra}]'") from exc


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _rowcount(status: Any) -> int:
    """asyncpg returns a command tag such as ``"UPDATE 3"``; the last word is the row count."""
    try:
        return int(str(status).rsplit(" ", 1)[-1])
    except (TypeError, ValueError):
        return -1


class _PostgresLink:
    """An asyncpg connection while one handle has it."""

    __slots__ = ("raw", "lock", "turn", "raw_read", "open", "cancelled")

    def __init__(self, raw: Any):
        self.raw = raw
        self.lock = asyncio.Lock()
        self.turn = 0
        self.raw_read = False
        self.open: list[Any] = []  # transaction() blocks and iterate() loops, the innermost last
        self.cancelled = False

    def over(self) -> bool:
        """Whether the innermost thing open is a loop that was left."""
        return bool(self.open) and isinstance(self.open[-1], _Loop) and self.open[-1].left()

    async def finish_loops(self) -> None:
        """End the transactions of loops that were left early, so that what follows doesn't land in one.

        The caller holds ``lock``.
        """
        while self.over():
            await self.open.pop().finish()


class _Loop:
    """An ``iterate()`` loop, and the transaction Postgres needs for its cursor."""

    __slots__ = ("tx", "ref", "closed", "error")

    def __init__(self) -> None:
        self.tx: Any = None
        self.ref: Any = lambda: None
        self.closed = False
        self.error: Optional[BaseException] = None

    def left(self) -> bool:
        # Python closes an async generator some time after its loop was left, but clears this at once.
        return self.closed or self.ref() is None

    async def finish(self) -> None:
        error = self.error
        try:
            if error is None:
                await self.tx.__aexit__(None, None, None)
            else:
                await self.tx.__aexit__(type(error), error, error.__traceback__)
        except Exception:
            if error is None:  # otherwise the loop has raised already
                db_logger.warning("the transaction of an iterate() loop that was left early could not be committed", exc_info=True)


class PostgresConnection(PooledConnection):
    """One pooled asyncpg connection, with the same helpers as ``SQLiteConnection``.

    Placeholders are Postgres's own: ``$1``, ``$2``... ``raw`` is the asyncpg connection.
    """

    __slots__ = ()

    def __init__(self, raw: Any, db: "PostgresDatabase"):
        super().__init__(_PostgresLink(raw), db)

    async def _run(self, statement: str, call):
        if not self._returned:
            link, turn = self._link, self._link.turn
            async with link.lock:
                if link.turn == turn:
                    return await self._run_on(link, statement, call)
        async with self._on_loan():
            async with self._link.lock:
                return await self._run_on(self._link, statement, call)

    async def _run_on(self, link: _PostgresLink, statement: str, call) -> Any:
        if link.open:
            await link.finish_loops()
        started = time.perf_counter()
        error: Optional[BaseException] = None
        try:
            return await call(link.raw)
        except BaseException as exc:
            error = exc
            if isinstance(exc, asyncio.CancelledError):
                link.cancelled = True
            raise
        finally:
            self._db._record(statement, started, error)

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        return _rowcount(await self._run(sql, lambda raw: raw.execute(sql, *params)))

    async def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]) -> None:
        await self._run(sql, lambda raw: raw.executemany(sql, list(seq_of_params)))

    async def fetch_all(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        rows = await self._run(sql, lambda raw: raw.fetch(sql, *params))
        return [dict(r) for r in rows]

    async def fetch_one(self, sql: str, params: Sequence[Any] = ()) -> Optional[dict[str, Any]]:
        row = await self._run(sql, lambda raw: raw.fetchrow(sql, *params))
        return dict(row) if row is not None else None

    async def fetch_val(self, sql: str, params: Sequence[Any] = (), default: Any = None) -> Any:
        value = await self._run(sql, lambda raw: raw.fetchval(sql, *params))
        return default if value is None else value

    def iterate(self, sql: str, params: Sequence[Any] = (), *, batch_size: int = 500) -> AsyncIterator[dict[str, Any]]:
        """Stream rows with a server-side cursor (inside a transaction, as Postgres requires)."""
        loop = _Loop()
        rows = self._remember(self._rows(loop, sql, params, batch_size))
        loop.ref = self._reads[-1]
        return rows

    async def _rows(self, loop: _Loop, sql: str, params: Sequence[Any], batch_size: int) -> AsyncIterator[dict[str, Any]]:
        async with self._on_loan() if self._returned else nullcontext():
            link = self._link
            spent = 0.0  # without the time the reader takes between rows
            try:
                started = time.perf_counter()
                async with link.lock:
                    await link.finish_loops()
                    loop.tx = link.raw.transaction()
                    await loop.tx.__aenter__()
                    link.open.append(loop)
                    cursor = link.raw.cursor(sql, *params, prefetch=batch_size).__aiter__()
                spent += time.perf_counter() - started
                rows = 0
                while True:
                    try:
                        if rows % batch_size:  # one of the batch that is here already
                            row = await cursor.__anext__()
                        else:
                            started = time.perf_counter()
                            async with link.lock:
                                row = await cursor.__anext__()
                            spent += time.perf_counter() - started
                    except StopAsyncIteration:
                        break
                    rows += 1
                    yield dict(row)
                async with link.lock:
                    if link.open and link.open[-1] is loop:  # here a failing commit still reaches the caller
                        link.open.pop()
                        await loop.tx.__aexit__(None, None, None)
            except GeneratorExit:  # the loop was left early, which is no error
                raise
            except BaseException as exc:
                loop.error = exc
                if isinstance(exc, asyncio.CancelledError):
                    link.cancelled = True
                raise
            finally:
                loop.closed = True
                if loop in link.open:  # not if the block around it, or the connection, has ended
                    async with link.lock:
                        await link.finish_loops()
                self._db._record(sql, time.perf_counter() - spent, loop.error)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator["PostgresConnection"]:
        """Commit when the block ends, roll back on an error. Nested blocks use savepoints."""
        async with self._on_loan() if self._returned else nullcontext():
            link = self._link
            tx = link.raw.transaction()
            async with link.lock:
                await link.finish_loops()
                await tx.__aenter__()
                link.open.append(tx)
            self._blocks += 1
            try:
                try:
                    yield self
                except BaseException as exc:
                    await self._end_block(link, tx, exc)
                    raise
                await self._end_block(link, tx, None)
            finally:
                self._blocks -= 1

    async def _end_block(self, link: _PostgresLink, tx: Any, exc: Optional[BaseException]) -> None:
        async with link.lock:
            if tx in link.open:
                del link.open[link.open.index(tx) :]  # loops inside it end with it
            await tx.__aexit__(None if exc is None else type(exc), exc, None if exc is None else exc.__traceback__)
            await link.finish_loops()


class PostgresDatabase(BaseDatabase):
    """Postgres through an asyncpg pool (``pip install 'py-cheema-api[postgres]'``)."""

    kind = "postgres"

    def __init__(self, url: str, *, name: str = "main", min_size: int = 1, max_size: int = 10, slow_query_ms: Optional[float] = None, **pool_kwargs: Any):
        super().__init__(name=name, slow_query_ms=slow_query_ms)
        self.url = url
        self.min_size = min_size
        self.max_size = max_size
        self.pool_kwargs = pool_kwargs
        self.pool: Any = None
        self._tasks: set[Any] = set()  # connections on their way back after a cancelled query

    async def _open(self) -> None:
        asyncpg = _need("asyncpg", "postgres", "PostgresDatabase")
        self.pool = await asyncpg.create_pool(self.url, min_size=self.min_size, max_size=self.max_size, **self.pool_kwargs)

    async def _shutdown(self) -> None:
        pool, self.pool = self.pool, None
        if pool is not None:
            # close() waits for connections still in use, such as a listener's, and has no limit of its own.
            try:
                async with asyncio.timeout(CLOSE_TIMEOUT):
                    await pool.close()
            except TimeoutError:
                db_logger.warning("closing database %s with connections still in use", self.name)
                pool.terminate()

    def _limit(self) -> float:
        return self.max_size

    async def _checkout(self) -> PostgresConnection:
        pool = self.pool
        size, idle = getattr(pool, "get_size", None), getattr(pool, "get_idle_size", None)
        if callable(size) and callable(idle) and idle() == 0 and size() >= self.max_size:
            self.stats.waits += 1
        return PostgresConnection(await pool.acquire(), self)

    async def _checkin(self, conn: PostgresConnection) -> None:
        link = conn._give_up()
        try:
            if link.open or link.lock.locked():  # a loop that was left may be ending its transaction right now
                async with link.lock:
                    while link.open and isinstance(link.open[-1], _Loop):
                        await link.open.pop().finish()
        finally:
            link.open.clear()
            if self.pool is not None:
                if link.cancelled:  # asyncpg first waits until the server has cancelled the query, which it may never do
                    task = asyncio.create_task(self._release_cancelled(self.pool, link.raw))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
                else:
                    await self.pool.release(link.raw)

    async def _release_cancelled(self, pool: Any, raw: Any) -> None:
        release = asyncio.ensure_future(pool.release(raw))
        done, _pending = await asyncio.wait([release], timeout=CLOSE_TIMEOUT)
        if not done:
            raw.terminate()
            await asyncio.wait([release])
        if not release.cancelled() and release.exception() is not None:
            db_logger.debug("a cancelled query cost database %s its connection", self.name)

    async def _ping(self) -> bool:
        if not hasattr(self.pool, "terminate"):  # a stand-in for the pool
            return (await self.pool.fetchval("SELECT 1")) == 1
        async with self.acquire() as conn:
            link = conn._link
            try:
                return (await link.raw.fetchval("SELECT 1")) == 1
            except asyncio.CancelledError:
                link.cancelled = True
                raise

    def info(self) -> dict[str, Any]:
        data = super().info()
        if self.pool is not None:
            for key, method in (("pool_size", "get_size"), ("idle", "get_idle_size")):
                fn = getattr(self.pool, method, None)
                if callable(fn):
                    data[key] = fn()
        return data


class RedisDatabase(BaseDatabase):
    """Redis through ``redis.asyncio`` (``pip install 'py-cheema-api[redis]'``).

    ``acquire()`` yields the shared client, which pools its own connections. The same client
    can back the job queue's ``RedisQueueAdapter``: ``RedisQueueAdapter(db.client)``.
    """

    kind = "redis"

    def __init__(self, url: str = "redis://localhost:6379/0", *, name: str = "redis", max_connections: Optional[int] = None, decode_responses: bool = True, **client_kwargs: Any):
        super().__init__(name=name)
        self.url = url
        self.client_kwargs = dict(client_kwargs, decode_responses=decode_responses)
        if max_connections is not None:
            self.client_kwargs["max_connections"] = max_connections
        self.client: Any = None

    async def _open(self) -> None:
        redis_asyncio = _need("redis.asyncio", "redis", "RedisDatabase")
        self.client = redis_asyncio.from_url(self.url, **self.client_kwargs)

    async def _shutdown(self) -> None:
        client, self.client = self.client, None
        if client is not None:
            closer = getattr(client, "aclose", None) or getattr(client, "close")
            await _maybe_await(closer())

    async def _checkout(self) -> Any:
        return self.client

    async def _checkin(self, conn: Any) -> None:
        return None

    async def _ping(self) -> bool:
        return bool(await _maybe_await(self.client.ping()))


class MongoDatabase(BaseDatabase):
    """MongoDB through PyMongo's async client (``pip install 'py-cheema-api[mongodb]'``).

    ``acquire()`` yields the database object (``client[database]``, or the database named in the URL).
    """

    kind = "mongodb"

    def __init__(self, url: str = "mongodb://localhost:27017", *, database: Optional[str] = None, name: str = "mongodb", **client_kwargs: Any):
        super().__init__(name=name)
        self.url = url
        self.database_name = database
        self.client_kwargs = client_kwargs
        self.client: Any = None
        self.database: Any = None

    async def _open(self) -> None:
        pymongo = _need("pymongo", "mongodb", "MongoDatabase")
        client_cls = getattr(pymongo, "AsyncMongoClient", None)
        if client_cls is None:
            raise RuntimeError("MongoDatabase needs PyMongo 4.13 or newer for AsyncMongoClient: pip install 'py-cheema-api[mongodb]'")
        self.client = client_cls(self.url, **self.client_kwargs)
        if self.database_name:
            self.database = self.client[self.database_name]
        else:
            self.database = self.client.get_default_database()

    async def _shutdown(self) -> None:
        client, self.client, self.database = self.client, None, None
        if client is not None:
            await _maybe_await(client.close())

    async def _checkout(self) -> Any:
        return self.database

    async def _checkin(self, conn: Any) -> None:
        return None

    async def _ping(self) -> bool:
        result = await _maybe_await(self.client.admin.command("ping"))
        return bool(result.get("ok")) if isinstance(result, dict) else bool(result)
