"""Backends for Postgres, Redis and MongoDB. Each driver is an optional extra, imported in ``connect()``."""
from __future__ import annotations

import inspect
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Iterable, Optional, Sequence

from .base import BaseDatabase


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


class PostgresConnection:
    """One pooled asyncpg connection, with the same helpers as ``SQLiteConnection``.

    Placeholders are Postgres's own: ``$1``, ``$2``... ``raw`` is the asyncpg connection.
    """

    __slots__ = ("raw", "_db")

    def __init__(self, raw: Any, db: "PostgresDatabase"):
        self.raw = raw
        self._db = db

    async def _run(self, statement: str, call):
        started = time.perf_counter()
        error: Optional[BaseException] = None
        try:
            return await call
        except BaseException as exc:
            error = exc
            raise
        finally:
            self._db._record(statement, started, error)

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        return _rowcount(await self._run(sql, self.raw.execute(sql, *params)))

    async def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]) -> None:
        await self._run(sql, self.raw.executemany(sql, list(seq_of_params)))

    async def fetch_all(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        rows = await self._run(sql, self.raw.fetch(sql, *params))
        return [dict(r) for r in rows]

    async def fetch_one(self, sql: str, params: Sequence[Any] = ()) -> Optional[dict[str, Any]]:
        row = await self._run(sql, self.raw.fetchrow(sql, *params))
        return dict(row) if row is not None else None

    async def fetch_val(self, sql: str, params: Sequence[Any] = (), default: Any = None) -> Any:
        value = await self._run(sql, self.raw.fetchval(sql, *params))
        return default if value is None else value

    async def iterate(self, sql: str, params: Sequence[Any] = (), *, batch_size: int = 500) -> AsyncIterator[dict[str, Any]]:
        """Stream rows with a server-side cursor (inside a transaction, as Postgres requires)."""
        started = time.perf_counter()
        error: Optional[BaseException] = None
        try:
            async with self.raw.transaction():
                async for row in self.raw.cursor(sql, *params, prefetch=batch_size):
                    yield dict(row)
        except BaseException as exc:
            error = exc
            raise
        finally:
            self._db._record(sql, started, error)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator["PostgresConnection"]:
        """Commit when the block ends, roll back on an error. Nested blocks use savepoints."""
        async with self.raw.transaction():
            yield self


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

    async def _open(self) -> None:
        asyncpg = _need("asyncpg", "postgres", "PostgresDatabase")
        self.pool = await asyncpg.create_pool(self.url, min_size=self.min_size, max_size=self.max_size, **self.pool_kwargs)

    async def _shutdown(self) -> None:
        pool, self.pool = self.pool, None
        if pool is not None:
            await pool.close()

    async def _checkout(self) -> PostgresConnection:
        return PostgresConnection(await self.pool.acquire(), self)

    async def _checkin(self, conn: PostgresConnection) -> None:
        if self.pool is not None:
            await self.pool.release(conn.raw)

    async def _ping(self) -> bool:
        return (await self.pool.fetchval("SELECT 1")) == 1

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
