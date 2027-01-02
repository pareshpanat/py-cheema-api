"""Amazon SQS and SNS with aioboto3 (``pip install 'py-cheema-api[sqs]'`` or ``[sns]``)."""
from __future__ import annotations

import asyncio
import json
import time
from contextlib import AsyncExitStack
from typing import Any, Optional

from ..databases.extras import _need
from ..logs import log_event
from .base import Broker, BrokerMessage, Subscription, encode_payload

__all__ = ["SQSBroker", "SNSBroker"]


def _attributes(headers: Optional[dict[str, Any]], content_type: str) -> dict[str, Any]:
    attrs: dict[str, Any] = {"content-type": {"DataType": "String", "StringValue": content_type}}
    for key, value in (headers or {}).items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            attrs[str(key)] = {"DataType": "String", "StringValue": str(value)}
        else:
            attrs[str(key)] = {"DataType": "Number", "StringValue": str(value)}
    if len(attrs) > 10:
        raise ValueError("SQS and SNS allow at most 10 message attributes (content-type counts as one)")
    return attrs


def _from_attributes(attrs: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if not isinstance(attrs, dict):
        return out
    for key, value in attrs.items():
        if not isinstance(value, dict):  # text in a body that only looks like an SNS message
            out[key] = value
            continue
        kind = str(value.get("DataType") or value.get("Type") or "String")
        text: Any = value.get("StringValue", value.get("Value"))
        if kind.startswith("Number"):
            try:
                out[key] = int(text) if str(text).lstrip("-").isdigit() else float(text)
                continue
            except (TypeError, ValueError):
                pass
        out[key] = text
    return out


class _AWSBroker(Broker):
    service = ""

    def __init__(self, *, name: Optional[str] = None, region_name: Optional[str] = None, endpoint_url: Optional[str] = None, session_kwargs: Optional[dict[str, Any]] = None, stop_timeout: float = 30.0, **client_kwargs: Any):
        super().__init__(name=name, stop_timeout=stop_timeout)
        self.region_name = region_name
        self.endpoint_url = endpoint_url
        self.session_kwargs = dict(session_kwargs or {})
        self.client_kwargs = dict(client_kwargs)
        self._stack: Optional[AsyncExitStack] = None
        self.client: Any = None

    async def connect(self) -> None:
        if self._connected:
            return
        aioboto3 = _need("aioboto3", self.service, f"{type(self).__name__}")
        session = aioboto3.Session(**self.session_kwargs)
        stack = AsyncExitStack()
        kwargs = dict(self.client_kwargs)
        if self.region_name:
            kwargs["region_name"] = self.region_name
        if self.endpoint_url:
            kwargs["endpoint_url"] = self.endpoint_url
        self.client = await stack.enter_async_context(session.client(self.service, **kwargs))
        self._stack = stack
        self._connected = True

    async def close(self) -> None:
        self._connected = False
        stack, self._stack, self.client = self._stack, None, None
        if stack is not None:
            await stack.aclose()

    def _require(self) -> Any:
        if not self._connected or self.client is None:
            raise RuntimeError(f"{type(self).__name__} isn't connected: add it with app.add_broker() or call connect()")
        return self.client


class SQSBroker(_AWSBroker):
    """Amazon SQS queues. A target is a queue name or a full queue URL.

    A handler that finishes deletes the message; one that raises leaves it, so SQS hands it out again
    after the visibility timeout and moves it to the dead-letter queue set in the queue's redrive
    policy. Messages that came from an SNS topic are unwrapped, so handlers get what was published
    (``unwrap_sns=False`` turns that off). FIFO queues need ``message_group_id`` when publishing; after
    a failure the group's later messages wait for the failed one.

    While a batch is handled, the visibility timeout of its messages is renewed, so a second worker
    doesn't get one that is still waiting its turn. That needs the ``sqs:ChangeMessageVisibility``
    permission, and ``sqs:GetQueueAttributes`` unless ``visibility_timeout`` is set; without them it
    is logged and the queue's timeout applies to the batch as a whole.
    """

    kind = "sqs"
    service = "sqs"

    def __init__(self, *, name: Optional[str] = None, region_name: Optional[str] = None, endpoint_url: Optional[str] = None, wait_seconds: int = 20, batch_size: int = 10, visibility_timeout: Optional[int] = None, unwrap_sns: bool = True, session_kwargs: Optional[dict[str, Any]] = None, stop_timeout: float = 30.0, **client_kwargs: Any):
        super().__init__(name=name, region_name=region_name, endpoint_url=endpoint_url, session_kwargs=session_kwargs, stop_timeout=stop_timeout, **client_kwargs)
        self.wait_seconds = max(0, min(20, int(wait_seconds)))
        self.batch_size = max(1, min(10, int(batch_size)))
        self.visibility_timeout = visibility_timeout
        self.unwrap_sns = bool(unwrap_sns)
        self._urls: dict[str, str] = {}
        self._visibility: dict[str, tuple[Optional[int], float]] = {}  # queue url -> its timeout, when to ask again

    async def queue_url(self, target: str) -> str:
        if target.startswith(("https://", "http://")):
            return target
        url = self._urls.get(target)
        if url is None:
            response = await self._require().get_queue_url(QueueName=target)
            url = str(response["QueueUrl"])
            self._urls[target] = url
        return url

    async def publish(self, target: str, message: Any, *, headers: Optional[dict[str, Any]] = None, content_type: Optional[str] = None, delay_seconds: Optional[int] = None, message_group_id: Optional[str] = None, deduplication_id: Optional[str] = None, **options: Any) -> Any:
        client = self._require()
        body, ctype = encode_payload(message, content_type)
        kwargs: dict[str, Any] = {"QueueUrl": await self.queue_url(target), "MessageBody": _text_body(body, "SQS"), "MessageAttributes": _attributes(headers, ctype), **options}
        if delay_seconds is not None:
            kwargs["DelaySeconds"] = int(delay_seconds)
        if message_group_id is not None:
            kwargs["MessageGroupId"] = message_group_id
        if deduplication_id is not None:
            kwargs["MessageDeduplicationId"] = deduplication_id
        result = await client.send_message(**kwargs)
        self.published += 1
        return result

    def _message(self, sub: Subscription, raw: dict[str, Any]) -> BrokerMessage:
        body = str(raw.get("Body") or "")
        headers = _from_attributes(raw.get("MessageAttributes"))
        if self.unwrap_sns and sub.options.get("unwrap_sns", True):
            try:
                envelope = json.loads(body)
            except (ValueError, RecursionError):
                envelope = None
            if isinstance(envelope, dict) and envelope.get("Type") == "Notification" and "Message" in envelope and "TopicArn" in envelope:
                body = str(envelope["Message"])
                headers = {**headers, **_from_attributes(envelope.get("MessageAttributes")), "sns-topic-arn": envelope.get("TopicArn")}
        content_type = headers.pop("content-type", None)
        attrs = raw.get("Attributes") or {}
        count = attrs.get("ApproximateReceiveCount")
        return BrokerMessage(
            body=body.encode("utf-8"),
            source=sub.source,
            content_type=str(content_type) if content_type else None,
            headers=headers,
            id=raw.get("MessageId"),
            delivery_count=int(count) if count is not None else None,
            raw=raw,
        )

    async def _consume(self, sub: Subscription, worker: int) -> None:
        client = self._require()
        url = await self.queue_url(sub.source)
        fifo = url.endswith(".fifo")
        kwargs: dict[str, Any] = {
            "QueueUrl": url,
            "MaxNumberOfMessages": self.batch_size,
            "WaitTimeSeconds": self.wait_seconds,
            "MessageAttributeNames": ["All"],
            "AttributeNames": ["ApproximateReceiveCount", "MessageGroupId"] if fifo else ["ApproximateReceiveCount"],
        }
        visibility = sub.options.get("visibility_timeout", self.visibility_timeout)
        if visibility is not None:
            kwargs["VisibilityTimeout"] = int(visibility)
        else:
            visibility = await self._queue_visibility(client, url)
        response = await client.receive_message(**kwargs)
        batch = list(response.get("Messages") or [])
        if not batch:
            return
        with self._holding():
            held = [raw["ReceiptHandle"] for raw in batch]  # not settled yet
            keeper = asyncio.ensure_future(self._keep_hidden(client, url, held, int(visibility or 0)))
            failed_groups: set[Any] = set()
            try:
                for raw in batch:
                    handle = raw["ReceiptHandle"]
                    if not self._consuming:
                        await self._hand_back(client, url, held)
                        return
                    group = (raw.get("Attributes") or {}).get("MessageGroupId")
                    if fifo and group in failed_groups:
                        continue
                    done = await self._handle_raw(sub, raw)
                    held.remove(handle)
                    if done:
                        await client.delete_message(QueueUrl=url, ReceiptHandle=handle)
                    elif fifo:
                        # Later messages of the group must wait for this one. All of them come back together.
                        failed_groups.add(group)
                        held[:] = [r["ReceiptHandle"] for r in batch if r["ReceiptHandle"] in held and (r.get("Attributes") or {}).get("MessageGroupId") != group]
            finally:
                keeper.cancel()

    async def _handle_raw(self, sub: Subscription, raw: dict[str, Any]) -> bool:
        try:
            message = self._message(sub, raw)
        except Exception as exc:  # one message that can't be read fails alone
            self.received += 1
            self._failed(sub, exc, raw.get("MessageId"))
            return False
        return await self._handle(sub, message)

    async def _queue_visibility(self, client: Any, url: str) -> Optional[int]:
        """The queue's own visibility timeout, or None when it can't be read."""
        known, ask_again = self._visibility.get(url, (None, 0.0))
        if time.monotonic() < ask_again:
            return known
        try:
            answer = await client.get_queue_attributes(QueueUrl=url, AttributeNames=["VisibilityTimeout"])
            known = int(answer["Attributes"]["VisibilityTimeout"])
        except Exception as exc:
            known = None
            log_event("broker.visibility_unknown", level=30, broker=self.name, backend=self.kind, source=url, error_kind=type(exc).__name__, error_message=str(exc))
        self._visibility[url] = (known, time.monotonic() + (300.0 if known is not None else 3600.0))
        return known

    async def _keep_hidden(self, client: Any, url: str, held: list[str], visibility: int) -> None:
        """Renew the visibility timeout of every message in ``held`` until they are settled."""
        while visibility > 0:
            await asyncio.sleep(visibility / 3.0)
            entries = [{"Id": str(i), "ReceiptHandle": handle, "VisibilityTimeout": visibility} for i, handle in enumerate(held)]
            if not entries:
                return
            try:
                await client.change_message_visibility_batch(QueueUrl=url, Entries=entries)
            except Exception as exc:
                log_event("broker.extend_failed", level=30, broker=self.name, backend=self.kind, source=url, error_kind=type(exc).__name__, error_message=str(exc))
                return

    async def _hand_back(self, client: Any, url: str, handles: list[str]) -> None:
        """Let other workers have messages this one took but won't get to."""
        try:
            await client.change_message_visibility_batch(QueueUrl=url, Entries=[{"Id": str(i), "ReceiptHandle": handle, "VisibilityTimeout": 0} for i, handle in enumerate(handles)])
        except Exception:
            pass  # they come back by themselves after the visibility timeout


class SNSBroker(_AWSBroker):
    """Amazon SNS topics, for publishing. A target is a topic ARN, or a name when ``topic_arn_prefix`` is set
    (for example ``"arn:aws:sns:us-east-1:123456789012:"``).

    SNS pushes to subscribers instead of being read from, so to handle its messages in Cheema,
    subscribe an SQS queue to the topic and use ``SQSBroker``, which unwraps SNS messages.
    """

    kind = "sns"
    service = "sns"

    def __init__(self, *, name: Optional[str] = None, region_name: Optional[str] = None, endpoint_url: Optional[str] = None, topic_arn_prefix: Optional[str] = None, session_kwargs: Optional[dict[str, Any]] = None, **client_kwargs: Any):
        super().__init__(name=name, region_name=region_name, endpoint_url=endpoint_url, session_kwargs=session_kwargs, **client_kwargs)
        self.topic_arn_prefix = topic_arn_prefix

    def subscriber(self, source: str, *, concurrency: int = 1, **options: Any):
        raise TypeError("SNS can't be read from directly: subscribe an SQS queue to the topic and use SQSBroker.subscriber()")

    def topic_arn(self, target: str) -> str:
        if target.startswith("arn:"):
            return target
        if not self.topic_arn_prefix:
            raise ValueError("pass a topic ARN, or set topic_arn_prefix to publish by topic name")
        return f"{self.topic_arn_prefix}{target}"

    async def publish(self, target: str, message: Any, *, headers: Optional[dict[str, Any]] = None, content_type: Optional[str] = None, subject: Optional[str] = None, message_group_id: Optional[str] = None, deduplication_id: Optional[str] = None, **options: Any) -> Any:
        client = self._require()
        body, ctype = encode_payload(message, content_type)
        kwargs: dict[str, Any] = {"TopicArn": self.topic_arn(target), "Message": _text_body(body, "SNS"), "MessageAttributes": _attributes(headers, ctype), **options}
        if subject is not None:
            kwargs["Subject"] = subject
        if message_group_id is not None:
            kwargs["MessageGroupId"] = message_group_id
        if deduplication_id is not None:
            kwargs["MessageDeduplicationId"] = deduplication_id
        result = await client.publish(**kwargs)
        self.published += 1
        return result

    async def _consume(self, sub: Subscription, worker: int) -> None:  # pragma: no cover - SNS has no subscribers here
        raise TypeError("SNSBroker has no subscribers")


def _text_body(body: bytes, service: str) -> str:
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"{service} messages are text: base64-encode binary payloads (images, protobuf, gzip) before publishing") from None
