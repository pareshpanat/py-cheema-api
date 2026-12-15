"""Publish and subscribe across workers, for WebSockets and server-sent events.

``Broadcast()`` keeps messages inside one process. ``Broadcast("redis://...")`` (Redis Pub/Sub,
``[redis]`` extra) and ``Broadcast("postgresql://...")`` (Postgres LISTEN/NOTIFY, ``[postgres]``
extra) reach every worker and every server that uses the same Redis or Postgres.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Optional, Protocol

from ..databases.extras import _maybe_await, _need
from ..logs import log_event
from ..response import SSEEvent

__all__ = [
    "Broadcast",
    "BroadcastBackend",
    "BroadcastMessage",
    "MemoryBroadcast",
    "PostgresBroadcast",
    "RedisBroadcast",
    "Subscriber",
]


@dataclass(slots=True, frozen=True)
class BroadcastMessage:
    """A message received on ``channel``. ``data`` is the text that was published."""

    channel: str
    data: str

    def json(self) -> Any:
        return json.loads(self.data)


class BroadcastBackend(Protocol):
    """What ``Broadcast`` needs from a transport. ``deliver(channel, text)`` is set by ``Broadcast``."""

    kind: str

    def bind(self, deliver) -> None: ...

    async def connect(self) -> None: ...

    async def disconnect(self) -> None: ...

    async def subscribe(self, channel: str) -> None: ...

    async def unsubscribe(self, channel: str) -> None: ...

    async def publish(self, channel: str, message: str) -> None: ...


class MemoryBroadcast:
    """Delivers messages to subscribers in this process only. Good for one worker and for tests."""

    kind = "memory"

    def __init__(self) -> None:
        self._deliver: Any = None

    def bind(self, deliver) -> None:
        self._deliver = deliver

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        return None

    async def subscribe(self, channel: str) -> None:
        return None

    async def unsubscribe(self, channel: str) -> None:
        return None

    async def publish(self, channel: str, message: str) -> None:
        self._deliver(channel, message)


class RedisBroadcast:
    """Redis Pub/Sub (``pip install 'py-cheema-api[redis]'``).

    Pass a ``url``, a redis-py asyncio ``client``, or a ``RedisDatabase`` added with
    ``app.add_database()`` (its client is used once it's connected). ``prefix`` is put in front of
    every channel name on the Redis side, so several apps can share one Redis.
    """

    kind = "redis"

    def __init__(self, url: Optional[str] = None, *, client: Any = None, database: Any = None, prefix: str = "", poll_timeout: float = 1.0):
        if url is None and client is None and database is None:
            raise TypeError("RedisBroadcast needs a url, a client or a database")
        self.url = url
        self.prefix = prefix
        self.poll_timeout = float(poll_timeout)
        self._given_client = client
        self._database = database
        self._client: Any = None
        self._owns_client = False
        self._pubsub: Any = None
        self._reader: Optional[asyncio.Task] = None
        self._channels: set[str] = set()
        self._deliver: Any = None

    def bind(self, deliver) -> None:
        self._deliver = deliver

    def _remote(self, channel: str) -> str:
        return f"{self.prefix}{channel}"

    async def connect(self) -> None:
        if self._given_client is not None:
            self._client = self._given_client
        elif self._database is not None:
            self._client = getattr(self._database, "client", None)
            if self._client is None:
                raise RuntimeError("the Redis database isn't connected yet: add it with app.add_database() before the broadcast")
        else:
            redis_asyncio = _need("redis.asyncio", "redis", "RedisBroadcast")
            self._client = redis_asyncio.from_url(self.url)
            self._owns_client = True
        self._pubsub = self._client.pubsub()
        self._reader = asyncio.ensure_future(self._read())

    async def disconnect(self) -> None:
        reader, self._reader = self._reader, None
        if reader is not None:
            reader.cancel()
            try:
                await reader
            except BaseException:
                pass
        pubsub, self._pubsub = self._pubsub, None
        if pubsub is not None:
            closer = getattr(pubsub, "aclose", None) or getattr(pubsub, "close", None)
            if closer is not None:
                await _maybe_await(closer())
        client, self._client = self._client, None
        if client is not None and self._owns_client:
            closer = getattr(client, "aclose", None) or getattr(client, "close", None)
            if closer is not None:
                await _maybe_await(closer())
        self._owns_client = False
        self._channels.clear()

    async def subscribe(self, channel: str) -> None:
        self._channels.add(channel)
        await _maybe_await(self._pubsub.subscribe(self._remote(channel)))

    async def unsubscribe(self, channel: str) -> None:
        self._channels.discard(channel)
        await _maybe_await(self._pubsub.unsubscribe(self._remote(channel)))

    async def publish(self, channel: str, message: str) -> None:
        await _maybe_await(self._client.publish(self._remote(channel), message))

    async def _read(self) -> None:
        while True:
            if not self._channels:
                await asyncio.sleep(min(self.poll_timeout, 0.1))
                continue
            try:
                msg = await self._pubsub.get_message(ignore_subscribe_messages=True, timeout=self.poll_timeout)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_event("broadcast.read_failed", level=40, backend="redis", error_kind=type(exc).__name__, error_message=str(exc))
                await asyncio.sleep(self.poll_timeout)
                continue
            if not msg or msg.get("type") != "message":
                continue
            channel = msg.get("channel")
            data = msg.get("data")
            if isinstance(channel, bytes):
                channel = channel.decode("utf-8", "replace")
            if isinstance(data, bytes):
                data = data.decode("utf-8", "replace")
            channel = str(channel)
            if self.prefix and channel.startswith(self.prefix):
                channel = channel[len(self.prefix):]
            self._deliver(channel, str(data))


class PostgresBroadcast:
    """Postgres LISTEN/NOTIFY (``pip install 'py-cheema-api[postgres]'``).

    Pass a ``dsn``, or a ``PostgresDatabase`` to reuse its URL. Listening needs a connection of its
    own, so this opens one dedicated asyncpg connection. Postgres limits a message to 8000 bytes.
    """

    kind = "postgres"
    MAX_PAYLOAD = 7999

    def __init__(self, dsn: Optional[str] = None, *, database: Any = None, connect_kwargs: Optional[dict[str, Any]] = None):
        if dsn is None and database is None:
            raise TypeError("PostgresBroadcast needs a dsn or a database")
        self.dsn = dsn
        self._database = database
        self.connect_kwargs = dict(connect_kwargs or {})
        self._conn: Any = None
        self._lock = asyncio.Lock()
        self._deliver: Any = None

    def bind(self, deliver) -> None:
        self._deliver = deliver

    def _on_notify(self, _connection: Any, _pid: Any, channel: str, payload: str) -> None:
        self._deliver(channel, payload)

    async def connect(self) -> None:
        asyncpg = _need("asyncpg", "postgres", "PostgresBroadcast")
        dsn = self.dsn or getattr(self._database, "url", None)
        if not dsn:
            raise RuntimeError("PostgresBroadcast couldn't find a connection URL on the database")
        self._conn = await asyncpg.connect(dsn, **self.connect_kwargs)

    async def disconnect(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            await _maybe_await(conn.close())

    async def subscribe(self, channel: str) -> None:
        async with self._lock:
            await self._conn.add_listener(channel, self._on_notify)

    async def unsubscribe(self, channel: str) -> None:
        async with self._lock:
            await self._conn.remove_listener(channel, self._on_notify)

    async def publish(self, channel: str, message: str) -> None:
        if len(message.encode("utf-8")) > self.MAX_PAYLOAD:
            raise ValueError("Postgres NOTIFY messages must be under 8000 bytes")
        async with self._lock:
            await self._conn.execute("SELECT pg_notify($1, $2)", channel, message)


def _backend_from_url(url: str) -> Any:
    scheme = url.split(":", 1)[0].lower()
    if scheme in ("memory", ""):
        return MemoryBroadcast()
    if scheme in ("redis", "rediss", "unix"):
        return RedisBroadcast(url)
    if scheme in ("postgres", "postgresql"):
        return PostgresBroadcast(url)
    raise ValueError(f"unsupported broadcast URL scheme {scheme!r}: use memory://, redis:// or postgresql://")


class Subscriber:
    """Messages for one subscription, in order. Iterate with ``async for message in subscriber``."""

    def __init__(self, channel: str, max_queue: int):
        self.channel = channel
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=max(1, int(max_queue)))
        self.dropped = 0

    def _put(self, message: BroadcastMessage) -> bool:
        try:
            self._queue.put_nowait(message)
            return True
        except asyncio.QueueFull:
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            self._queue.put_nowait(message)
            self.dropped += 1
            return False

    async def get(self, timeout: Optional[float] = None) -> BroadcastMessage:
        if timeout is None:
            return await self._queue.get()
        return await asyncio.wait_for(self._queue.get(), timeout)

    def __aiter__(self) -> "Subscriber":
        return self

    async def __anext__(self) -> BroadcastMessage:
        return await self._queue.get()


class Broadcast:
    """Pub/sub channels shared by every worker that uses the same backend.

    ``Broadcast()`` or ``Broadcast("memory://")`` stays in this process; ``"redis://..."`` and
    ``"postgresql://..."`` reach other workers, or pass a backend object. Add it to the app with
    ``app.add_broadcast(broadcast)`` so it connects at startup.

    - ``await broadcast.publish("chat", {"text": "hi"})``: text is sent as is, anything else as JSON.
    - ``async with broadcast.subscribe("chat") as sub: async for message in sub: ...``
    - ``broadcast.relay("chat", manager, group="room-1")``: forward a channel to WebSocket clients.
    - ``EventSourceResponse(broadcast.sse("chat"))``: stream a channel as server-sent events.

    Each subscriber keeps up to ``max_queue`` messages; when a slow client falls behind, the oldest
    are dropped and counted.
    """

    def __init__(self, backend: Any = None, *, max_queue: int = 1000):
        if backend is None:
            backend = MemoryBroadcast()
        elif isinstance(backend, str):
            backend = _backend_from_url(backend)
        self.backend = backend
        self.max_queue = int(max_queue)
        self._subscribers: dict[str, set[Subscriber]] = {}
        self._remote: set[str] = set()
        self._lock = asyncio.Lock()
        self._relays: set[asyncio.Task] = set()
        self._connected = False
        self.published = 0
        self.delivered = 0
        self.dropped = 0
        backend.bind(self._deliver)

    @property
    def kind(self) -> str:
        return str(getattr(self.backend, "kind", type(self.backend).__name__))

    @property
    def connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        if self._connected:
            return
        await self.backend.connect()
        self._connected = True
        for channel in list(self._subscribers):
            await self.backend.subscribe(channel)
            self._remote.add(channel)

    async def disconnect(self) -> None:
        relays = list(self._relays)
        for task in relays:
            task.cancel()
        for task in relays:
            try:
                await task
            except BaseException:
                pass
        self._relays.clear()
        if self._connected:
            self._connected = False
            self._remote.clear()
            await self.backend.disconnect()

    async def __aenter__(self) -> "Broadcast":
        await self.connect()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.disconnect()

    def _deliver(self, channel: str, text: str) -> None:
        subscribers = self._subscribers.get(channel)
        if not subscribers:
            return
        message = BroadcastMessage(channel=channel, data=text)
        for sub in list(subscribers):
            if not sub._put(message):
                self.dropped += 1
            self.delivered += 1

    async def publish(self, channel: str, message: Any) -> None:
        if not self._connected:
            raise RuntimeError("broadcast isn't connected: add it with app.add_broadcast() or call connect()")
        text = message if isinstance(message, str) else json.dumps(message, separators=(",", ":"), ensure_ascii=False, default=str)
        self.published += 1
        await self.backend.publish(channel, text)

    @asynccontextmanager
    async def subscribe(self, channel: str, *, max_queue: Optional[int] = None) -> AsyncIterator[Subscriber]:
        sub = Subscriber(channel, self.max_queue if max_queue is None else max_queue)
        async with self._lock:
            members = self._subscribers.setdefault(channel, set())
            members.add(sub)
            if self._connected and channel not in self._remote:
                await self.backend.subscribe(channel)
                self._remote.add(channel)
        try:
            yield sub
        finally:
            async with self._lock:
                current = self._subscribers.get(channel)
                if current is not None:
                    current.discard(sub)
                    if not current:
                        self._subscribers.pop(channel, None)
                        if self._connected and channel in self._remote:
                            self._remote.discard(channel)
                            try:
                                await self.backend.unsubscribe(channel)
                            except Exception as exc:
                                log_event("broadcast.unsubscribe_failed", level=30, channel=channel, error_kind=type(exc).__name__)

    def relay(self, channel: str, manager: Any, *, group: Optional[str] = None) -> asyncio.Task:
        """Forward every message on ``channel`` to the WebSocket clients of a ``ConnectionManager``.

        Runs until the broadcast disconnects (or you cancel the returned task). Pair it with
        ``broadcast.publish()`` in place of ``manager.broadcast_text()`` so clients on every
        worker get the message.
        """

        async def _run() -> None:
            async with self.subscribe(channel) as sub:
                async for message in sub:
                    await manager.broadcast_text(message.data, group=group)

        task = asyncio.ensure_future(_run())
        self._relays.add(task)
        task.add_done_callback(self._relays.discard)
        return task

    async def sse(self, channel: str, *, event: Optional[str] = None, json_data: bool = False) -> AsyncIterator[SSEEvent]:
        """Server-sent events for ``channel``: ``return EventSourceResponse(broadcast.sse("news"))``.

        ``event`` sets the SSE event name (default: none). With ``json_data=True`` the message is
        parsed as JSON before it's sent, so dicts arrive as JSON objects either way.
        """
        async with self.subscribe(channel) as sub:
            async for message in sub:
                yield SSEEvent(data=message.json() if json_data else message.data, event=event)

    def info(self) -> dict[str, Any]:
        return {
            "backend": self.kind,
            "connected": self._connected,
            "channels": sorted(self._subscribers),
            "subscribers": sum(len(v) for v in self._subscribers.values()),
            "published": self.published,
            "delivered": self.delivered,
            "dropped": self.dropped,
            "relays": len(self._relays),
        }
