from __future__ import annotations

import asyncio
import inspect
from typing import Any, Callable, Optional

from ..deps import Depends
from ..request import Request


def create_sqlalchemy_engine(url: str, **kwargs):
    from sqlalchemy import create_engine  # type: ignore

    return create_engine(url, **kwargs)


def _runs_in_any_thread(session: Any) -> bool:
    """False when the session's engine keeps one connection per thread (SQLite ``:memory:``)."""
    get_bind = getattr(session, "get_bind", None)
    if not callable(get_bind):
        return True
    try:
        bind = get_bind()
    except Exception:
        return True
    pool = getattr(getattr(bind, "engine", bind), "pool", None)
    return type(pool).__name__ != "SingletonThreadPool"


_closing: set[Any] = set()


async def _close_later(session: Any, call: Any) -> None:
    await asyncio.wait([call])
    call.exception()  # nobody is left to tell
    if callable(getattr(session, "close", None)):
        await asyncio.to_thread(session.close)  # rolls back what isn't committed


async def _call(session: Any, method: str, offload: bool, left: list[Any]):
    fn = getattr(session, method, None)
    if fn is None or left:
        return
    if inspect.iscoroutinefunction(fn):
        await fn()
    elif offload:
        call = asyncio.ensure_future(asyncio.to_thread(fn))
        try:
            await asyncio.wait([call])
        except asyncio.CancelledError:
            # The thread is still in the session, so nothing else may use it yet.
            left.append(call)
            if method != "close":
                task = asyncio.ensure_future(_close_later(session, call))
                _closing.add(task)
                task.add_done_callback(_closing.discard)
            raise
        call.result()
    else:
        result = fn()
        if inspect.isawaitable(result):
            await result


def make_sqlalchemy_session_dependency(*, session_factory_key: str = "db_session_factory", commit_on_exit: bool = False, offload: Optional[bool] = None):
    """Dependency that yields a session from ``app.state.<session_factory_key>``.

    On the way out it rolls back after an error, commits when ``commit_on_exit`` is set
    (rolling back if the commit fails), and always closes the session. Those blocking
    calls run in a worker thread so they don't stall the event loop; ``offload=False``
    keeps them on the loop thread. By default they stay on the loop thread only for an
    engine that keeps one connection per thread, such as SQLite ``:memory:``. Async
    sessions are awaited directly.
    """

    async def _dep(req: Request):
        factory = req.scope["app"].state.get(session_factory_key)  # from the scope: a WebSocket has one too
        if factory is None:
            raise RuntimeError(f"Missing app.state.{session_factory_key}")
        session = factory()
        use_thread = _runs_in_any_thread(session) if offload is None else offload
        failed = False
        left: list[Any] = []  # a cancelled call that is still running in its thread
        try:
            yield session
        except (Exception, asyncio.CancelledError):
            failed = True
            await _call(session, "rollback", use_thread, left)
            raise
        finally:
            # Cheema finishes the dependency with aclose(), so a normal exit and a handler
            # error both arrive here; the handler's error is recorded in the request scope.
            if not failed and req.scope.get("cheema.handler_error") is not None:
                failed = True
                await _call(session, "rollback", use_thread, left)
            try:
                if commit_on_exit and not failed:
                    try:
                        await _call(session, "commit", use_thread, left)
                    except Exception:
                        await _call(session, "rollback", use_thread, left)
                        raise
            finally:
                await _call(session, "close", use_thread, left)

    return Depends(_dep)


_ASYNC_DRIVERS = ("asyncpg", "aiosqlite", "asyncmy", "aiomysql", "psycopg_async", "aioodbc", "oracledb_async")


def is_async_url(url: str) -> bool:
    """True for SQLAlchemy URLs that name an async driver, such as ``postgresql+asyncpg://``."""
    scheme = str(url).split("://", 1)[0]
    driver = scheme.split("+", 1)[1] if "+" in scheme else ""
    return driver in _ASYNC_DRIVERS


def register_sqlalchemy(
    app,
    url: str,
    *,
    engine_key: str = "db_engine",
    session_factory_key: str = "db_session_factory",
    create_engine_fn: Callable[..., Any] | None = None,
    sessionmaker_fn: Callable[..., Any] | None = None,
    async_: Optional[bool] = None,
    session_kwargs: Optional[dict[str, Any]] = None,
    **engine_kwargs,
):
    """Create the engine and session factory at startup and dispose of the engine at shutdown.

    An async driver in the URL (``postgresql+asyncpg://``, ``sqlite+aiosqlite://``...) or
    ``async_=True`` gives an ``AsyncEngine`` and an ``async_sessionmaker`` (with
    ``expire_on_commit=False`` unless ``session_kwargs`` says otherwise), so
    ``make_sqlalchemy_session_dependency()`` hands out ``AsyncSession`` objects.
    """
    use_async = is_async_url(url) if async_ is None else bool(async_)
    maker_kwargs = dict(session_kwargs or {})

    def _create(_app):
        if use_async:
            if create_engine_fn is None:
                from sqlalchemy.ext.asyncio import create_async_engine  # type: ignore

                engine = create_async_engine(url, **engine_kwargs)
            else:
                engine = create_engine_fn(url, **engine_kwargs)
            if sessionmaker_fn is None:
                from sqlalchemy.ext.asyncio import async_sessionmaker  # type: ignore

                maker_kwargs.setdefault("expire_on_commit", False)
                maker = async_sessionmaker(bind=engine, **maker_kwargs)
            else:
                maker = sessionmaker_fn(bind=engine, **maker_kwargs)
            return {"engine": engine, "session_factory": maker}
        if create_engine_fn is None:
            from sqlalchemy import create_engine as _create_engine  # type: ignore

            engine = _create_engine(url, **engine_kwargs)
        else:
            engine = create_engine_fn(url, **engine_kwargs)
        if sessionmaker_fn is None:
            from sqlalchemy.orm import sessionmaker  # type: ignore

            maker = sessionmaker(bind=engine, **maker_kwargs)
        else:
            maker = sessionmaker_fn(bind=engine, **maker_kwargs)
        return {"engine": engine, "session_factory": maker}

    async def _factory(a):
        bundle = _create(a)
        setattr(a.state, engine_key, bundle["engine"])
        return bundle["session_factory"]

    async def _cleanup(factory, a):
        engine = a.state.get(engine_key)
        if engine is not None and hasattr(engine, "dispose"):
            result = engine.dispose()
            if inspect.isawaitable(result):
                await result
        try:
            delattr(a.state, engine_key)
        except Exception:
            pass

    app.add_state_resource(session_factory_key, _factory, cleanup=_cleanup)
