"""Amazon SQS and SNS with aioboto3 (``pip install 'py-cheema-api[sqs]'`` or ``[sns]``)."""
from __future__ import annotations

import json
from contextlib import AsyncExitStack
from typing import Any, Optional

from ..databases.extras import _need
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


def _from_attributes(attrs: Optional[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in (attrs or {}).items():
        kind = str(value.get("DataType") or value.get("Type") or "String")
        text = value.get("StringValue", value.get("Value"))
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

    def __init__(self, *, name: Optional[str] = None, region_name: Optional[str] = None, endpoint_url: Optional[str] = None, session_kwargs: Optional[dict[str, Any]] = None, **client_kwargs: Any):
        super().__init__(name=name)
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
    (``unwrap_sns=False`` turns that off). FIFO queues need ``message_group_id`` when publishing.
    """

    kind = "sqs"
    service = "sqs"

    def __init__(self, *, name: Optional[str] = None, region_name: Optional[str] = None, endpoint_url: Optional[str] = None, wait_seconds: int = 20, batch_size: int = 10, visibility_timeout: Optional[int] = None, unwrap_sns: bool = True, session_kwargs: Optional[dict[str, Any]] = None, **client_kwargs: Any):
        super().__init__(name=name, region_name=region_name, endpoint_url=endpoint_url, session_kwargs=session_kwargs, **client_kwargs)
        self.wait_seconds = max(0, min(20, int(wait_seconds)))
        self.batch_size = max(1, min(10, int(batch_size)))
        self.visibility_timeout = visibility_timeout
        self.unwrap_sns = bool(unwrap_sns)
        self._urls: dict[str, str] = {}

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
            except ValueError:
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
        kwargs: dict[str, Any] = {
            "QueueUrl": url,
            "MaxNumberOfMessages": self.batch_size,
            "WaitTimeSeconds": self.wait_seconds,
            "MessageAttributeNames": ["All"],
            "AttributeNames": ["ApproximateReceiveCount"],
        }
        visibility = sub.options.get("visibility_timeout", self.visibility_timeout)
        if visibility is not None:
            kwargs["VisibilityTimeout"] = int(visibility)
        response = await client.receive_message(**kwargs)
        for raw in response.get("Messages") or []:
            if await self._handle(sub, self._message(sub, raw)):
                await client.delete_message(QueueUrl=url, ReceiptHandle=raw["ReceiptHandle"])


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
