"""Azure Service Bus with azure-servicebus (``pip install 'py-cheema-api[servicebus]'``)."""
from __future__ import annotations

import asyncio
from typing import Any, Optional

from ..databases.extras import _need
from ..logs import log_event
from .base import Broker, BrokerMessage, Subscription, encode_payload

__all__ = ["AzureServiceBusBroker"]


def _body_bytes(incoming: Any) -> bytes:
    body = getattr(incoming, "body", b"")
    if isinstance(body, (bytes, bytearray)):
        return bytes(body)
    if isinstance(body, str):
        return body.encode("utf-8")
    try:
        return b"".join(bytes(part) for part in body)
    except TypeError:
        return str(body).encode("utf-8")


class AzureServiceBusBroker(Broker):
    """Azure Service Bus queues and topics.

    Connect with a connection string, or with ``namespace`` (``"myspace.servicebus.windows.net"``) and an
    azure-identity ``credential``. Publish to a queue, or to a topic with ``topic=True``. Subscribe to a
    queue, or to a topic with ``subscription="name"``. A handler that finishes completes the message; one
    that raises abandons it, so Service Bus delivers it again and moves it to the dead-letter queue after
    the entity's max delivery count. The locks of a batch's messages are renewed while it is handled,
    for up to an hour.
    """

    kind = "servicebus"

    def __init__(self, connection_string: Optional[str] = None, *, namespace: Optional[str] = None, credential: Any = None, name: Optional[str] = None, max_messages: int = 10, max_wait_time: float = 5.0, client_kwargs: Optional[dict[str, Any]] = None, stop_timeout: float = 30.0):
        super().__init__(name=name, stop_timeout=stop_timeout)
        if not connection_string and not (namespace and credential is not None):
            raise ValueError("pass a connection string, or namespace= and credential=")
        self.connection_string = connection_string
        self.namespace = namespace
        self.credential = credential
        self.max_messages = max(1, int(max_messages))
        self.max_wait_time = float(max_wait_time)
        self.client_kwargs = dict(client_kwargs or {})
        self.client: Any = None
        self._senders: dict[tuple[str, bool], Any] = {}
        self._sending: dict[tuple[str, bool], asyncio.Lock] = {}
        self._module: Any = None
        self._aio: Any = None

    async def connect(self) -> None:
        if self._connected:
            return
        aio = self._aio = _need("azure.servicebus.aio", "servicebus", "AzureServiceBusBroker")
        self._module = _need("azure.servicebus", "servicebus", "AzureServiceBusBroker")
        if self.connection_string:
            self.client = aio.ServiceBusClient.from_connection_string(self.connection_string, **self.client_kwargs)
        else:
            self.client = aio.ServiceBusClient(self.namespace, self.credential, **self.client_kwargs)
        self._connected = True

    async def close(self) -> None:
        self._connected = False
        senders, self._senders = list(self._senders.values()), {}
        for sender in senders:
            try:
                await sender.close()
            except Exception:
                pass
        client, self.client = self.client, None
        if client is not None:
            await client.close()

    def _require(self) -> Any:
        if not self._connected or self.client is None:
            raise RuntimeError("AzureServiceBusBroker isn't connected: add it with app.add_broker() or call connect()")
        return self.client

    def _sender(self, target: str, topic: bool) -> Any:
        key = (target, topic)
        sender = self._senders.get(key)
        if sender is None:
            client = self._require()
            sender = client.get_topic_sender(topic_name=target) if topic else client.get_queue_sender(queue_name=target)
            self._senders[key] = sender
        return sender

    async def publish(self, target: str, message: Any, *, headers: Optional[dict[str, Any]] = None, content_type: Optional[str] = None, topic: bool = False, message_id: Optional[str] = None, subject: Optional[str] = None, session_id: Optional[str] = None, **options: Any) -> Any:
        self._require()
        body, ctype = encode_payload(message, content_type)
        msg = self._module.ServiceBusMessage(
            body,
            content_type=ctype,
            application_properties=dict(headers or {}) or None,
            message_id=message_id,
            subject=subject,
            session_id=session_id,
            **options,
        )
        # The driver's senders can't be used by two tasks at once.
        async with self._sending.setdefault((target, topic), asyncio.Lock()):
            result = await self._sender(target, topic).send_messages(msg)
        self.published += 1
        return result

    async def _consume(self, sub: Subscription, worker: int) -> None:
        client = self._require()
        subscription = sub.options.get("subscription")
        if subscription:
            receiver = client.get_subscription_receiver(topic_name=sub.source, subscription_name=subscription)
        else:
            receiver = client.get_queue_receiver(queue_name=sub.source)
        renewer = self._renewer()
        try:
            async with receiver:
                while self._consuming:
                    batch = await receiver.receive_messages(max_message_count=int(sub.options.get("max_messages", self.max_messages)), max_wait_time=self.max_wait_time)
                    with self._holding():
                        for incoming in batch if renewer is not None else ():
                            self._renew(renewer, receiver, incoming, sub)
                        for incoming in batch:
                            if self._consuming and await self._handle_raw(sub, incoming):
                                await receiver.complete_message(incoming)
                            else:
                                await receiver.abandon_message(incoming)
        finally:
            if renewer is not None:
                await renewer.close()

    async def _handle_raw(self, sub: Subscription, incoming: Any) -> bool:
        try:
            props = getattr(incoming, "application_properties", None) or {}
            headers = {(k.decode() if isinstance(k, bytes) else str(k)): (v.decode() if isinstance(v, bytes) else v) for k, v in props.items()}
            message = BrokerMessage(
                body=_body_bytes(incoming),
                source=sub.source,
                content_type=getattr(incoming, "content_type", None),
                headers=headers,
                id=getattr(incoming, "message_id", None),
                delivery_count=getattr(incoming, "delivery_count", None),
                raw=incoming,
            )
        except Exception as exc:  # one message that can't be read fails alone
            self.received += 1
            self._failed(sub, exc, getattr(incoming, "message_id", None))
            return False
        return await self._handle(sub, message)

    def _renewer(self) -> Any:
        """The driver's lock renewer: the last messages of a batch wait longer than their lock lasts."""
        make = getattr(self._aio, "AutoLockRenewer", None)
        return None if make is None else make(max_lock_renewal_duration=3600)

    def _renew(self, renewer: Any, receiver: Any, incoming: Any, sub: Subscription) -> None:
        try:
            renewer.register(receiver, incoming)
        except Exception as exc:
            log_event("broker.extend_failed", level=30, broker=self.name, backend=self.kind, source=sub.source, error_kind=type(exc).__name__, error_message=str(exc))
