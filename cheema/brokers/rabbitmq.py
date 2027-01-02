"""RabbitMQ over AMQP 0-9-1 with aio-pika (``pip install 'py-cheema-api[rabbitmq]'``)."""
from __future__ import annotations

import asyncio
import uuid
import weakref
from typing import Any, Optional

from ..databases.extras import _need
from ..logs import log_event
from .base import Broker, BrokerMessage, Subscription, encode_payload

__all__ = ["RabbitMQBroker"]


class RabbitMQBroker(Broker):
    """RabbitMQ with aio-pika's reconnecting connection.

    ``publish("orders", data)`` sends to the queue ``orders`` through the default exchange;
    ``publish("order.created", data, exchange="events")`` sends to a named exchange with that
    routing key. ``@broker.subscriber("billing", exchange="events", routing_key="order.*")`` declares
    the durable queue ``billing``, binds it, and consumes it. A handler that raises rejects the
    message without requeueing it, so RabbitMQ sends it to the queue's dead-letter exchange if one
    is set; pass ``requeue=True`` to the subscriber to put it back on the queue instead.

    ``connect()`` declares the queues of the subscribers registered so far, so what is published before
    a worker's first start waits there; ``app.add_broker(broker, consume=False)`` also declares and binds
    those with an ``exchange``. A message to a queue that nobody declared is dropped by
    RabbitMQ and logged as ``broker.unroutable``. ``durable=False`` asks for queues and exchanges that
    a restart of RabbitMQ removes. Current versions refuse such queues unless the server permits
    ``transient_nonexcl_queues``, and ``connect()`` doesn't declare them.
    """

    kind = "rabbitmq"

    def __init__(self, url: str = "amqp://guest:guest@localhost/", *, name: Optional[str] = None, prefetch: int = 10, exchange_type: str = "topic", durable: bool = True, connect_kwargs: Optional[dict[str, Any]] = None, stop_timeout: float = 30.0):
        super().__init__(name=name, stop_timeout=stop_timeout)
        self.url = url
        self.prefetch = int(prefetch)
        self.exchange_type = exchange_type
        self.durable = bool(durable)
        self.connect_kwargs = dict(connect_kwargs or {})
        self._aio_pika: Any = None
        self._connection: Any = None
        self._channel: Any = None
        # Per channel object, so a new channel never sees an exchange declared on an old one.
        self._exchanges: weakref.WeakKeyDictionary[Any, dict[str, Any]] = weakref.WeakKeyDictionary()
        self._declared: dict[int, float] = {}  # id of a subscription -> when its queue was last declared ahead
        self._declaring = asyncio.Lock()
        self._tried: dict[int, asyncio.Future] = {}  # id of a subscription -> done once its consumer tried to declare

    async def connect(self) -> None:
        if self._connected:
            return
        self._aio_pika = _need("aio_pika", "rabbitmq", "RabbitMQBroker")
        self._connection = await self._aio_pika.connect_robust(self.url, **self.connect_kwargs)
        self._channel = await self._connection.channel()
        self._connected = True
        for sub in self._subscriptions:
            if not sub.options.get("exchange"):
                await self._declare_ahead(sub)

    async def start(self) -> None:
        """Start every subscriber, and return once their queues are declared."""
        if self._consuming:
            return
        loop = asyncio.get_running_loop()
        self._tried = {id(sub): loop.create_future() for sub in self._subscriptions}
        await super().start()
        if self._tried:
            await asyncio.wait(list(self._tried.values()), timeout=5.0)

    async def _declare_all(self) -> None:
        """Declare and bind every subscriber's queue, for a process that only publishes."""
        for sub in self._subscriptions:
            await self._declare_ahead(sub)

    async def _declare_ahead(self, sub: Subscription, since: float = float("inf")) -> bool:
        """Declare one queue before its consumer does. A refusal is logged: this process may be allowed to publish only."""
        if not self.durable:  # a server that refuses these closes the whole connection
            return False
        async with self._declaring:
            if self._declared.get(id(sub), float("-inf")) >= since:  # another publish did it meanwhile
                return True
            now = asyncio.get_running_loop().time()
            try:
                channel = await self._connection.channel()
                try:
                    await self._declare(channel, sub)
                finally:
                    await channel.close()
            except Exception as exc:
                log_event("broker.declare_failed", level=30, broker=self.name, backend=self.kind, source=sub.source, error_kind=type(exc).__name__, error_message=str(exc))
                return False
            self._declared[id(sub)] = now
            return True

    async def _declare(self, channel: Any, sub: Subscription) -> Any:
        queue = await channel.declare_queue(sub.source, durable=self.durable, arguments=sub.options.get("arguments"))
        exchange_name = sub.options.get("exchange")
        if exchange_name:
            exchange = await self._exchange(channel, exchange_name)
            for key in _as_list(sub.options.get("routing_key", sub.source)):
                await queue.bind(exchange, routing_key=key)
        return queue

    async def close(self) -> None:
        self._connected = False
        self._exchanges.clear()
        self._declared.clear()
        connection, self._connection, self._channel = self._connection, None, None
        if connection is not None:
            await connection.close()

    async def _exchange(self, channel: Any, name: str) -> Any:
        if not name:
            return channel.default_exchange
        declared = self._exchanges.get(channel)
        if declared is None:
            declared = {}
            self._exchanges[channel] = declared
        exchange = declared.get(name)
        if exchange is None:
            exchange_type = getattr(self._aio_pika.ExchangeType, self.exchange_type.upper())
            exchange = await channel.declare_exchange(name, exchange_type, durable=self.durable)
            declared[name] = exchange
        return exchange

    async def publish(self, target: str, message: Any, *, headers: Optional[dict[str, Any]] = None, content_type: Optional[str] = None, exchange: str = "", message_id: Optional[str] = None, **options: Any) -> Any:
        if not self._connected:
            raise RuntimeError("RabbitMQBroker isn't connected: add it with app.add_broker() or call connect()")
        body, ctype = encode_payload(message, content_type)
        msg = self._aio_pika.Message(
            body,
            content_type=ctype,
            headers=dict(headers or {}),
            message_id=message_id or uuid.uuid4().hex,
            delivery_mode=self._aio_pika.DeliveryMode.PERSISTENT if self.durable else self._aio_pika.DeliveryMode.NOT_PERSISTENT,
            **options,
        )
        ex = await self._exchange(self._channel, exchange)
        result = await ex.publish(msg, routing_key=target)
        if not exchange and _returned(result):
            sub = next((s for s in self._subscriptions if s.source == target), None)
            if sub is not None and await self._declare_ahead(sub, asyncio.get_running_loop().time()):
                result = await ex.publish(msg, routing_key=target)
            if _returned(result):
                log_event("broker.unroutable", level=30, broker=self.name, backend=self.kind, target=target, message_id=msg.message_id, message=f"RabbitMQ dropped a message: there is no queue named {target!r}")
        self.published += 1
        return result

    async def _consume(self, sub: Subscription, worker: int) -> None:
        channel = await self._connection.channel()
        try:
            try:
                await channel.set_qos(prefetch_count=self.prefetch)
                queue = await self._declare(channel, sub)
            finally:
                tried = self._tried.get(id(sub))
                if tried is not None and not tried.done():
                    tried.set_result(None)
            requeue = bool(sub.options.get("requeue", False))
            async with queue.iterator() as messages:
                async for incoming in messages:
                    with self._holding():
                        message = BrokerMessage(
                            body=bytes(incoming.body),
                            source=sub.source,
                            content_type=incoming.content_type,
                            headers=dict(incoming.headers or {}),
                            id=incoming.message_id,
                            delivery_count=2 if getattr(incoming, "redelivered", False) else 1,
                            raw=incoming,
                        )
                        if await self._handle(sub, message):
                            await incoming.ack()
                        else:
                            await incoming.reject(requeue=requeue)
                    if not self._consuming:
                        break
        finally:
            await channel.close()


def _returned(result: Any) -> bool:
    """True when RabbitMQ handed a message back because it reached no queue."""
    return getattr(getattr(result, "delivery", None), "name", None) == "Basic.Return"


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(v) for v in value]
    return [str(value)]
