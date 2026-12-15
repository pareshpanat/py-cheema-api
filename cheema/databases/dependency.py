"""``use_database()``: a connection per request, optionally inside a transaction."""
from __future__ import annotations

from typing import Any

from ..deps import Depends
from ..request import Request


def _lookup(req: Request, name: str) -> Any:
    dbs = getattr(req.app, "_databases", {})
    db = dbs.get(name)
    if db is None:
        known = ", ".join(sorted(dbs)) or "none"
        raise RuntimeError(f"no database named {name!r} (added: {known}); call app.add_database() first")
    return db


def use_database(name: str = "main", *, transaction: bool = False):
    """Dependency that gives the route one connection from the named database.

    The connection goes back to the pool when the response is done. With ``transaction=True`` the
    route's work is committed when the handler returns and rolled back when it raises (an
    ``HTTPException`` included).

    .. code-block:: python

        Conn = Annotated[SQLiteConnection, use_database()]

        @app.post("/notes")
        async def add_note(conn: Conn):
            ...
    """

    async def _dep(req: Request):
        db = _lookup(req, name)
        async with db.acquire() as conn:
            if not transaction or not hasattr(conn, "transaction"):
                yield conn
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

    return Depends(_dep)
