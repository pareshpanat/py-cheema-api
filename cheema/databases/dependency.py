"""``use_database()``: a connection per request, optionally inside a transaction."""
from __future__ import annotations

import asyncio
import inspect
from contextlib import contextmanager
from typing import Any, Iterator

from ..data import is_table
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
    db, tables = conn._db, [s for s in _sources(result) if is_table(s)]
    if db._detaches:  # it can be read next to what others do
        db._readers.update(tables)
        return False
    # A generator may read a cursor of conn.raw. That can't be seen, so it is assumed where keeping one is free.
    return bool(tables) or (streamed and db._lends)


async def _keep_for_reply(req: Request, conn: Any) -> None:
    """Give ``conn`` back once the reply has been sent, instead of now."""
    db = conn._db  # the database added to the app may be a wrapper of its own around this one
    await db._lend(conn._link)
    conn._kept = True
    reads = [ref() for ref in conn._reads]
    if any(is_table(s) or any(s is rows for rows in reads) for s in _sources(req.scope["cheema.handler_result"]) if s is not None):
        # The reply is these rows and nothing else, so the app may stop it once the client has left.
        req.scope["cheema.reply_holds_connection"] = True
    released = False

    async def release() -> None:
        nonlocal released
        if not released:
            released = True
            await db._release(conn)

    async def finish() -> None:
        await conn._end_loops()
        await release()

    conn._let_go = release
    req.scope.setdefault("cheema.deferred_cleanups", []).append(finish)
    task = asyncio.current_task()
    if task is not None:  # a request cancelled before its reply starts never gets to that list
        loop = asyncio.get_running_loop()

        def ended(_task: Any) -> None:
            if not released and not loop.is_closed():
                late = loop.create_task(finish())
                _releases.add(late)
                late.add_done_callback(_releases.discard)

        task.add_done_callback(ended)


def _shared(scope: Any) -> dict[Any, Any]:
    """The connections this request already has. A copied scope is another request, such as a tool call."""
    owner, conns = scope.get("cheema.db_connections") or (None, {})
    return conns if owner is scope else {}


@contextmanager
def _sharing(scope: Any, key: Any, conn: Any) -> Iterator[None]:
    """Let the rest of the request use ``conn`` too, so that it never waits for a second one from a pool it has emptied."""
    conns = {**_shared(scope), key: conn}
    scope["cheema.db_connections"] = (scope, conns)
    try:
        yield
    finally:
        conns = {k: c for k, c in _shared(scope).items() if k != key}
        if conns:
            scope["cheema.db_connections"] = (scope, conns)
        else:
            scope.pop("cheema.db_connections", None)


def use_database(name: str = "main", *, transaction: bool = False):
    """Dependency that gives the route one connection from the named database.

    The connection goes back to the pool when the handler returns. What a streamed reply or a
    background task does with it afterwards borrows a connection again, call by call. Everything in
    one request that asks for the same database in the same way shares one connection. With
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
        key = (name, bool(transaction))
        shared = _shared(req.scope).get(key)
        if shared is not None:
            yield shared
            return
        async with db.acquire() as conn:
            with _sharing(req.scope, key, conn):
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
