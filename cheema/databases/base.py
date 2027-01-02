"""Database layer: one shared shape for opening pools, handing out connections and checking health.

The core ships the protocol, the bookkeeping and a SQLite backend (stdlib ``sqlite3``). Drivers for
Postgres, Redis and MongoDB live behind optional extras and are imported only when ``connect()`` runs.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Optional, Protocol, runtime_checkable

db_logger = logging.getLogger("cheema.db")

QueryHook = Callable[[str, str, float, Optional[BaseException]], Any]


@runtime_checkable
class Database(Protocol):
    """What ``app.add_database()`` needs from a backend."""

    name: str

    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    def acquire(self) -> Any:
        """Return an async context manager that yields a connection for one unit of work."""
        ...

    async def ping(self) -> bool: ...


@dataclass(slots=True)
class DatabaseStats:
    """Counters kept by every built-in backend."""

    queries: int = 0
    errors: int = 0
    total_ms: float = 0.0
    max_ms: float = 0.0
    acquired: int = 0
    in_use: int = 0
    waits: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "queries": self.queries,
            "errors": self.errors,
            "total_ms": round(self.total_ms, 3),
            "avg_ms": round(self.total_ms / self.queries, 3) if self.queries else 0.0,
            "max_ms": round(self.max_ms, 3),
            "acquired": self.acquired,
            "in_use": self.in_use,
            "waits": self.waits,
        }


class BaseDatabase:
    """Shared bookkeeping for the built-in backends: stats, query hooks and pool accounting.

    Subclasses implement ``_open()``, ``_shutdown()``, ``_checkout()``, ``_checkin(conn)`` and
    ``_ping()``. Query wrappers call ``self._record(kind, statement, started, error)``.
    """

    kind = "database"
    _lends = False  # whether _lend() does something: a second connection costs next to nothing
    _detaches = False  # whether a result can be read while its connection serves others

    def __init__(self, *, name: str = "main", slow_query_ms: Optional[float] = None):
        self.name = name
        self.slow_query_ms = slow_query_ms
        self.stats = DatabaseStats()
        self._hooks: list[QueryHook] = []
        self._connected = False
        self._waiting = 0  # connections of requests that wait for one more

    # -- lifecycle --------------------------------------------------------------------------
    @property
    def connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        if self._connected:
            return
        await self._open()
        self._connected = True

    async def close(self) -> None:
        if not self._connected:
            return
        self._connected = False
        await self._shutdown()

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[Any]:
        if not self._connected:
            raise RuntimeError(f"database {self.name!r} is not connected; add it with app.add_database() or call connect()")
        conn = await self._checkout()
        self.stats.acquired += 1
        self.stats.in_use += 1
        try:
            yield conn
        finally:
            if getattr(conn, "_kept", False) is not True:  # otherwise it is given back later, with _release()
                await self._release(conn)

    @asynccontextmanager
    async def _acquire_more(self, held: int) -> AsyncIterator[Any]:
        """``acquire()`` for a request that has ``held`` connections already. When all of them belong to
        requests that wait like this, nobody is left to give one back, so the last one gives up."""
        async with AsyncExitStack() as stack:
            self._waiting += held
            try:
                if self._waiting >= self._limit():
                    raise self._none_free(0, "; the requests that have them all wait for another one: share one use_database() alias, or make the pool larger")
                conn = await stack.enter_async_context(self.acquire())
            finally:
                self._waiting -= held
            yield conn

    async def _release(self, conn: Any) -> None:
        self.stats.in_use -= 1
        await self._checkin(conn)

    def _unread(self, link: Any) -> bool:
        """Whether a cursor of ``conn.raw`` still has rows to fetch, where ``_detaches`` says it never has."""
        return False

    def _all_taken(self) -> bool:
        """Whether who asks for a connection now has to wait, where ``_lend()`` can change that."""
        return False

    async def _lend(self, link: Any) -> None:
        """A streamed reply keeps ``link`` for as long as its client takes: put another one in its place."""

    async def ping(self) -> bool:
        if not self._connected:
            return False
        try:
            return bool(await self._ping())
        except Exception:
            db_logger.warning("ping failed for database %s", self.name, exc_info=True)
            return False

    def info(self) -> dict[str, Any]:
        return {"backend": self.kind, "connected": self._connected, **self.stats.as_dict()}

    def _limit(self) -> float:
        """How many connections there can be."""
        return getattr(self, "pool_size", math.inf)

    def _none_free(self, timeout: Any, why: str = "") -> TimeoutError:
        """The error for a request that waited in vain. It is answered like any timeout, so the log says why."""
        message = f"no free connection in database {self.name!r} after {timeout}s{why}"
        db_logger.warning("%s (%s in use)", message, self.stats.in_use, extra={"event": "db.pool_exhausted", "database": self.name})
        return TimeoutError(message)

    # -- query bookkeeping ------------------------------------------------------------------
    def on_query(self, hook: QueryHook) -> QueryHook:
        """Register ``hook(database_name, statement, duration_ms, error)``, called after each query."""
        self._hooks.append(hook)
        return hook

    def _record(self, statement: str, started: float, error: Optional[BaseException]) -> None:
        duration_ms = (time.perf_counter() - started) * 1000.0
        stats = self.stats
        stats.queries += 1
        stats.total_ms += duration_ms
        if duration_ms > stats.max_ms:
            stats.max_ms = duration_ms
        if error is not None:
            stats.errors += 1
        if self.slow_query_ms is not None and duration_ms >= self.slow_query_ms:
            db_logger.warning(
                "slow query on %s (%.1fms)",
                self.name,
                duration_ms,
                extra={"event": "db.slow_query", "database": self.name, "statement": _short(statement), "duration_ms": round(duration_ms, 3)},
            )
        for hook in self._hooks:
            try:
                hook(self.name, statement, duration_ms, error)
            except Exception:
                db_logger.exception("query hook failed for database %s", self.name)

    # -- to implement -----------------------------------------------------------------------
    async def _open(self) -> None:  # pragma: no cover - abstract
        raise NotImplementedError

    async def _shutdown(self) -> None:  # pragma: no cover - abstract
        raise NotImplementedError

    async def _checkout(self) -> Any:  # pragma: no cover - abstract
        raise NotImplementedError

    async def _checkin(self, conn: Any) -> None:  # pragma: no cover - abstract
        raise NotImplementedError

    async def _ping(self) -> bool:  # pragma: no cover - abstract
        raise NotImplementedError


def _short(statement: str, limit: int = 200) -> str:
    text = " ".join(str(statement).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


async def check_database(db: Any, *, timeout: float = 2.0) -> dict[str, Any]:
    """Ping one database with a time limit; returns ``{"ok": bool, "latency_ms": float}``."""
    started = time.perf_counter()
    try:
        ok = bool(await asyncio.wait_for(db.ping(), timeout))
        error = None
    except asyncio.TimeoutError:
        ok, error = False, "timeout"
    except Exception as exc:  # pragma: no cover - ping() of built-in backends doesn't raise
        ok, error = False, type(exc).__name__
    result: dict[str, Any] = {"ok": ok, "latency_ms": round((time.perf_counter() - started) * 1000.0, 3)}
    if error:
        result["error"] = error
    return result
