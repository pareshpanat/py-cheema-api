"""App events, broadcast channels and CloudEvents.

Redis and Postgres broadcast run against small stand-in driver modules, so the subscribe,
publish and read paths run for real without a server.
"""
import asyncio
import json
import sys
import types

import pytest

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
    RedisBroadcast,
    TestClient,
    read_cloud_event,
)


def run(coro):
    return asyncio.run(coro)


# --- event bus ---------------------------------------------------------------------------


def test_event_bus_runs_listeners_with_data_event_or_nothing():
    bus = EventBus()
    got = []

    @bus.on("user.created")
    async def with_data(data):
        got.append(("data", data))

    @bus.on("user.created")
    def with_event(event: Event):
        got.append(("event", event.name, event.data))

    @bus.on("user.*")
    def no_args():
        got.append(("none",))

    async def scenario():
        event = await bus.emit("user.created", {"id": 1}, wait=True)
        assert event.name == "user.created" and len(event.id) == 32
        await bus.emit("order.paid", 5, wait=True)

    run(scenario())
    assert ("data", {"id": 1}) in got
    assert ("event", "user.created", {"id": 1}) in got
    assert got.count(("none",)) == 1
    assert bus.info()["emitted"] == 2


def test_event_bus_background_listeners_drain_and_errors_are_counted():
    bus = EventBus()
    seen = []

    @bus.on("tick")
    async def slow(data):
        await asyncio.sleep(0.01)
        seen.append(data)

    @bus.on("tick")
    def broken(data):
        raise ValueError("nope")

    async def scenario():
        await bus.emit("tick", 1)
        assert bus.pending >= 1
        assert await bus.drain(timeout=2)
        assert bus.pending == 0

    run(scenario())
    assert seen == [1]
    assert bus.info()["failed"] == 1


def test_event_bus_off_and_drop_when_full():
    bus = EventBus(max_pending=1)

    async def wait_forever(_):
        await asyncio.sleep(10)

    bus.on("x", wait_forever)
    assert bus.listeners("x") == [wait_forever]

    async def scenario():
        await bus.emit("x", 1)
        await bus.emit("x", 2)
        info = bus.info()
        assert info["dropped"] == 1
        assert not await bus.drain(timeout=0.01)
        for task in list(bus._tasks):
            task.cancel()
        await asyncio.sleep(0)

    run(scenario())
    assert bus.off("x") == 1
    assert bus.listeners("x") == []


def test_app_events_run_and_drain_at_shutdown():
    app = Cheema()
    seen = []

    @app.on("signup")
    async def welcome(data):
        await asyncio.sleep(0.01)
        seen.append(data)

    @app.post("/signup")
    async def signup():
        await app.emit("signup", "ana")
        return {"ok": True}

    with TestClient(app) as client:
        assert client.post("/signup").json() == {"ok": True}
    assert seen == ["ana"]
    assert app.events.info()["emitted"] == 1


# --- broadcast -----------------------------------------------------------------------------


def test_memory_broadcast_publish_subscribe_and_json():
    async def scenario():
        async with Broadcast() as broadcast:
            async with broadcast.subscribe("chat") as sub:
                await broadcast.publish("chat", {"text": "hi"})
                await broadcast.publish("chat", "plain")
                await broadcast.publish("other", "ignored")
                first = await sub.get(timeout=1)
                second = await sub.get(timeout=1)
            assert first.json() == {"text": "hi"}
            assert second.data == "plain"
            info = broadcast.info()
            assert info["published"] == 3 and info["channels"] == []
        assert not broadcast.connected

    run(scenario())


def test_broadcast_slow_subscriber_drops_oldest():
    async def scenario():
        async with Broadcast(max_queue=2) as broadcast:
            async with broadcast.subscribe("c") as sub:
                for i in range(4):
                    await broadcast.publish("c", str(i))
                assert [(await sub.get(timeout=1)).data for _ in range(2)] == ["2", "3"]
                assert sub.dropped == 2

    run(scenario())


def test_broadcast_publish_needs_connect_and_url_backends():
    broadcast = Broadcast()
    with pytest.raises(RuntimeError):
        run(broadcast.publish("c", "x"))
    assert isinstance(Broadcast("memory://").backend, MemoryBroadcast)
    assert isinstance(Broadcast("redis://localhost:6379/0").backend, RedisBroadcast)
    assert isinstance(Broadcast("postgresql://u@h/db").backend, PostgresBroadcast)
    with pytest.raises(ValueError):
        Broadcast("ftp://nope")


class FakeRedisServer:
    def __init__(self):
        self.pubsubs = []

    def publish(self, channel, message):
        for ps in self.pubsubs:
            if channel in ps.channels:
                ps.queue.put_nowait({"type": "message", "channel": channel.encode(), "data": message.encode()})
        return 1


class FakePubSub:
    def __init__(self, server):
        self.server = server
        self.channels = set()
        self.queue = asyncio.Queue()
        server.pubsubs.append(self)

    async def subscribe(self, channel):
        self.channels.add(channel)

    async def unsubscribe(self, channel):
        self.channels.discard(channel)

    async def get_message(self, ignore_subscribe_messages=True, timeout=1.0):
        try:
            return await asyncio.wait_for(self.queue.get(), timeout)
        except asyncio.TimeoutError:
            return None

    async def aclose(self):
        pass


class FakeRedisClient:
    def __init__(self, server):
        self.server = server
        self.closed = False

    def pubsub(self):
        return FakePubSub(self.server)

    async def publish(self, channel, message):
        return self.server.publish(channel, message)

    async def aclose(self):
        self.closed = True


def test_redis_broadcast_reaches_another_worker():
    server = FakeRedisServer()

    async def scenario():
        a = Broadcast(RedisBroadcast(client=FakeRedisClient(server), prefix="app:", poll_timeout=0.05))
        b = Broadcast(RedisBroadcast(client=FakeRedisClient(server), prefix="app:", poll_timeout=0.05))
        await a.connect()
        await b.connect()
        try:
            async with b.subscribe("news") as sub:
                await a.publish("news", {"n": 1})
                message = await sub.get(timeout=2)
            assert message.channel == "news" and message.json() == {"n": 1}
        finally:
            await a.disconnect()
            await b.disconnect()

    run(scenario())


def test_redis_broadcast_uses_url_and_database(monkeypatch):
    server = FakeRedisServer()
    created = []
    redis_mod = types.ModuleType("redis")
    asyncio_mod = types.ModuleType("redis.asyncio")

    def from_url(url):
        client = FakeRedisClient(server)
        created.append((url, client))
        return client

    asyncio_mod.from_url = from_url
    redis_mod.asyncio = asyncio_mod
    monkeypatch.setitem(sys.modules, "redis", redis_mod)
    monkeypatch.setitem(sys.modules, "redis.asyncio", asyncio_mod)

    async def scenario():
        backend = RedisBroadcast("redis://example/0")
        await backend.connect()
        await backend.disconnect()
        assert created[0][0] == "redis://example/0" and created[0][1].closed
        db = types.SimpleNamespace(client=None)
        with pytest.raises(RuntimeError):
            await RedisBroadcast(database=db).connect()
        db.client = FakeRedisClient(server)
        shared = RedisBroadcast(database=db)
        await shared.connect()
        await shared.disconnect()
        assert not db.client.closed

    run(scenario())


class FakePgConnection:
    def __init__(self, hub):
        self.hub = hub
        self.listeners = {}
        hub.append(self)

    async def add_listener(self, channel, callback):
        self.listeners.setdefault(channel, []).append(callback)

    async def remove_listener(self, channel, callback):
        self.listeners.get(channel, []).remove(callback)

    async def execute(self, sql, channel, payload):
        assert "pg_notify" in sql
        for conn in self.hub:
            for cb in conn.listeners.get(channel, []):
                cb(conn, 1, channel, payload)

    async def close(self):
        self.hub.remove(self)


def test_postgres_broadcast_listen_notify(monkeypatch):
    hub = []
    fake = types.ModuleType("asyncpg")

    async def connect(dsn, **kwargs):
        assert dsn == "postgresql://u@h/db"
        return FakePgConnection(hub)

    fake.connect = connect
    monkeypatch.setitem(sys.modules, "asyncpg", fake)

    async def scenario():
        async with Broadcast("postgresql://u@h/db") as a, Broadcast(PostgresBroadcast(database=types.SimpleNamespace(url="postgresql://u@h/db"))) as b:
            async with b.subscribe("orders") as sub:
                await a.publish("orders", "paid")
                assert (await sub.get(timeout=1)).data == "paid"
            with pytest.raises(ValueError):
                await a.publish("orders", "x" * 9000)
        assert hub == []

    run(scenario())


def test_broadcast_relay_and_sse():
    class Manager:
        def __init__(self):
            self.sent = []

        async def broadcast_text(self, text, group=None):
            self.sent.append((text, group))

    async def scenario():
        manager = Manager()
        async with Broadcast() as broadcast:
            task = broadcast.relay("room", manager, group="g1")
            await asyncio.sleep(0)
            await broadcast.publish("room", "hello")
            for _ in range(20):
                if manager.sent:
                    break
                await asyncio.sleep(0.01)
            task.cancel()
            stream = broadcast.sse("feed", event="update", json_data=True)
            pending = asyncio.ensure_future(stream.__anext__())
            await asyncio.sleep(0.01)
            await broadcast.publish("feed", {"a": 1})
            event = await asyncio.wait_for(pending, 1)
            await stream.aclose()
        assert manager.sent == [("hello", "g1")]
        assert event.data == {"a": 1} and event.event == "update"

    run(scenario())


def test_app_add_broadcast_and_status_route():
    app = Cheema()
    broadcast = app.add_broadcast(Broadcast())
    app.add_status_route()

    @app.post("/say")
    async def say():
        await app.broadcasts["main"].publish("chat", "hi")
        return {"ok": True}

    with TestClient(app) as client:
        assert broadcast.connected
        client.post("/say")
        status = client.get("/admin/status").json()
        assert status["broadcasts"]["main"]["published"] == 1
    assert not broadcast.connected


# --- CloudEvents ---------------------------------------------------------------------------


def test_cloud_event_structured_round_trip_and_validation():
    event = CloudEvent(type="com.example.order.paid", source="/orders", data={"id": 7}, subject="7", extensions={"tenant": "acme"})
    headers, body = event.to_http()
    assert headers["content-type"].startswith("application/cloudevents+json")
    parsed = CloudEvent.from_http(headers, body)
    assert parsed.type == event.type and parsed.data == {"id": 7} and parsed.extensions == {"tenant": "acme"}
    assert CloudEvent.from_json(event.to_json()).id == event.id
    raw = CloudEvent(type="t", source="s", data=b"\x00\x01").to_dict()
    assert "data_base64" in raw and CloudEvent.from_dict(raw).data == b"\x00\x01"
    with pytest.raises(ValueError):
        CloudEvent(type="t", source="s", extensions={"Bad-Name": "x"}).validate()
    with pytest.raises(ValueError):
        CloudEvent.from_dict({"specversion": "1.0", "source": "s", "id": "1"})


def test_cloud_event_binary_round_trip():
    event = CloudEvent(type="t", source="/s p", data="hello wörld", datacontenttype="text/plain", extensions={"count": 3})
    headers, body = event.to_http(mode="binary")
    assert headers["ce-type"] == "t" and headers["content-type"] == "text/plain"
    assert "%20" in headers["ce-source"]
    parsed = CloudEvent.from_http(headers, body)
    assert parsed.source == "/s p" and parsed.data == "hello wörld" and parsed.extensions["count"] == "3"
    with pytest.raises(ValueError):
        CloudEvent.from_http({"content-type": "application/cloudevents-batch+json"}, b"[]")


def test_cloud_event_dependency_and_response():
    app = Cheema()

    @app.post("/events")
    async def receive(event: CloudEvent = Depends(read_cloud_event)):
        reply = CloudEvent(type=event.type + ".ack", source="/server", data={"got": event.data})
        return CloudEventResponse(reply, mode="binary", status=202)

    with TestClient(app) as client:
        headers, body = CloudEvent(type="ping", source="/client", data={"x": 1}).to_http()
        res = client.post("/events", content=body, headers=headers)
        assert res.status_code == 202
        assert res.headers["ce-type"] == "ping.ack"
        assert json.loads(res.content) == {"got": {"x": 1}}
        bad = client.post("/events", content=b"{}", headers={"content-type": "application/json"})
        assert bad.status_code == 400
