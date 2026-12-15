"""What every message broker shares: subscribers, publishing, payload encoding and consumer tasks."""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from ..annotations import signature
from ..logs import log_event
from ..utils import call_callable

__all__ = ["Broker", "BrokerMessage", "Subscription", "encode_payload"]


def _media(content_type: Optional[str]) -> str:
    return (content_type or "").split(";", 1)[0].strip().lower()


def encode_payload(message: Any, content_type: Optional[str] = None) -> tuple[bytes, str]:
    """Bytes go as they are, text as UTF-8, a ``CloudEvent`` in its JSON form, and anything else as JSON."""
    to_json = getattr(message, "to_json", None)
    if callable(to_json) and type(message).__name__ == "CloudEvent":
        return str(to_json()).encode("utf-8"), content_type or "application/cloudevents+json"
    if isinstance(message, (bytes, bytearray, memoryview)):
        return bytes(message), content_type or "application/octet-stream"
    if isinstance(message, str) and not (content_type and (_media(content_type).endswith("json"))):
        return message.encode("utf-8"), content_type or "text/plain; charset=utf-8"
    return json.dumps(message, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8"), content_type or "application/json"


@dataclass(slots=True)
class BrokerMessage:
    """One received message. ``data`` decodes ``body`` by its content type (JSON, text or bytes)."""

    body: bytes
    source: str
    content_type: Optional[str] = None
    headers: dict[str, Any] = field(default_factory=dict)
    id: Optional[str] = None
    delivery_count: Optional[int] = None
    raw: Any = None

    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def json(self) -> Any:
        return json.loads(self.body)

    @property
    def data(self) -> Any:
        media = _media(self.content_type)
        if media == "application/json" or media.endswith("+json"):
            return self.json() if self.body else None
        if media.startswith("text/"):
            return self.text()
        if not media:
            try:
                return self.json()
            except ValueError:
                return self.text()
        return self.body


@dataclass(slots=True)
class Subscription:
    source: str
    handler: Callable[..., Any]
    concurrency: int = 1
    options: dict[str, Any] = field(default_factory=dict)
    wants_message: bool = False
    takes_args: bool = True


def _plan(fn: Callable[..., Any]) -> tuple[bool, bool]:
    try:
        params = list(signature(fn).parameters.values())
    except (TypeError, ValueError):
        return False, True
    if not params:
        return False, False
    first = params[0]
    wants = first.name == "message" or first.annotation is BrokerMessage or first.annotation == "BrokerMessage"
    return wants, True


class Broker:
    """Base class for message brokers. Subclasses implement ``connect``, ``close``, ``publish`` and ``_consume``.

    - ``@broker.subscriber("orders")`` registers a handler for a queue (or topic subscription). The
      handler gets the decoded payload, or the ``BrokerMessage`` when its first parameter is named
      ``message``. Returning normally acknowledges the message; raising hands it back to the broker,
      which redelivers it or moves it to its dead-letter queue, per the broker's own settings.
    - ``await broker.publish("orders", {"id": 7})``
    - ``app.add_broker(broker)`` connects at startup and runs the subscribers once the app has started.
    """

    kind = "broker"

    def __init__(self, *, name: Optional[str] = None):
        self.name = name or self.kind
        self._subscriptions: list[Subscription] = []
        self._tasks: list[asyncio.Task] = []
        self._connected = False
        self._consuming = False
        self.published = 0
        self.received = 0
        self.handled = 0
        self.failed = 0

    # -- subscribers ----------------------------------------------------------------------
    def subscriber(self, source: str, *, concurrency: int = 1, **options: Any):
        """Register a handler for ``source``. ``concurrency`` sets how many messages it handles at once."""
        if not source:
            raise ValueError("subscriber source must be a non-empty string")

        def deco(fn: Callable[..., Any]):
            wants, takes = _plan(fn)
            self._subscriptions.append(Subscription(source=source, handler=fn, concurrency=max(1, int(concurrency)), options=dict(options), wants_message=wants, takes_args=takes))
            return fn

        return deco

    @property
    def subscriptions(self) -> list[Subscription]:
        return list(self._subscriptions)

    # -- lifecycle ------------------------------------------------------------------------
    @property
    def connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:  # pragma: no cover - overridden
        self._connected = True

    async def close(self) -> None:  # pragma: no cover - overridden
        self._connected = False

    async def publish(self, target: str, message: Any, *, headers: Optional[dict[str, Any]] = None, content_type: Optional[str] = None, **options: Any) -> Any:  # pragma: no cover - overridden
        raise NotImplementedError

    async def _consume(self, sub: Subscription, worker: int) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    async def start(self) -> None:
        """Start every subscriber. Does nothing if there are none or they're already running."""
        if self._consuming:
            return
        if not self._connected:
            await self.connect()
        self._consuming = True
        for sub in self._subscriptions:
            for worker in range(sub.concurrency):
                self._tasks.append(asyncio.ensure_future(self._consume_forever(sub, worker)))
        if self._subscriptions:
            log_event("broker.consuming", broker=self.name, backend=self.kind, sources=[s.source for s in self._subscriptions])

    async def stop(self) -> None:
        self._consuming = False
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except BaseException:
                pass

    async def __aenter__(self) -> "Broker":
        await self.connect()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.stop()
        await self.close()

    async def _consume_forever(self, sub: Subscription, worker: int) -> None:
        delay = 1.0
        while self._consuming:
            try:
                await self._consume(sub, worker)
                delay = 1.0
                await asyncio.sleep(0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_event("broker.consumer_error", level=40, broker=self.name, backend=self.kind, source=sub.source, error_kind=type(exc).__name__, error_message=str(exc))
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)

    # -- handling -------------------------------------------------------------------------
    async def _handle(self, sub: Subscription, message: BrokerMessage) -> bool:
        """Run the handler. True means acknowledge; False means hand the message back."""
        self.received += 1
        try:
            if sub.wants_message:
                await call_callable(sub.handler, message)
            elif sub.takes_args:
                await call_callable(sub.handler, message.data)
            else:
                await call_callable(sub.handler)
        except Exception as exc:
            self.failed += 1
            log_event(
                "broker.handler_failed",
                level=40,
                broker=self.name,
                backend=self.kind,
                source=sub.source,
                message_id=message.id,
                delivery_count=message.delivery_count,
                error_kind=type(exc).__name__,
                error_message=str(exc),
            )
            return False
        self.handled += 1
        return True

    def info(self) -> dict[str, Any]:
        return {
            "backend": self.kind,
            "connected": self._connected,
            "consuming": self._consuming,
            "subscribers": [{"source": s.source, "concurrency": s.concurrency} for s in self._subscriptions],
            "published": self.published,
            "received": self.received,
            "handled": self.handled,
            "failed": self.failed,
        }
