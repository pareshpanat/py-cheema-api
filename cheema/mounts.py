"""Helpers for ASGI apps mounted with ``Cheema.mount()`` / ``Cheema.mount_host()``.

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
from typing import Any, Optional

_DONE = object()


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
