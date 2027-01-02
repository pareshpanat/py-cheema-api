"""Events: cancelled listeners, CloudEvents from outside, and a Postgres broadcast that loses its connection."""
from __future__ import annotations

import asyncio
import os
import sys
import types
import uuid
from dataclasses import dataclass

import pytest

import cheema
from cheema import (
    Broadcast,
    Cheema,
    CloudEvent,
    CloudEventResponse,
    Depends,
    Event,
    EventBus,
    MemoryBroadcast,
    PostgresBroadcast,
    TestClient,
    read_cloud_event,
)
from cheema.brokers import encode_payload
from tests.test_events import FakePgConnection

PG = os.environ.get("CHEEMA_TEST_POSTGRES", "postgresql://test:test@127.0.0.1:5432/test")


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 20))


# --- event bus -----------------------------------------------------------------------------------


def test_a_cancelled_error_from_inside_a_listener_is_logged_and_counted():
    async def scenario():
        bus, seen = EventBus(), []

        @bus.on("x")
        async def bad(data):
            task = asyncio.ensure_future(asyncio.sleep(10))
            await asyncio.sleep(0)
            task.cancel()
            await task

        bus.on("x", lambda data: seen.append(data))
        await bus.emit("x", 1, wait=True)
        await bus.emit("x", 2)
        await bus.drain()

        @bus.on("slow")
        async def slow(data):
            await asyncio.sleep(10)

        waiting = asyncio.ensure_future(bus.emit("slow", wait=True))
        await asyncio.sleep(0.01)
        waiting.cancel()  # the caller's own cancellation still goes through
        with pytest.raises(asyncio.CancelledError):
            await waiting
        return sorted(seen), bus.failed

    assert run(scenario()) == ([1, 2], 2)


class Theirs:
    class Event:
        pass


def test_event_annotations_in_any_spelling():
    bus, got = EventBus(), {}

    @bus.on("x")
    def short(e: Event):
        got["short"] = type(e)

    @bus.on("x")
    def dotted(e: cheema.Event):
        got["dotted"] = type(e)

    @bus.on("x")
    def theirs(e: Theirs.Event):
        got["theirs"] = type(e)

    space = {"got": got}  # "cheema" has no value there, as when it is imported under TYPE_CHECKING
    exec("def hidden(e: 'cheema.events.Event'):\n    got['hidden'] = type(e)", space)
    bus.on("x", space["hidden"])
    run(bus.emit("x", {"id": 1}, wait=True))
    assert got == {"short": Event, "dotted": Event, "theirs": dict, "hidden": Event}


def test_broker_handlers_get_the_message_for_any_spelling():
    from cheema.brokers.base import _plan

    def dotted(m: cheema.BrokerMessage): ...

    def plain(m: dict): ...

    assert _plan(dotted) == (True, True) and _plan(plain) == (False, True)


# --- CloudEvents ---------------------------------------------------------------------------------


def _hooks():
    app = Cheema()

    @app.post("/hooks")
    async def hook(event: CloudEvent = Depends(read_cloud_event)):
        return {"id": event.id, "subject": event.subject, "type": event.type}

    @app.post("/echo")
    async def echo(event: CloudEvent = Depends(read_cloud_event)):
        return CloudEventResponse(event, mode="binary")

    return TestClient(app)


STRUCTURED = {"content-type": "application/cloudevents+json"}
BASE = {"specversion": "1.0", "id": "1", "source": "/s", "type": "t"}


def test_deeply_nested_json_is_a_400():
    deep = "[" * 200_000
    with _hooks() as client:
        assert client.post("/hooks", data=deep, headers=STRUCTURED).status_code == 400
        headers = {"ce-specversion": "1.0", "ce-id": "1", "ce-source": "/s", "ce-type": "t", "content-type": "application/json"}
        assert client.post("/hooks", data=deep, headers=headers).status_code == 400


@pytest.mark.parametrize("extra", [
    {"type": None}, {"id": [1]}, {"source": {"a": 1}}, {"subject": {"a": 1}}, {"time": ["x"]}, {"data_base64": None}, {"data_base64": 5},
    {"datacontenttype": 5}, {"datacontenttype": "text/plain\r\nx-evil: 1"}, {"datacontenttype": "text/\u043f"},
])
def test_attributes_of_the_wrong_kind_are_a_400(extra):
    with _hooks() as client:
        for path in ("/hooks", "/echo"):
            reply = client.post(path, json={**BASE, **extra}, headers=STRUCTURED)
            assert reply.status_code == 400, reply.text


def test_what_working_senders_send_is_still_taken():
    with _hooks() as client:
        numbers = client.post("/hooks", json={**BASE, "id": 17}, headers=STRUCTURED)
        assert numbers.status_code == 200 and numbers.json()["id"] == "17"
        unset = client.post("/hooks", json={**BASE, "subject": None, "time": None, "datacontenttype": None, "dataschema": None}, headers=STRUCTURED)
        assert unset.status_code == 200 and unset.json()["subject"] is None
        text = client.post("/echo", json={**BASE, "datacontenttype": "text/plain;\tcharset=utf-8", "data": "a"}, headers=STRUCTURED)
        assert text.status_code == 200 and text.text == "a"


@dataclass
class Item:
    id: int


def test_dataclasses_are_sent_as_objects():
    async def scenario():
        async with Broadcast() as broadcast, broadcast.subscribe("x") as sub:
            await broadcast.publish("x", Item(1))
            return (await sub.get(1)).json()

    assert run(scenario()) == {"id": 1}
    assert encode_payload([Item(2)]) == (b'[{"id":2}]', "application/json")
    assert CloudEvent(type="t", source="s", data=Item(3)).to_http("binary")[1] == b'{"id":3}'


def test_pydantic_models_are_sent_as_objects():
    pydantic = pytest.importorskip("pydantic")
    Order = pydantic.create_model("Order", id=(int, ...))
    assert encode_payload(Order(id=3))[0] == b'{"id":3}'


# --- broadcast -----------------------------------------------------------------------------------


def test_a_failed_subscribe_leaves_no_subscriber_behind():
    class Down(MemoryBroadcast):
        down = True

        async def subscribe(self, channel):
            if self.down:
                raise ConnectionError("down")

    async def scenario():
        backend = Down()
        async with Broadcast(backend) as broadcast:
            for _ in range(3):
                with pytest.raises(ConnectionError):
                    async with broadcast.subscribe("x"):
                        pass
            assert broadcast.info()["subscribers"] == 0 and broadcast.info()["channels"] == []
            backend.down = False
            async with broadcast.subscribe("x") as sub:
                await broadcast.publish("x", "hi")
                assert (await sub.get(1)).data == "hi"

    run(scenario())


class PgConnection(FakePgConnection):
    """The stand-in, with names checked like Postgres does and a connection that can end."""

    closed = False

    def add_termination_listener(self, callback):
        self.ended = callback

    def is_closed(self):
        return self.closed

    async def add_listener(self, channel, callback):
        assert 0 < len(channel.encode()) <= 63
        await super().add_listener(channel, callback)

    async def remove_listener(self, channel, callback):
        self.listeners.pop(channel, None)

    async def execute(self, sql, channel, payload):
        assert not self.closed and 0 < len(channel.encode()) <= 63
        await super().execute(sql, channel, payload)

    def end(self):
        self.closed = True
        self.hub.remove(self)
        self.ended(self)

    async def close(self):
        if not self.closed:
            self.hub.remove(self)


@pytest.fixture
def hub(monkeypatch):
    hub = []
    fake = types.ModuleType("asyncpg")
    fake.refuse = False

    async def connect(dsn, **kwargs):
        if fake.refuse:
            raise OSError("refused")
        return PgConnection(hub)

    fake.connect = connect
    monkeypatch.setitem(sys.modules, "asyncpg", fake)
    return hub, fake


def test_postgres_names_it_cannot_hold(hub):
    async def scenario():
        async with Broadcast("postgresql://x") as broadcast:
            for bad in ("", "a\0b", "\ud800"):
                with pytest.raises(ValueError):
                    await broadcast.publish(bad, "x")
                with pytest.raises(ValueError):
                    async with broadcast.subscribe(bad):
                        pass
            long, other, longest = "room:" + "é" * 40, "room:" + "é" * 41, "r" * 63
            async with broadcast.subscribe(long) as sub, broadcast.subscribe(longest) as plain:
                await broadcast.publish(other, "not for us")
                await broadcast.publish(long, "hi")
                message = await sub.get(1)
                assert (message.channel, message.data) == (long, "hi")
                assert longest in hub[0][0].listeners  # names that fit are sent as they are
                await broadcast.publish(longest, "yo")
                assert (await plain.get(1)).data == "yo"
            assert not any(hub[0][0].listeners.values())

    run(scenario())


def test_postgres_broadcast_connects_again_and_listens_again(hub):
    conns, server = hub

    async def scenario():
        async with Broadcast("postgresql://x") as broadcast, Broadcast("postgresql://x") as other:
            async with broadcast.subscribe("news") as sub:
                conns[0].end()
                assert broadcast.info()["connected"] is False
                await broadcast.publish("news", "1")  # waits for the new connection
                assert broadcast.connected and broadcast.info()["connected"] is True
                await other.publish("news", "2")
                assert [(await sub.get(1)).data for _ in range(2)] == ["1", "2"]

                server.refuse = True
                next(c for c in conns if c.listeners).end()
                broadcast.backend._lost_at -= 10  # down for a while: calls fail at once from here on
                began = asyncio.get_running_loop().time()
                with pytest.raises(ConnectionError):
                    await broadcast.publish("news", "lost")
                with pytest.raises(ConnectionError):
                    async with broadcast.subscribe("other"):
                        pass
                assert asyncio.get_running_loop().time() - began < 0.5
                server.refuse = False
                while not broadcast.connected:
                    await asyncio.sleep(0.01)
                await other.publish("news", "3")
                assert (await sub.get(1)).data == "3"
                assert set(next(c for c in conns if c.listeners).listeners) == {"news"}
        assert conns == []

    run(scenario())


def test_postgres_broadcast_can_stop_while_it_is_reconnecting(hub):
    conns, server = hub

    async def scenario():
        broadcast = Broadcast("postgresql://x")
        await broadcast.connect()
        server.refuse = True
        conns[0].end()
        await asyncio.sleep(0.01)
        await broadcast.disconnect()
        assert len(asyncio.all_tasks()) <= 2 and not broadcast.connected

    run(scenario())


def test_a_real_postgres_connection_that_is_ended():
    asyncpg = pytest.importorskip("asyncpg")

    async def scenario():
        name = "cheema_test_" + uuid.uuid4().hex[:8]
        try:
            admin = await asyncpg.connect(PG, timeout=1)
        except Exception as exc:
            return f"no Postgres at {PG.rsplit('@')[-1]}: {exc}"
        backend = PostgresBroadcast(PG, connect_kwargs={"server_settings": {"application_name": name}})
        async with Broadcast(backend) as broadcast:
            long = name + "é" * 60
            async with broadcast.subscribe(name) as sub, broadcast.subscribe(long) as sub2:
                for bad in ("", "\0", "\ud800"):
                    with pytest.raises(ValueError):
                        await broadcast.publish(bad, "x")
                first = backend._conn
                assert await admin.fetchval("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name = $1", name)
                while backend._conn is first and broadcast.connected:
                    await asyncio.sleep(0.01)
                await broadcast.publish(name, "a")
                await broadcast.publish(long, "b")
                await admin.execute("SELECT pg_notify($1, 'c')", name)  # a worker on any version
                assert [(await sub.get(2)).data, (await sub2.get(2)).data, (await sub.get(2)).data] == ["a", "b", "c"]
        await admin.close()

    skip = run(scenario())
    if skip:
        pytest.skip(skip)
