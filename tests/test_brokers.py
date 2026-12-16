"""Message brokers: RabbitMQ, Amazon SQS and SNS, and Azure Service Bus.

Each broker runs against a small stand-in for its driver (aio-pika, aioboto3, azure-servicebus)
that keeps queues in memory, so publish, consume, acknowledge and redelivery run for real.
"""
import asyncio
import json
import sys
import types

import pytest

from cheema import (
    AzureServiceBusBroker,
    Broker,
    BrokerMessage,
    Cheema,
    CloudEvent,
    RabbitMQBroker,
    SNSBroker,
    SQSBroker,
    TestClient,
    cli,
)
from cheema.brokers import encode_payload


def run(coro):
    return asyncio.run(coro)


async def wait_for(check, timeout=2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not check():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("timed out")
        await asyncio.sleep(0.01)


# --- shared --------------------------------------------------------------------------------


def test_encode_payload_and_message_data():
    assert encode_payload({"a": 1}) == (b'{"a":1}', "application/json")
    assert encode_payload("hi") == (b"hi", "text/plain; charset=utf-8")
    assert encode_payload(b"\x00") == (b"\x00", "application/octet-stream")
    body, ctype = encode_payload(CloudEvent(type="t", source="s", data={"x": 1}))
    assert ctype == "application/cloudevents+json" and json.loads(body)["data"] == {"x": 1}
    assert BrokerMessage(body=b'{"a":1}', source="q", content_type="application/json").data == {"a": 1}
    assert BrokerMessage(body=b"hi", source="q", content_type="text/plain").data == "hi"
    assert BrokerMessage(body=b"\x00", source="q", content_type="application/octet-stream").data == b"\x00"
    assert BrokerMessage(body=b"plain", source="q").data == "plain"
    with pytest.raises(ValueError):  # labelled JSON but isn't: the handler fails and the broker hands it back
        BrokerMessage(body=b"not json", source="q", content_type="application/json").data


def test_missing_driver_gives_install_hint(monkeypatch):
    monkeypatch.setitem(sys.modules, "aio_pika", None)
    with pytest.raises(RuntimeError, match=r"py-cheema-api\[rabbitmq\]"):
        run(RabbitMQBroker().connect())
    with pytest.raises(RuntimeError, match="isn't connected"):
        run(RabbitMQBroker().publish("q", "x"))
    with pytest.raises(ValueError):
        AzureServiceBusBroker()


# --- RabbitMQ ------------------------------------------------------------------------------


class FakeRabbit:
    def __init__(self):
        self.queues = {}
        self.bindings = []  # (exchange, routing_key, queue)
        self.dead = []

    def queue(self, name):
        return self.queues.setdefault(name, asyncio.Queue())

    def route(self, exchange, routing_key, message):
        if not exchange:
            self.queue(routing_key).put_nowait(message)
            return
        for ex, key, queue in self.bindings:
            if ex == exchange and key == routing_key:
                self.queue(queue).put_nowait(message)


def fake_aio_pika(server):
    mod = types.ModuleType("aio_pika")

    class DeliveryMode:
        PERSISTENT = 2
        NOT_PERSISTENT = 1

    class ExchangeType:
        TOPIC = "topic"
        DIRECT = "direct"
        FANOUT = "fanout"

    class Message:
        def __init__(self, body, *, content_type=None, headers=None, message_id=None, delivery_mode=None, **kw):
            self.body, self.content_type, self.headers, self.message_id, self.delivery_mode = body, content_type, headers, message_id, delivery_mode
            self.redelivered = False

    class Incoming:
        def __init__(self, msg, queue_name):
            self.body, self.content_type, self.headers, self.message_id = msg.body, msg.content_type, msg.headers, msg.message_id
            self.redelivered = msg.redelivered
            self._msg, self._queue = msg, queue_name
            self.state = None

        async def ack(self):
            self.state = "ack"

        async def reject(self, requeue=False):
            self.state = "reject"
            if requeue:
                self._msg.redelivered = True
                server.queue(self._queue).put_nowait(self._msg)
            else:
                server.dead.append(self._msg)

    class Exchange:
        def __init__(self, name):
            self.name = name

        async def publish(self, msg, routing_key):
            server.route(self.name, routing_key, msg)

    class Queue:
        def __init__(self, name):
            self.name = name

        async def bind(self, exchange, routing_key):
            server.bindings.append((exchange.name, routing_key, self.name))

        def iterator(self):
            queue = server.queue(self.name)
            name = self.name

            class It:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *exc):
                    return False

                def __aiter__(self):
                    return self

                async def __anext__(self):
                    return Incoming(await queue.get(), name)

            return It()

    class Channel:
        default_exchange = Exchange("")

        async def set_qos(self, prefetch_count):
            self.prefetch = prefetch_count

        async def declare_queue(self, name, durable=True, arguments=None):
            server.queue(name)
            return Queue(name)

        async def declare_exchange(self, name, exchange_type, durable=True):
            return Exchange(name)

        async def close(self):
            pass

    class Connection:
        closed = False

        async def channel(self):
            return Channel()

        async def close(self):
            Connection.closed = True

    async def connect_robust(url, **kw):
        mod.url = url
        return Connection()

    mod.DeliveryMode, mod.ExchangeType, mod.Message, mod.connect_robust, mod.Connection = DeliveryMode, ExchangeType, Message, connect_robust, Connection
    return mod


def test_rabbitmq_publish_consume_ack_and_dead_letter(monkeypatch):
    server = FakeRabbit()
    monkeypatch.setitem(sys.modules, "aio_pika", fake_aio_pika(server))
    broker = RabbitMQBroker("amqp://u:p@rabbit/")
    got, events = [], []

    @broker.subscriber("orders", concurrency=2)
    async def on_order(data):
        if data == "bad":
            raise ValueError("bad order")
        got.append(data)

    @broker.subscriber("audit", exchange="events", routing_key=["order.paid", "order.refunded"])
    async def on_event(message: BrokerMessage):
        events.append((message.data, message.headers))

    async def scenario():
        async with broker:
            await broker.start()
            await wait_for(lambda: len(server.bindings) == 2)  # an unbound exchange drops messages, as in RabbitMQ
            await broker.publish("orders", {"id": 1})
            await broker.publish("orders", "bad")
            await broker.publish("order.paid", "p", exchange="events", headers={"tenant": "a"})
            await broker.publish("order.other", "ignored", exchange="events")
            await wait_for(lambda: got and events and broker.failed)
        assert not broker.connected

    run(scenario())
    assert got == [{"id": 1}] and events == [("p", {"tenant": "a"})]
    assert len(server.dead) == 1 and server.dead[0].body == b"bad"
    info = broker.info()
    assert info["published"] == 4 and info["handled"] == 2 and info["failed"] == 1


def test_rabbitmq_requeue_redelivers(monkeypatch):
    server = FakeRabbit()
    monkeypatch.setitem(sys.modules, "aio_pika", fake_aio_pika(server))
    broker = RabbitMQBroker()
    counts = []

    @broker.subscriber("jobs", requeue=True)
    async def handle(message: BrokerMessage):
        counts.append(message.delivery_count)
        if message.delivery_count == 1:
            raise RuntimeError("first try fails")

    async def scenario():
        async with broker:
            await broker.start()
            await broker.publish("jobs", "x")
            await wait_for(lambda: len(counts) == 2)

    run(scenario())
    assert counts == [1, 2]


# --- AWS ------------------------------------------------------------------------------------


class FakeAWS:
    def __init__(self):
        self.queues = {}  # url -> list of messages
        self.topics = {}  # arn -> [queue urls]
        self.inflight = {}
        self.seq = 0

    def url(self, name):
        return f"https://sqs.local/000/{name}"


def fake_aioboto3(aws, calls):
    mod = types.ModuleType("aioboto3")

    class SQSClient:
        async def get_queue_url(self, QueueName):
            calls.append(("get_queue_url", QueueName))
            return {"QueueUrl": aws.url(QueueName)}

        async def send_message(self, QueueUrl, MessageBody, MessageAttributes=None, **kw):
            calls.append(("send_message", kw))
            aws.seq += 1
            aws.queues.setdefault(QueueUrl, []).append({"MessageId": str(aws.seq), "Body": MessageBody, "MessageAttributes": MessageAttributes or {}, "count": 0})
            return {"MessageId": str(aws.seq)}

        async def receive_message(self, QueueUrl, MaxNumberOfMessages, WaitTimeSeconds, **kw):
            pending = aws.queues.get(QueueUrl, [])
            if not pending:
                await asyncio.sleep(0.01)
                return {}
            batch, aws.queues[QueueUrl] = pending[:MaxNumberOfMessages], pending[MaxNumberOfMessages:]
            out = []
            for m in batch:
                m["count"] += 1
                handle = f"rh-{m['MessageId']}-{m['count']}"
                aws.inflight[handle] = (QueueUrl, m)
                out.append({"MessageId": m["MessageId"], "Body": m["Body"], "MessageAttributes": m["MessageAttributes"], "ReceiptHandle": handle, "Attributes": {"ApproximateReceiveCount": str(m["count"])}})
            return {"Messages": out}

        async def delete_message(self, QueueUrl, ReceiptHandle):
            aws.inflight.pop(ReceiptHandle)

    class SNSClient:
        async def publish(self, TopicArn, Message, MessageAttributes=None, **kw):
            calls.append(("publish", TopicArn, kw))
            attrs = {k: {"Type": v["DataType"], "Value": v["StringValue"]} for k, v in (MessageAttributes or {}).items()}
            for url in aws.topics.get(TopicArn, []):
                envelope = {"Type": "Notification", "TopicArn": TopicArn, "Message": Message, "MessageAttributes": attrs}
                aws.seq += 1
                aws.queues.setdefault(url, []).append({"MessageId": str(aws.seq), "Body": json.dumps(envelope), "MessageAttributes": {}, "count": 0})
            return {"MessageId": "sns"}

    class Ctx:
        def __init__(self, client):
            self.client = client

        async def __aenter__(self):
            return self.client

        async def __aexit__(self, *exc):
            calls.append(("closed",))
            return False

    class Session:
        def __init__(self, **kw):
            calls.append(("session", kw))

        def client(self, service, **kw):
            calls.append(("client", service, kw))
            return Ctx(SQSClient() if service == "sqs" else SNSClient())

    mod.Session = Session
    return mod


def test_sqs_publish_consume_delete_and_retry(monkeypatch):
    aws, calls = FakeAWS(), []
    monkeypatch.setitem(sys.modules, "aioboto3", fake_aioboto3(aws, calls))
    broker = SQSBroker(region_name="us-east-1", endpoint_url="http://localstack:4566", wait_seconds=0)
    seen = []

    @broker.subscriber("orders")
    async def handle(message: BrokerMessage):
        seen.append((message.data, message.headers.get("tenant"), message.delivery_count))
        if message.delivery_count == 1 and message.data == {"id": 2}:
            raise RuntimeError("retry me")

    async def scenario():
        async with broker:
            await broker.start()
            await broker.publish("orders", {"id": 1}, headers={"tenant": "acme", "n": 3})
            await broker.publish("orders", {"id": 2}, delay_seconds=0)
            await wait_for(lambda: len(seen) == 2)
            # the failed message stays in flight; put it back as SQS would after the visibility timeout
            for handle, (url, msg) in list(aws.inflight.items()):
                aws.queues[url].append(aws.inflight.pop(handle)[1])
            await wait_for(lambda: len(seen) == 3)

    run(scenario())
    assert seen[0] == ({"id": 1}, "acme", 1)
    assert seen[2] == ({"id": 2}, None, 2)
    assert not aws.inflight
    assert ("client", "sqs", {"region_name": "us-east-1", "endpoint_url": "http://localstack:4566"}) in calls
    assert sum(1 for c in calls if c[0] == "get_queue_url") == 1
    assert ("closed",) in calls


def test_sns_publishes_and_sqs_unwraps(monkeypatch):
    aws, calls = FakeAWS(), []
    monkeypatch.setitem(sys.modules, "aioboto3", fake_aioboto3(aws, calls))
    arn = "arn:aws:sns:us-east-1:000:orders"
    aws.topics[arn] = [aws.url("billing")]
    sns = SNSBroker(topic_arn_prefix="arn:aws:sns:us-east-1:000:")
    sqs = SQSBroker(wait_seconds=0)
    seen = []

    @sqs.subscriber("billing")
    async def handle(message: BrokerMessage):
        seen.append((message.data, message.headers))

    with pytest.raises(TypeError):
        sns.subscriber("orders")

    async def scenario():
        async with sns, sqs:
            await sqs.start()
            await sns.publish("orders", {"total": 5}, headers={"tenant": "acme"}, subject="paid")
            await wait_for(lambda: seen)
        with pytest.raises(ValueError):
            SNSBroker().topic_arn("orders")

    run(scenario())
    data, headers = seen[0]
    assert data == {"total": 5}
    assert headers["tenant"] == "acme" and headers["sns-topic-arn"] == arn
    assert calls[[c[0] for c in calls].index("publish")][2]["Subject"] == "paid"


def test_sqs_rejects_too_many_attributes(monkeypatch):
    aws, calls = FakeAWS(), []
    monkeypatch.setitem(sys.modules, "aioboto3", fake_aioboto3(aws, calls))

    async def scenario():
        async with SQSBroker() as broker:
            with pytest.raises(ValueError):
                await broker.publish("q", "x", headers={f"h{i}": i for i in range(10)})
            with pytest.raises(ValueError, match="base64"):
                await broker.publish("q", b"\x89PNG\xff\xfe")
            await broker.publish("q", b"plain text bytes")

    run(scenario())


# --- Azure Service Bus -----------------------------------------------------------------------


def fake_azure(monkeypatch, entities, settled):
    azure = types.ModuleType("azure")
    sb = types.ModuleType("azure.servicebus")
    aio = types.ModuleType("azure.servicebus.aio")

    class ServiceBusMessage:
        def __init__(self, body, *, content_type=None, application_properties=None, message_id=None, subject=None, session_id=None, **kw):
            self.body, self.content_type, self.application_properties, self.message_id, self.subject = body, content_type, application_properties, message_id, subject
            self.delivery_count = 0

    class Sender:
        def __init__(self, name):
            self.name = name

        async def send_messages(self, msg):
            for target in entities.get(self.name, {"queue": [self.name]})["queue"]:
                entities.setdefault(target, {"queue": [target], "items": []}).setdefault("items", []).append(msg)

        async def close(self):
            settled.append(("sender_closed", self.name))

    class Receiver:
        def __init__(self, name):
            self.name = name

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def receive_messages(self, max_message_count, max_wait_time):
            items = entities.setdefault(self.name, {"queue": [self.name], "items": []}).setdefault("items", [])
            if not items:
                await asyncio.sleep(0.01)
                return []
            batch = items[:max_message_count]
            del items[:max_message_count]
            for m in batch:
                m.delivery_count += 1
            return batch

        async def complete_message(self, msg):
            settled.append(("complete", msg.message_id))

        async def abandon_message(self, msg):
            settled.append(("abandon", msg.message_id))
            entities[self.name]["items"].append(msg)

    class ServiceBusClient:
        def __init__(self, namespace=None, credential=None, **kw):
            self.namespace, self.credential = namespace, credential

        @classmethod
        def from_connection_string(cls, conn, **kw):
            client = cls()
            client.conn = conn
            return client

        def get_queue_sender(self, queue_name):
            return Sender(queue_name)

        def get_topic_sender(self, topic_name):
            return Sender(topic_name)

        def get_queue_receiver(self, queue_name):
            return Receiver(queue_name)

        def get_subscription_receiver(self, topic_name, subscription_name):
            return Receiver(f"{topic_name}/{subscription_name}")

        async def close(self):
            settled.append(("client_closed",))

    sb.ServiceBusMessage = ServiceBusMessage
    aio.ServiceBusClient = ServiceBusClient
    sb.aio = aio
    azure.servicebus = sb
    monkeypatch.setitem(sys.modules, "azure", azure)
    monkeypatch.setitem(sys.modules, "azure.servicebus", sb)
    monkeypatch.setitem(sys.modules, "azure.servicebus.aio", aio)


def test_azure_service_bus_queue_and_topic(monkeypatch):
    entities = {"events": {"queue": ["events/billing"]}}
    settled = []
    fake_azure(monkeypatch, entities, settled)
    broker = AzureServiceBusBroker("Endpoint=sb://x/;SharedAccessKeyName=k;SharedAccessKey=v", max_wait_time=0.01)
    got, topic_got = [], []

    @broker.subscriber("orders")
    async def on_order(message: BrokerMessage):
        got.append((message.data, message.headers, message.delivery_count))
        if message.delivery_count == 1 and message.data == "retry":
            raise RuntimeError("again")

    @broker.subscriber("events", subscription="billing")
    async def on_event(data):
        topic_got.append(data)

    async def scenario():
        async with broker:
            await broker.start()
            await broker.publish("orders", {"id": 1}, headers={"tenant": "acme"}, message_id="m1")
            await broker.publish("orders", "retry", message_id="m2")
            await broker.publish("events", {"kind": "paid"}, topic=True, message_id="m3")
            await wait_for(lambda: len(got) == 3 and topic_got)

    run(scenario())
    assert got[0] == ({"id": 1}, {"tenant": "acme"}, 1)
    assert got[2] == ("retry", {}, 2)
    assert topic_got == [{"kind": "paid"}]
    assert ("abandon", "m2") in settled and ("complete", "m2") in settled and ("complete", "m1") in settled
    assert ("client_closed",) in settled


def test_azure_needs_credentials_or_connection_string(monkeypatch):
    fake_azure(monkeypatch, {}, [])
    broker = AzureServiceBusBroker(namespace="ns.servicebus.windows.net", credential=object())
    run(broker.connect())
    assert broker.client.namespace == "ns.servicebus.windows.net"
    run(broker.close())


# --- app and worker wiring ------------------------------------------------------------------


class MemoryBroker(Broker):
    kind = "memory"

    def __init__(self, **kw):
        super().__init__(**kw)
        self.queues = {}

    async def connect(self):
        self._connected = True

    async def close(self):
        self._connected = False

    async def publish(self, target, message, *, headers=None, content_type=None, **options):
        body, ctype = encode_payload(message, content_type)
        self.queues.setdefault(target, asyncio.Queue()).put_nowait(BrokerMessage(body=body, source=target, content_type=ctype, headers=dict(headers or {})))
        self.published += 1

    async def _consume(self, sub, worker):
        message = await self.queues.setdefault(sub.source, asyncio.Queue()).get()
        await self._handle(sub, message)


def test_app_add_broker_consumes_after_startup_and_reports_status():
    app = Cheema()
    broker = app.add_broker(MemoryBroker(name="bus"))
    got = []

    @broker.subscriber("signups")
    async def welcome(data):
        got.append(data)

    app.add_status_route()

    @app.post("/signup")
    async def signup():
        await app.brokers["bus"].publish("signups", {"user": "ana"})
        return {"ok": True}

    @app.get("/wait")
    async def wait_for_message():
        for _ in range(200):
            if got:
                break
            await asyncio.sleep(0.01)
        return {"got": len(got)}

    with TestClient(app) as client:
        assert broker.connected and broker.info()["consuming"]
        client.post("/signup")
        assert client.get("/wait").json() == {"got": 1}
        status = client.get("/admin/status").json()
        assert status["brokers"]["bus"]["handled"] == 1
    assert got == [{"user": "ana"}]
    assert not broker.connected and not broker.info()["consuming"]


def test_app_add_broker_publish_only():
    app = Cheema()
    broker = app.add_broker(MemoryBroker(), consume=False)
    broker.subscriber("x")(lambda: None)
    with TestClient(app):
        assert broker.connected and not broker.info()["consuming"]


def test_worker_command_burst_and_errors(tmp_path, capsys):
    (tmp_path / "workapp.py").write_text(
        "from cheema import Cheema, JobQueue\n"
        "app = Cheema()\n"
        "queue = app.add_job_queue(JobQueue(name='mail'))\n"
        "done = []\n"
        "queue.register('send', lambda payload: done.append(payload))\n"
        "@app.on_event('startup')\n"
        "async def seed():\n"
        "    await queue.enqueue('send', 'a')\n"
        "    await queue.enqueue('send', 'b')\n"
    )
    (tmp_path / "empty.py").write_text("from cheema import Cheema\napp = Cheema()\n")
    assert cli.main(["worker", "workapp:app", "--app-dir", str(tmp_path), "--burst"]) == 0
    assert "ran 2 job(s)" in capsys.readouterr().err
    assert sys.modules["workapp"].done == ["a", "b"]
    assert cli.main(["worker", "empty:app", "--app-dir", str(tmp_path)]) == 1
    assert "no job queues, brokers or schedulers" in capsys.readouterr().err
    assert cli.main(["worker", "workapp:app", "--app-dir", str(tmp_path), "--queue", "nope"]) == 1
    assert cli.main(["worker", "workapp:app", "--app-dir", str(tmp_path), "--broker", "nope"]) == 1
    assert cli.main(["worker", "workapp:app", "--app-dir", str(tmp_path), "--concurrency", "0"]) == 1
    sys.modules.pop("workapp", None)
    sys.modules.pop("empty", None)
