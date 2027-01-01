"""Helpers for ASGI apps mounted with ``Cheema.mount()`` / ``Cheema.mount_host()``: lifespan
forwarding, the ``login_required()`` gate and ``mount_streamlit()``.

Two things other ASGI apps expect from the app they are mounted in:

* **Lifespan.** Starlette-based apps (FastAPI, NiceGUI, Streamlit's ``st.App``) and other
  Cheema apps run their startup and shutdown code from the ASGI ``lifespan`` scope. The
  parent forwards its own lifespan to each mounted app, the way an ASGI server would.
* **Paths.** Starlette expects ``scope["path"]`` to keep the mount prefix and
  ``scope["root_path"]`` to name it; it builds asset, redirect and ``url_for`` URLs from
  both. Cheema apps (and most plain ASGI callables written for Cheema) expect the prefix
  stripped from ``path``. ``mount(..., full_path=None)`` picks the Starlette style for
  Starlette-based apps and keeps the stripped style for everything else.
"""
from __future__ import annotations

import asyncio
import inspect
import os
from typing import Any, Callable, Optional, Union
from urllib.parse import quote

_DONE = object()

# The ``root_path`` that a scope's ``path`` no longer starts with. Servers and Starlette-based apps
# put it in front of ``path``; the outermost Cheema app takes it off, and a mount takes off its prefix.
PATH_ROOT = "cheema.path_root"
# The part of it that the server sent in front of ``path``.
SENT_ROOT = "cheema.sent_root"


def public_path(scope: dict, path: str) -> str:
    """``path`` in this app as a browser asks for it: behind the proxy path and mount prefix."""
    root = str(scope.get("root_path") or "").rstrip("/")
    if root and scope.get(PATH_ROOT) != root and (path == root or path.startswith(root + "/")):
        return path  # the app spells its root path out in its own routes
    return root + path


def is_starlette_app(app: Any) -> bool:
    """True if ``app`` is an instance of a Starlette subclass (FastAPI, NiceGUI, ...)."""
    for cls in type(app).__mro__:
        module = getattr(cls, "__module__", "") or ""
        if module == "starlette" or module.startswith("starlette."):
            return True
    return False


class MountedLifespan:
    """Drive the ASGI lifespan protocol of one mounted app from the parent's lifespan.

    The child runs in its own task for as long as the parent is started, like it would
    under a server. A child that does not speak the lifespan protocol (it raises or
    returns before answering ``lifespan.startup``) is treated as having no lifespan, as
    the ASGI spec asks servers to do. ``state`` is the lifespan state dict the child may
    fill (Starlette's ``lifespan`` yielding a dict); it is copied into each request scope
    sent to the child.
    """

    def __init__(self, app: Any):
        self.app = app
        self.state: dict[str, Any] = {}
        self._task: Optional[asyncio.Task] = None
        self._inbox: Optional[asyncio.Queue] = None
        self._outbox: Optional[asyncio.Queue] = None
        self.supported = True

    async def _run(self, scope: dict, receive, send):
        assert self._outbox is not None
        try:
            await self.app(scope, receive, send)
        except BaseException as exc:  # reported to whoever waits for the next message
            await self._outbox.put((_DONE, exc))
            if not isinstance(exc, Exception):
                raise
        else:
            await self._outbox.put((_DONE, None))

    async def _next_message(self):
        assert self._outbox is not None
        return await self._outbox.get()

    async def startup(self) -> None:
        self.state = {}
        self.supported = True
        inbox: asyncio.Queue = asyncio.Queue()
        outbox: asyncio.Queue = asyncio.Queue()
        self._inbox, self._outbox = inbox, outbox

        async def receive():
            return await inbox.get()

        async def send(message):
            await outbox.put(message)

        scope = {"type": "lifespan", "asgi": {"version": "3.0", "spec_version": "2.0"}, "state": self.state}
        self._task = asyncio.create_task(self._run(scope, receive, send))
        await inbox.put({"type": "lifespan.startup"})
        message = await self._next_message()
        if isinstance(message, tuple) and message and message[0] is _DONE:
            # No lifespan support: the app raised or returned without answering.
            self.supported = False
            self._task = None
            return
        kind = message.get("type") if isinstance(message, dict) else None
        if kind == "lifespan.startup.failed":
            await self._finish()
            raise RuntimeError(message.get("message") or f"startup of mounted app {self.app!r} failed")
        if kind != "lifespan.startup.complete":
            await self._finish()
            raise RuntimeError(f"mounted app {self.app!r} sent {kind!r} during lifespan startup")

    async def shutdown(self) -> None:
        if self._task is None or self._inbox is None:
            return
        await self._inbox.put({"type": "lifespan.shutdown"})
        message = await self._next_message()
        await self._finish()
        if isinstance(message, tuple) and message and message[0] is _DONE:
            if message[1] is not None:
                raise RuntimeError(f"mounted app {self.app!r} failed during shutdown") from message[1]
            return
        if isinstance(message, dict) and message.get("type") == "lifespan.shutdown.failed":
            raise RuntimeError(message.get("message") or f"shutdown of mounted app {self.app!r} failed")

    async def _finish(self):
        task, self._task = self._task, None
        if task is None:
            return
        if not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
            except (TimeoutError, asyncio.TimeoutError):
                task.cancel()
        try:
            await task
        except BaseException:
            pass


def login_required(
    key: str = "user",
    *,
    login_url: Optional[str] = None,
    next_param: str = "next",
    check: Optional[Callable[[Any], Any]] = None,
) -> Callable[[Any], Any]:
    """Build an ``auth=`` gate for ``mount()`` from the session login the API already uses.

    The gate lets a request through when ``request.session[key]`` is set (it needs
    ``SessionMiddleware``) and returns that value, which the mounted app finds in
    ``scope["cheema.mount_auth"]``. ``check`` is an optional extra test on that value,
    such as a role (sync or async); when it fails the answer is 403.

    Signed-out page requests (``GET`` and ``HEAD``) are sent to ``login_url`` when you
    give one, with the page they asked for in ``?next=``; everything else gets a 401.
    WebSockets are closed with code 1008 either way.
    """
    from .errors import HTTPError
    from .response import RedirectResponse

    if login_url is not None and not login_url.startswith("/"):
        raise ValueError("login_url must be a path on this site, starting with /")

    def gate(request: Any) -> Any:
        session = request.scope.get("cheema.session")
        user = session.get(key) if isinstance(session, dict) else None
        if not user:
            if login_url is not None and request.scope.get("type") == "http" and request.scope.get("method") in ("GET", "HEAD"):
                here = public_path(request.scope, request.scope.get("path", "") or "/")
                query = request.scope.get("query_string", b"")
                if query:
                    here += "?" + query.decode("latin1")
                sep = "&" if "?" in login_url else "?"
                return RedirectResponse(f"{login_url}{sep}{next_param}={quote(here, safe='/')}", status=303)
            raise HTTPError(401, "Unauthorized")
        if check is None:
            return user
        passed = check(user)
        if inspect.isawaitable(passed):
            return wait(user, passed)
        if not passed:
            raise HTTPError(403, "Forbidden")
        return user

    async def wait(user: Any, passed: Any) -> Any:
        if not await passed:
            raise HTTPError(403, "Forbidden")
        return user

    return gate



def _need_streamlit() -> Any:
    try:
        return __import__("streamlit.starlette", fromlist=["App"])
    except ImportError as exc:
        raise RuntimeError("mount_streamlit() needs Streamlit 1.68 or newer: pip install 'py-cheema-api[streamlit]'") from exc


def mount_streamlit(
    app: Any,
    prefix: str,
    script: Union[str, "os.PathLike[str]", Any],
    *,
    name: Optional[str] = None,
    auth: Optional[Callable[..., Any]] = None,
    **app_kwargs: Any,
) -> Any:
    """Mount a Streamlit script (or an ``st.App`` you built) at ``prefix``.

    ``script`` is the path of the Streamlit script; ``app_kwargs`` (``secrets=``,
    ``lifespan=``, ``routes=``, ``middleware=`` ...) go to ``st.App``. You can also pass
    an ``st.App`` you built yourself.

    What the helper wires up for you:

    * Streamlit's runtime starts and stops with this app's own startup and shutdown
      (through ``st.App.lifespan()``), so your ``st.App(lifespan=...)`` hooks run too.
    * Requests reach Streamlit with the full path and ``root_path`` it expects, so its
      pages, assets and WebSocket work under the prefix.
    * ``name`` lets ``app.url_path_for(name, path="/")`` build links to the dashboard.
    * ``auth`` gates every page and WebSocket, as ``mount(..., auth=)`` does; pass
      ``login_required(login_url="/login")`` to reuse the session login.

    Returns the ``st.App``.
    """
    if isinstance(script, (str, os.PathLike)):
        st_app = _need_streamlit().App(script, **app_kwargs)
    else:
        if app_kwargs:
            raise TypeError("app_kwargs are only used when script is a path")
        st_app = script
    if not callable(getattr(st_app, "lifespan", None)):
        raise TypeError("mount_streamlit() needs a script path or a streamlit st.App")

    lifespan_factory = st_app.lifespan()
    contexts: list[Any] = []

    async def _start_streamlit():
        ctx = lifespan_factory(st_app)
        await ctx.__aenter__()
        contexts.append(ctx)

    async def _stop_streamlit():
        while contexts:
            ctx = contexts.pop()
            await ctx.__aexit__(None, None, None)

    app.on_event("startup")(_start_streamlit)
    app.on_event("shutdown")(_stop_streamlit)
    app.mount(prefix, st_app, name=name, lifespan=False, full_path=True, auth=auth)
    return st_app
