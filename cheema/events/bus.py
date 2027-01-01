"""In-process event bus: ``@app.on("order.created")`` listeners and ``await app.emit(...)``."""
from __future__ import annotations

import asyncio
import fnmatch
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .._handlers import annotated_as, run_handler
from ..annotations import signature
from ..logs import log_event
from ..utils import call_callable

__all__ = ["Event", "EventBus"]


@dataclass(slots=True)
class Event:
    """One emitted event. Listeners get it whole, or just ``data`` (see ``EventBus.on``)."""

    name: str
    data: Any = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    time: float = field(default_factory=time.time)


@dataclass(slots=True)
class _Listener:
    pattern: str
    fn: Callable[..., Any]
    wants_event: bool
    wildcard: bool


def _wants_event(fn: Callable[..., Any]) -> bool:
    """A listener with no parameters gets nothing; one annotated ``Event`` or named ``event`` gets the Event."""
    try:
        params = list(signature(fn).parameters.values())
    except (TypeError, ValueError):
        return False
    if not params:
        return False
    first = params[0]
    return first.name == "event" or annotated_as(fn, first.annotation, Event)


class EventBus:
    """Named application events inside one process.

    ``@bus.on("order.created")`` registers a listener (``*`` and ``?`` wildcards work, as in
    ``"order.*"``); ``await bus.emit("order.created", data)`` runs every matching listener in the
    background, so the caller doesn't wait. ``emit(..., wait=True)`` runs them now and waits.
    A failing listener is logged as ``event.listener_failed`` and doesn't stop the others.
    ``await bus.drain()`` waits for background listeners; the app does this at shutdown.
    """

    def __init__(self, *, max_pending: int = 10_000):
        self._listeners: list[_Listener] = []
        self._exact: dict[str, list[_Listener]] = {}
        self._tasks: set[asyncio.Task] = set()
        self.max_pending = int(max_pending)
        self.emitted = 0
        self.failed = 0
        self.dropped = 0

    # -- registration ---------------------------------------------------------------------
    def on(self, pattern: str, fn: Optional[Callable[..., Any]] = None):
        """Register ``fn`` for events matching ``pattern``. Works as ``@bus.on("x")`` or ``bus.on("x", fn)``.

        The listener is called with the ``Event`` when its first parameter is named ``event`` or
        annotated ``Event``, with no arguments when it takes none, and with ``event.data`` otherwise.
        Sync listeners run in the thread pool.
        """
        if not pattern or not isinstance(pattern, str):
            raise ValueError("event pattern must be a non-empty string")

        def deco(f: Callable[..., Any]):
            listener = _Listener(pattern=pattern, fn=f, wants_event=_wants_event(f), wildcard=any(c in pattern for c in "*?["))
            self._listeners.append(listener)
            if not listener.wildcard:
                self._exact.setdefault(pattern, []).append(listener)
            return f

        return deco(fn) if fn is not None else deco

    def off(self, pattern: str, fn: Optional[Callable[..., Any]] = None) -> int:
        """Remove listeners for ``pattern`` (only ``fn`` when given). Returns how many were removed."""
        keep, removed = [], 0
        for listener in self._listeners:
            if listener.pattern == pattern and (fn is None or listener.fn is fn):
                removed += 1
            else:
                keep.append(listener)
        self._listeners = keep
        self._exact = {}
        for listener in keep:
            if not listener.wildcard:
                self._exact.setdefault(listener.pattern, []).append(listener)
        return removed

    def listeners(self, name: str) -> list[Callable[..., Any]]:
        """The listener functions an event called ``name`` would reach, in registration order."""
        return [listener.fn for listener in self._matching(name)]

    def _matching(self, name: str) -> list[_Listener]:
        if not any(entry.wildcard for entry in self._listeners):
            return list(self._exact.get(name) or [])
        return [entry for entry in self._listeners if (fnmatch.fnmatchcase(name, entry.pattern) if entry.wildcard else entry.pattern == name)]

    # -- emitting -------------------------------------------------------------------------
    async def emit(self, name: str, data: Any = None, *, wait: bool = False) -> Event:
        """Send an event to every matching listener and return the ``Event``.

        By default listeners run as background tasks. ``wait=True`` runs them now, all at once,
        and returns when they have all finished (errors are still logged, not raised).
        """
        event = data if isinstance(data, Event) and data.name == name else Event(name=name, data=data)
        self.emitted += 1
        matching = self._matching(name)
        if not matching:
            return event
        if wait:
            await asyncio.gather(*(self._run(listener, event) for listener in matching))
            return event
        for listener in matching:
            if len(self._tasks) >= self.max_pending:
                self.dropped += 1
                log_event("event.dropped", level=30, event_name=name, event_id=event.id, pending=len(self._tasks))
                continue
            task = asyncio.ensure_future(self._run(listener, event))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return event

    async def _run(self, listener: _Listener, event: Event) -> None:
        try:
            if listener.wants_event:
                await run_handler(call_callable(listener.fn, event))
            else:
                try:
                    takes_args = bool(signature(listener.fn).parameters)
                except (TypeError, ValueError):
                    takes_args = True
                if takes_args:
                    await run_handler(call_callable(listener.fn, event.data))
                else:
                    await run_handler(call_callable(listener.fn))
        except Exception as exc:
            self.failed += 1
            log_event(
                "event.listener_failed",
                level=40,
                event_name=event.name,
                event_id=event.id,
                listener=getattr(listener.fn, "__qualname__", repr(listener.fn)),
                error_kind=type(exc).__name__,
                error_message=str(exc),
            )

    @property
    def pending(self) -> int:
        """Listeners still running in the background."""
        return len(self._tasks)

    async def drain(self, timeout: Optional[float] = None) -> bool:
        """Wait for background listeners. Returns False if some were still running at ``timeout``."""
        deadline = None if timeout is None else time.monotonic() + float(timeout)
        while self._tasks:
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return False
            await asyncio.wait(set(self._tasks), timeout=remaining)
        return True

    def info(self) -> dict[str, Any]:
        return {
            "listeners": len(self._listeners),
            "patterns": sorted({entry.pattern for entry in self._listeners}),
            "emitted": self.emitted,
            "failed": self.failed,
            "dropped": self.dropped,
            "pending": self.pending,
        }
