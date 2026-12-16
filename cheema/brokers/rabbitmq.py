"""RabbitMQ over AMQP 0-9-1 with aio-pika (``pip install 'py-cheema-api[rabbitmq]'``)."""
from __future__ import annotations

import uuid
import weakref
from typing import Any, Optional

from ..databases.extras import _need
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
    """

    kind = "rabbitmq"

    def __init__(self, url: str = "amqp://guest:guest@localhost/", *, name: Optional[str] = None, prefetch: int = 10, exchange_type: str = "topic", durable: bool = True, connect_kwargs: Optional[dict[str, Any]] = None):
        super().__init__(name=name)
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

    async def connect(self) -> None:
        if self._connected:
            return
        self._aio_pika = _need("aio_pika", "rabbitmq", "RabbitMQBroker")
        self._connection = await self._aio_pika.connect_robust(self.url, **self.connect_kwargs)
        self._channel = await self._connection.channel()
        self._connected = True

    async def close(self) -> None:
        self._connected = False
        self._exchanges.clear()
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
        self.published += 1
        return result

    async def _consume(self, sub: Subscription, worker: int) -> None:
        channel = await self._connection.channel()
        try:
            await channel.set_qos(prefetch_count=self.prefetch)
            queue = await channel.declare_queue(sub.source, durable=self.durable, arguments=sub.options.get("arguments"))
            exchange_name = sub.options.get("exchange")
            if exchange_name:
                exchange = await self._exchange(channel, exchange_name)
                for key in _as_list(sub.options.get("routing_key", sub.source)):
                    await queue.bind(exchange, routing_key=key)
            requeue = bool(sub.options.get("requeue", False))
            async with queue.iterator() as messages:
                async for incoming in messages:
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
        finally:
            await channel.close()


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(v) for v in value]
    return [str(value)]
