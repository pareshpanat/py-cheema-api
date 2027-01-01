"""Brokers: stopping without cutting handlers off, queues that don't exist yet, SQS batches and Azure senders."""
import asyncio
import json
import logging
import os
import sys
import time
import uuid

import pytest

from cheema import (
    AzureServiceBusBroker,
    Broadcast,
    Broker,
    BrokerMessage,
    Cheema,
    JobQueue,
    RabbitMQBroker,
    SQSBroker,
)
from tests.test_brokers import (
    FakeAWS,
    FakeRabbit,
    MemoryBroker,
    fake_aio_pika,
    fake_aioboto3,
    fake_azure,
    wait_for,
)

RABBIT = os.environ.get("CHEEMA_TEST_RABBITMQ", "amqp://guest:guest@127.0.0.1:5673/")


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 20))


def events(caplog):
    return [getattr(r, "event", "") for r in caplog.records]


# --- shared --------------------------------------------------------------------------------------


def test_a_cancelled_error_from_inside_a_handler_hands_the_message_back():
    async def scenario():
        broker, seen = MemoryBroker(), []

        @broker.subscriber("q")
        async def handle(data):
            if data == "bad":
                task = asyncio.ensure_future(asyncio.sleep(10))
                await asyncio.sleep(0)
                task.cancel()
                await task
            seen.append(data)

        async with broker:
            await broker.start()
            await broker.publish("q", "bad")
            await broker.publish("q", "good")
            await wait_for(lambda: seen)
        return seen, broker.failed

    assert run(scenario()) == (["good"], 1)


class LoopingBroker(Broker):
    """An app's own broker: it never leaves ``_consume`` and acknowledges after the handler."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.queue, self.acked = asyncio.Queue(), []

    async def _consume(self, sub, worker):
        while True:
            body = await self.queue.get()
            if await self._handle(sub, BrokerMessage(body=body, source=sub.source, content_type="text/plain")):
                await asyncio.sleep(0.02)
                self.acked.append(body)


def test_stopping_lets_running_handlers_finish_and_acknowledge():
    async def scenario():
        broker, done = LoopingBroker(), []
        started = asyncio.Event()

        @broker.subscriber("q", concurrency=3)
        async def handle(data):
            started.set()
            await asyncio.sleep(0.1)
            done.append(data)

        await broker.start()
        broker.queue.put_nowait(b"one")
        await started.wait()
        stopping = asyncio.ensure_future(broker.stop())
        await asyncio.sleep(0.11)
        broker.queue.put_nowait(b"late")  # no new message is started on
        began = time.perf_counter()
        await stopping
        idle = time.perf_counter()
        await broker.start()
        await asyncio.sleep(0)
        await broker.stop()
        return done, broker.acked, broker.received, time.perf_counter() - idle < 0.5, idle - began < 3

    assert run(scenario()) == (["one"], [b"one"], 1, True, True)


def test_stop_timeout_cuts_a_handler_that_takes_too_long():
    async def scenario():
        broker = LoopingBroker(stop_timeout=0.05)
        started, ended = asyncio.Event(), []

        @broker.subscriber("q")
        async def handle(data):
            started.set()
            try:
                await asyncio.sleep(10)
            finally:
                ended.append(1)

        await broker.start()
        broker.queue.put_nowait(b"x")
        await started.wait()
        began = time.perf_counter()
        await broker.stop()
        return time.perf_counter() - began < 1, ended, broker.acked

    assert run(scenario()) == (True, [1], [])
    assert RabbitMQBroker().stop_timeout == SQSBroker().stop_timeout == 30.0
    assert SQSBroker(stop_timeout=5).stop_timeout == AzureServiceBusBroker("c", stop_timeout=5).stop_timeout == 5.0


def test_a_handler_can_stop_its_own_broker():
    async def scenario():
        broker, stopped = MemoryBroker(), asyncio.Event()

        @broker.subscriber("q")
        async def handle(data):
            await broker.stop()
            stopped.set()

        async with broker:
            await broker.start()
            await broker.publish("q", 1)
            await asyncio.wait_for(stopped.wait(), 2)

    run(scenario())


def test_a_second_queue_broker_or_broadcast_with_the_same_name_gives_a_warning(recwarn):
    app = Cheema()
    queue = app.add_job_queue(JobQueue())
    app.add_job_queue(queue, workers=False)  # the same one again is fine
    app.add_job_queue(JobQueue(name="mail"))
    broker = app.add_broker(MemoryBroker())
    app.add_broker(broker)
    app.add_broadcast(Broadcast())
    assert [w for w in recwarn if "already added" in str(w.message)] == []
    with pytest.warns(UserWarning, match="job queue named 'jobs' was already added"):
        app.add_job_queue(JobQueue())
    with pytest.warns(UserWarning, match="broker named 'memory' was already added"):
        second = app.add_broker(MemoryBroker())
    with pytest.warns(UserWarning, match="broadcast named 'main' was already added"):
        app.add_broadcast(Broadcast())
    assert app.brokers["memory"] is second  # the later one still wins


# --- RabbitMQ ------------------------------------------------------------------------------------


def with_rabbit(scenario):
    """Run ``scenario(broker, prefix)`` with a connected broker, or skip without a server."""
    pytest.importorskip("aio_pika")

    async def main():
        admin = RabbitMQBroker(RABBIT)
        try:
            await asyncio.wait_for(admin.connect(), 2)
        except Exception as exc:
            return f"no RabbitMQ at {RABBIT.rsplit('@')[-1]}: {type(exc).__name__}"
        prefix = "cheema-test-" + uuid.uuid4().hex[:8]
        channel = await admin._connection.channel()
        try:
            await asyncio.wait_for(scenario(channel, prefix), 20)
        finally:
            channel = await admin._connection.channel()
            for name in ("q", "bound"):
                await channel.queue_delete(f"{prefix}.{name}")
            await channel.exchange_delete(f"{prefix}.events")
            await admin.close()

    skip = asyncio.run(main())
    if skip:
        pytest.skip(skip)


def _rabbit(prefix, got, **options):
    broker = RabbitMQBroker(RABBIT)

    @broker.subscriber(f"{prefix}.q", **options)
    async def plain(data):
        got.append(data)

    @broker.subscriber(f"{prefix}.bound", exchange=f"{prefix}.events", routing_key="order.*")
    async def bound(data):
        got.append(data)

    return broker


def test_messages_sent_before_the_first_worker_starts_wait_for_it(caplog):
    async def scenario(admin, prefix):
        api, got = Cheema(), []
        sender = api.add_broker(_rabbit(prefix, []), consume=False)
        await api._run_startup()
        await sender.publish(f"{prefix}.q", "a")
        await sender.publish("order.new", "b", exchange=f"{prefix}.events")
        await admin.queue_delete(f"{prefix}.q")
        await asyncio.gather(*(sender.publish(f"{prefix}.q", i) for i in range(5)))  # declared again and sent
        await sender.publish(f"{prefix}.nobody", "x")
        await api._run_shutdown()
        worker = _rabbit(prefix, got)
        await worker.start()
        await worker.publish("order.paid", "c", exchange=f"{prefix}.events")
        await wait_for(lambda: len(got) == 7)
        await worker.stop()
        await worker.close()
        assert sorted(map(str, got)) == ["0", "1", "2", "3", "4", "b", "c"]

    with caplog.at_level(logging.WARNING, logger="cheema.events"):
        with_rabbit(scenario)
    assert events(caplog) == ["broker.unroutable"]


def test_a_refused_declaration_does_not_stop_a_publisher(caplog):
    async def scenario(admin, prefix):
        await admin.declare_queue(f"{prefix}.q", durable=True)
        broker = _rabbit(prefix, [], arguments={"x-max-length": 5})  # not how the queue was made
        await broker.connect()
        await broker.publish(f"{prefix}.q", "a")
        await broker.close()
        assert (await admin.declare_queue(f"{prefix}.q", durable=True)).declaration_result.message_count == 1

    with caplog.at_level(logging.WARNING, logger="cheema.events"):
        with_rabbit(scenario)
    assert events(caplog) == ["broker.declare_failed"]


def test_rabbitmq_handlers_finish_and_acknowledge_at_stop():
    async def scenario(admin, prefix):
        broker, done = RabbitMQBroker(RABBIT), []
        started = asyncio.Event()

        @broker.subscriber(f"{prefix}.q")
        async def handle(data):
            started.set()
            await asyncio.sleep(0.1)
            done.append(data)

        await broker.start()
        await broker.publish(f"{prefix}.q", 1)
        await broker.publish(f"{prefix}.q", 2)
        await started.wait()
        await broker.stop()
        await broker.close()
        assert done == [1]
        assert (await admin.declare_queue(f"{prefix}.q", durable=True)).declaration_result.message_count == 1

    with_rabbit(scenario)


def test_rabbitmq_declares_a_subscribers_queue_when_it_connects(monkeypatch):
    server = FakeRabbit()
    monkeypatch.setitem(sys.modules, "aio_pika", fake_aio_pika(server))

    async def scenario():
        for durable in (True, False):
            broker = RabbitMQBroker(durable=durable)
            broker.subscriber(f"orders-{durable}")(lambda data: None)
            async with broker:
                assert (f"orders-{durable}" in server.queues) is durable

    run(scenario())


# --- SQS -----------------------------------------------------------------------------------------


def sqs(monkeypatch, *, attributes=True, refuse=False):
    """The stand-in for SQS with visibility timeouts that can be read and changed."""
    aws, calls = FakeAWS(), []
    module = fake_aioboto3(aws, calls)
    monkeypatch.setitem(sys.modules, "aioboto3", module)
    make = module.Session.client

    def client(self, service, **kwargs):
        context = make(self, service, **kwargs)

        async def get_queue_attributes(QueueUrl, AttributeNames):
            calls.append(("get_queue_attributes", AttributeNames))
            if not attributes:
                raise PermissionError("sqs:GetQueueAttributes")
            return {"Attributes": {"VisibilityTimeout": "1"}}

        async def change_message_visibility_batch(QueueUrl, Entries):
            calls.append(("change", [(e["ReceiptHandle"], e["VisibilityTimeout"]) for e in Entries]))
            if refuse:
                raise PermissionError("sqs:ChangeMessageVisibility")

        context.client.get_queue_attributes = get_queue_attributes
        context.client.change_message_visibility_batch = change_message_visibility_batch
        return context

    module.Session.client = client
    return aws, calls


@pytest.mark.parametrize("attributes,refuse", [(True, False), (True, True), (False, False)])
def test_sqs_keeps_waiting_messages_hidden(monkeypatch, caplog, attributes, refuse):
    aws, calls = sqs(monkeypatch, attributes=attributes, refuse=refuse)

    async def scenario():
        broker, seen = SQSBroker(wait_seconds=0), []

        @broker.subscriber("q")
        async def handle(data):
            seen.append(data)
            await asyncio.sleep(0.25)

        async with broker:
            for i in range(3):
                await broker.publish("q", i)
            await broker.start()
            await wait_for(lambda: len(seen) == 3 and not aws.inflight)
        return seen

    with caplog.at_level(logging.WARNING, logger="cheema.events"):
        assert run(scenario()) == [0, 1, 2]
    changes = [c[1] for c in calls if c[0] == "change"]
    assert sum(1 for c in calls if c[0] == "get_queue_attributes") == 1
    if not attributes:
        assert changes == [] and events(caplog) == ["broker.visibility_unknown"]
    elif refuse:
        assert len(changes) == 1 and events(caplog) == ["broker.extend_failed"]
    else:  # renewed after a third of the timeout: the one in hand and the one that waits, not the one done
        assert changes == [[("rh-2-1", 1), ("rh-3-1", 1)], [("rh-3-1", 1)]] and events(caplog) == []


def test_one_odd_sqs_message_fails_alone(monkeypatch):
    aws, calls = sqs(monkeypatch)
    envelope = {"Type": "Notification", "TopicArn": "arn", "Message": "hi"}
    bodies = [json.dumps({**envelope, "MessageAttributes": {"a": "b"}}), json.dumps({**envelope, "MessageAttributes": [1]}), "[" * 100_000]

    async def scenario():
        broker, seen = SQSBroker(wait_seconds=0), []

        @broker.subscriber("q")
        async def handle(message: BrokerMessage):
            seen.append((message.text()[:5], message.headers.get("a")))

        aws.queues[aws.url("q")] = [{"MessageId": str(i), "Body": b, "MessageAttributes": {}, "count": 0} for i, b in enumerate(bodies)]
        aws.queues[aws.url("q")].insert(0, {"MessageId": "x", "Body": "odd", "MessageAttributes": {}, "count": 0})
        real = broker._message

        def message(sub, raw):
            if raw["MessageId"] == "x":
                raise TypeError("can't read this one")
            return real(sub, raw)

        broker._message = message
        async with broker:
            await broker.start()
            await wait_for(lambda: len(seen) == 3)
            await broker.publish("q", "good")
            await wait_for(lambda: len(seen) == 4)
        return seen, broker.failed, broker.received, list(aws.inflight)

    seen, failed, received, left = run(scenario())
    assert seen == [("hi", "b"), ("hi", None), ("[[[[[", None), ("good", None)]
    assert (failed, received, left) == (1, 5, ["rh-x-1"])  # left on the queue for its redrive policy


def test_sqs_fifo_groups_wait_for_a_failed_message(monkeypatch):
    aws, calls = sqs(monkeypatch)

    async def scenario():
        broker, seen = SQSBroker(wait_seconds=0), []

        @broker.subscriber("q.fifo")
        async def fifo(data):
            seen.append(data)
            if data == "a1":
                raise ValueError("no")

        @broker.subscriber("q")
        async def standard(data):
            seen.append(data)
            if data == "s1":
                raise ValueError("no")

        async with broker:
            receive = broker.client.receive_message

            async def with_groups(**kwargs):
                reply = await receive(**kwargs)
                assert ("MessageGroupId" in kwargs["AttributeNames"]) is kwargs["QueueUrl"].endswith(".fifo")
                for m in reply.get("Messages", []):
                    m["Attributes"]["MessageGroupId"] = m["Body"][0]
                return reply

            broker.client.receive_message = with_groups
            for name in ("a1", "b1", "a2", "b2"):
                await broker.publish("q.fifo", name, message_group_id=name[0])
            for name in ("s1", "s2"):
                await broker.publish("q", name)
            await broker.start()
            await wait_for(lambda: len(seen) >= 5)
            await asyncio.sleep(0.02)
        return seen

    seen = run(scenario())
    assert [s for s in seen if s[0] != "s"] == ["a1", "b1", "b2"]
    assert [s for s in seen if s[0] == "s"] == ["s1", "s2"]  # a standard queue has no order to keep


def test_sqs_gives_back_what_it_will_not_get_to(monkeypatch):
    aws, calls = sqs(monkeypatch)

    async def scenario():
        broker, seen, started = SQSBroker(wait_seconds=0), [], asyncio.Event()

        @broker.subscriber("q")
        async def handle(data):
            started.set()
            await asyncio.sleep(0.05)
            seen.append(data)

        async with broker:
            for i in range(3):
                await broker.publish("q", i)
            await broker.start()
            await started.wait()
            await broker.stop()
            return seen, sorted(aws.inflight)

    assert run(scenario()) == ([0], ["rh-2-1", "rh-3-1"])
    assert [c[1] for c in calls if c[0] == "change"] == [[("rh-2-1", 0), ("rh-3-1", 0)]]


# --- Azure Service Bus ---------------------------------------------------------------------------


def test_azure_sends_one_at_a_time_per_sender_and_renews_locks(monkeypatch):
    settled, now, renewed = [], {"n": 0, "max": 0}, []
    fake_azure(monkeypatch, {}, settled)
    aio = sys.modules["azure.servicebus.aio"]
    make = aio.ServiceBusClient.get_queue_sender

    def sender(self, queue_name):
        s = make(self, queue_name)
        send = s.send_messages

        async def slow(msg):
            now["n"] += 1
            now["max"] = max(now["max"], now["n"])
            await asyncio.sleep(0.001)
            await send(msg)
            now["n"] -= 1

        s.send_messages = slow
        return s

    class AutoLockRenewer:
        def __init__(self, max_lock_renewal_duration):
            assert max_lock_renewal_duration == 3600

        def register(self, receiver, message):
            renewed.append(message.message_id)
            if message.message_id == "0":
                raise ValueError("can't renew this one")

        async def close(self):
            renewed.append("closed")

    aio.ServiceBusClient.get_queue_sender = sender
    aio.AutoLockRenewer = AutoLockRenewer

    async def scenario():
        broker, got = AzureServiceBusBroker("c", max_wait_time=0.01), []
        broker.subscriber("q")(lambda data: got.append(data))
        async with broker:
            await asyncio.gather(*(broker.publish("q", i, message_id=str(i)) for i in range(5)))
            await broker.start()
            await wait_for(lambda: len(got) == 5)
        return got

    assert run(scenario()) == [0, 1, 2, 3, 4] and now["max"] == 1
    assert renewed == ["0", "1", "2", "3", "4", "closed"]
    assert [s for s in settled if s[0] == "complete"] == [("complete", str(i)) for i in range(5)]
