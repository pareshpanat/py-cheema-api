"""WebSockets: dependencies, sub-protocols, heartbeats and broadcasts to slow clients."""
from __future__ import annotations

import asyncio
import json

from cheema import Broadcast, Cheema, ConnectionManager, Depends, Request, WebSocket
from cheema.testing import AsyncTestClient


def socket(send=None, **scope) -> WebSocket:
    async def receive():
        await asyncio.sleep(3600)

    async def nothing(message):
        pass

    return WebSocket({"type": "websocket", "path": "/", "headers": [], **scope}, receive, send or nothing)


class Client:
    """A client that takes messages until ``stuck`` is set."""

    def __init__(self):
        self.got, self.closed = [], []
        self.stuck = False
        self.go = asyncio.Event()
        self.ws = socket(self._send)

    async def _send(self, message):
        if self.stuck:
            await self.go.wait()
        (self.closed if message["type"] == "websocket.close" else self.got).append(message.get("text") or message.get("code"))


def test_a_client_that_stops_reading_holds_up_nobody_else():
    async def main():
        manager = ConnectionManager()
        manager._patience = 0.05
        manager.send_timeout = 0.25
        slow, fine = Client(), Client()
        for client in (slow, fine):
            manager.add(client.ws, groups=["g"])
        slow.stuck = True
        for n in range(5):
            await manager.broadcast_text(str(n), group="g")
        assert fine.got == list("01234") and slow.got == [] and manager.active_count == 2
        await asyncio.sleep(0.35)
        assert manager.active_count == 1 and manager.list_groups() == ["g"]  # dropped
        slow.go.set()
        await asyncio.sleep(0.02)
        assert slow.closed == [1013] and slow.got == []
        await manager.broadcast_text("5")
        assert fine.got == list("012345")
        assert not manager._behind and not manager._closing

    asyncio.run(main())


def test_a_client_that_catches_up_gets_everything_in_order():
    async def main():
        manager = ConnectionManager()
        manager._patience = 0.02
        slow = Client()
        manager.add(slow.ws)
        slow.stuck = True
        for n in range(5):
            await manager.broadcast_json(n)
        slow.stuck = False
        await manager.broadcast_json(5)
        slow.go.set()
        await asyncio.sleep(0.02)
        assert slow.got == list("012345")
        await manager.broadcast_json(6)
        assert slow.got == list("0123456") and manager.active_count == 1 and not manager._behind

    asyncio.run(main())


def test_a_client_whose_send_fails_is_removed_and_the_rest_served():
    async def main():
        async def gone(message):
            raise OSError("gone")

        manager = ConnectionManager()
        fine, closed = Client(), Client()
        closed.ws.closed = True
        for ws in (socket(gone), closed.ws, fine.ws):
            manager.add(ws)
        await manager.broadcast_text("hi", exclude=socket())
        assert fine.got == ["hi"] and manager.active_count == 1

    asyncio.run(main())


def test_a_cancelled_broadcast_stops_its_sends():
    async def main():
        manager = ConnectionManager()
        slow = Client()
        slow.stuck = True
        manager.add(slow.ws)
        task = asyncio.ensure_future(manager.broadcast_text("x"))
        await asyncio.sleep(0.02)
        task.cancel()
        await asyncio.wait([task])
        slow.go.set()
        await asyncio.sleep(0.02)
        assert task.cancelled() and slow.got == []

    asyncio.run(main())


def test_a_relay_keeps_going_past_a_stuck_client():
    async def main():
        manager = ConnectionManager()
        manager._patience = 0.05
        slow, fine = Client(), Client()
        slow.stuck = True
        manager.add(slow.ws)
        manager.add(fine.ws)
        async with Broadcast() as broadcast:
            broadcast.relay("news", manager)
            await asyncio.sleep(0.02)
            for n in range(5):
                await broadcast.publish("news", str(n))
            await asyncio.sleep(0.2)
        assert fine.got == list("01234")

    asyncio.run(main())


def test_dependencies_find_the_app_and_the_state_on_a_websocket():
    app = Cheema()
    app.state.db = "db"

    async def database(req: Request):
        return req.app.state.db

    @app.websocket("/ws")
    async def ws(ws: WebSocket, db=Depends(database)):
        ws.state.user = "ada"
        await ws.accept()
        await ws.send_json([db, ws.app is app, ws.state.user, ws.state is ws.scope["state"]])

    async def main():
        session = await AsyncTestClient(app).websocket_connect("/ws")
        assert await session.receive_json() == ["db", True, "ada", True]
        await session.close()

    asyncio.run(main())


def test_a_subprotocol_is_answered_as_the_client_spelled_it():
    ws = socket(headers=[(b"sec-websocket-protocol", b"graphql, Chat.V1")])
    assert ws.select_subprotocol(["chat.v1"]) == "Chat.V1"
    assert ws.select_subprotocol(["other"]) is None


def test_half_a_surrogate_pair_can_be_sent_as_json():
    async def main():
        client = Client()
        for value in ("é", "\ud800é"):
            await client.ws.send_json(value)
        assert client.got == ['"é"', '"\\ud800\\u00e9"'] and json.loads(client.got[1]) == "\ud800é"

    asyncio.run(main())


def test_a_heartbeat_ends_quietly_with_its_client():
    async def main():
        async def gone(message):
            raise OSError("gone")

        beat = socket(gone).start_heartbeat(interval=0.01)
        await asyncio.wait([beat], timeout=0.4)
        assert beat.done() and beat.exception() is None
        client = Client()
        client.ws.accepted = True
        beat = client.ws.start_heartbeat(interval=0.05, idle_timeout=0.01)
        await asyncio.wait([beat], timeout=0.4)
        assert client.closed == [1001] and client.got == []

    asyncio.run(main())
