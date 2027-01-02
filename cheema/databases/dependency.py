"""``use_database()``: a connection per request, optionally inside a transaction."""
from __future__ import annotations

import asyncio
import inspect
from typing import Any

from ..data import table_kind
from ..deps import Depends
from ..request import Request
from ..response import Response
from .pooled import PooledConnection

# What ``transaction()`` means on these clients is something else, or nothing.
_NO_TRANSACTIONS = ("redis", "mongodb", "firestore")

_releases: set[Any] = set()  # tasks that give a connection back


def _lookup(req: Request, name: str) -> Any:
    dbs = getattr(req.scope.get("app"), "_databases", {})  # from the scope: a WebSocket has one too
    db = dbs.get(name)
    if db is None:
        known = ", ".join(sorted(dbs)) or "none"
        raise RuntimeError(f"no database named {name!r} (added: {known}); call app.add_database() first")
    return db


def _sources(result: Any) -> list[Any]:
    """What a reply is made of: the rows of a CSV or NDJSON reply, the content of another stream."""
    return [result, getattr(result, "content", None), getattr(getattr(result, "_rows", None), "source", None)]


def _is_read_later(source: Any) -> bool:
    """Whether ``source`` fetches its rows as they are sent. A DataFrame or an Arrow table holds them all."""
    kind = table_kind(source)
    return kind in ("cursor", "duckdb") or (kind == "pyarrow" and hasattr(source, "read_next_batch"))


def _reads_a_cursor(source: Any) -> bool:
    """Whether the generator ``source`` has a database cursor at hand, in a variable of its own or of the handler."""
    frame = getattr(source, "ag_frame", None) or getattr(source, "gi_frame", None)
    return frame is not None and any(table_kind(value) == "cursor" for value in frame.f_locals.values())


def _reply_reads(req: Request, conn: Any) -> bool:
    """Whether the reply reads from ``conn`` itself: an ``iterate()`` that hasn't ended, or ``conn.raw``."""
    if not isinstance(conn, PooledConnection) or "cheema.handler_result" not in req.scope or req.scope.get("cheema.handler_error") is not None:
        return False
    if getattr(req.scope.get("app"), "dependency_cleanup", False):  # the app itself finishes dependencies later
        return False
    result = req.scope["cheema.handler_result"]
    if isinstance(result, Response):
        streamed = type(result).send is not Response.send
    else:
        streamed = inspect.isasyncgen(result) or inspect.isgenerator(result)
    if conn._in_loop():
        return streamed
    if not conn._link.raw_read:
        return False
    db, sources = conn._db, _sources(result)
    tables = [s for s in sources if _is_read_later(s)]
    if db._detaches and not db._unread(conn._link):  # it can be read next to what others do
        db._readers.update(tables)
        return False
    # Whether a generator reads conn.raw can't always be seen, so it is assumed where keeping one is free.
    return bool(tables) or (streamed and (db._lends or db._unread(conn._link) or any(_reads_a_cursor(s) for s in sources)))


async def _keep_for_reply(req: Request, conn: Any) -> None:
    """Give ``conn`` back once the reply has been sent, instead of now."""
    db = conn._db  # the database added to the app may be a wrapper of its own around this one
    await db._lend(conn._link)
    conn._kept = req.scope["cheema.reply_keeps_connection"] = True
    reads = [ref() for ref in conn._reads]
    if any(_is_read_later(s) or any(s is rows for rows in reads) for s in _sources(req.scope["cheema.handler_result"]) if s is not None):
        # The reply is these rows and nothing else, so the app may stop it once the client has left.
        req.scope["cheema.reply_holds_connection"] = True
    released = False

    task = asyncio.current_task()

    async def release() -> None:
        nonlocal released
        if not released:
            released = True
            if task is not None:
                task.remove_done_callback(ended)  # or a task that answers many requests would hold on to them all
            await db._release(conn)

    async def finish() -> None:
        await conn._end_loops()
        await release()

    def ended(_task: Any) -> None:
        if not released and not loop.is_closed():
            late = loop.create_task(finish())
            _releases.add(late)
            late.add_done_callback(_releases.discard)

    conn._let_go = release
    req.scope.setdefault("cheema.deferred_cleanups", []).append(finish)
    loop = asyncio.get_running_loop()
    if task is not None:  # a request cancelled before its reply starts never gets to that list
        task.add_done_callback(ended)


def use_database(name: str = "main", *, transaction: bool = False):
    """Dependency that gives the route one connection from the named database.

    The connection goes back to the pool when the handler returns. What a streamed reply or a
    background task does with it afterwards borrows a connection again, call by call. With
    ``transaction=True`` the route's work is committed when the handler returns and rolled back when
    it raises (an ``HTTPException`` included).

    .. code-block:: python

        Conn = Annotated[SQLiteConnection, use_database()]

        @app.post("/notes")
        async def add_note(conn: Conn):
            ...
    """

    async def _dep(req: Request):
        db = _lookup(req, name)
        if transaction and getattr(db, "kind", "") in _NO_TRANSACTIONS:
            raise RuntimeError(f"use_database({name!r}, transaction=True): a {db.kind} client has no transaction that spans a request; leave transaction out")
        held = req.scope.setdefault("cheema.connections", [])
        mine = [other for other in held if other._db is db and not other._returned]
        if mine and db._lends:
            # Requests that have one connection and wait for a second would wait for each other.
            for other in mine:
                if db._all_taken():
                    await db._lend(other._link)
            mine = []
        async with db._acquire_more(len(mine)) if mine else db.acquire() as conn:
            if isinstance(conn, PooledConnection):
                held.append(conn)
            if getattr(req.scope.get("app"), "dependency_cleanup", False):  # the app ends this only after the reply
                req.scope["cheema.reply_keeps_connection"] = True
            if not transaction or not hasattr(conn, "transaction"):
                try:
                    yield conn
                finally:
                    if _reply_reads(req, conn):
                        await _keep_for_reply(req, conn)
                return
            tx = conn.transaction()
            await tx.__aenter__()
            error: BaseException | None = None
            try:
                yield conn
            except GeneratorExit:
                raise
            except BaseException as exc:
                error = exc
                raise
            finally:
                # Cheema closes yield dependencies with aclose(), so the handler's own error is
                # read from the request scope rather than arriving here.
                if error is None:
                    handler_error = req.scope.get("cheema.handler_error")
                    if isinstance(handler_error, BaseException):
                        error = handler_error
                    elif handler_error is not None:
                        error = RuntimeError("handler failed")
                if error is None:
                    await tx.__aexit__(None, None, None)
                else:
                    try:
                        await tx.__aexit__(type(error), error, error.__traceback__)
                    except BaseException as raised:
                        if raised is not error:
                            raise
                if _reply_reads(req, conn):
                    await _keep_for_reply(req, conn)

    return Depends(_dep)
