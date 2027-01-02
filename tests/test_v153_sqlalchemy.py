"""The session dependency: refused requests, WebSockets and calls that are cancelled in their thread."""
import asyncio
import time

from cheema import (
    AsyncTestClient,
    Cheema,
    Depends,
    HTTPException,
    Request,
    TestClient,
    WebSocket,
)
from cheema.integrations.sqlalchemy import make_sqlalchemy_session_dependency


class Session:
    def __init__(self, commit_seconds=0.0):
        self.log = []
        self.commit_seconds = commit_seconds
        self.busy = False

    def _call(self, name, seconds=0.0):
        self.log.append("OVERLAP" if self.busy else name)
        self.busy = True
        time.sleep(seconds)
        self.busy = False

    def commit(self):
        self._call("commit", self.commit_seconds)

    def rollback(self):
        self._call("rollback")

    def close(self):
        self._call("close")


def make_app(session, **kw):
    app = Cheema(**kw)
    app.state.db_session_factory = lambda: session
    return app


Db = make_sqlalchemy_session_dependency(commit_on_exit=True)


def test_a_refused_request_rolls_back():
    session = Session()
    app = make_app(session)

    async def refuses(req: Request, _db=Db):
        req.scope["cheema.handler_error"] = error = HTTPException(403, "no")
        raise error

    @app.post("/")
    async def route(_r=Depends(refuses), _db=Db):
        return {}

    with TestClient(app) as client:
        assert client.post("/").status_code == 403
    assert session.log == ["rollback", "close"]


def test_a_later_dependency_that_refuses_rolls_back():
    session = Session()
    app = make_app(session)

    def refuses():
        raise HTTPException(403, "no")

    @app.post("/")
    async def route(_db=Db, _r=Depends(refuses)):
        return {}

    with TestClient(app) as client:
        assert client.post("/").status_code == 403
    assert session.log == ["rollback", "close"]


def test_a_commit_cut_off_by_the_timeout_is_left_alone():
    session = Session(commit_seconds=0.2)
    app = make_app(session, request_timeout=0.05)

    @app.post("/")
    async def route(_db=Db):
        return {}

    with TestClient(app) as client:
        assert client.post("/").status_code == 408
        time.sleep(0.25)
        assert client.get("/none").status_code == 404  # lets the clean-up run on
        deadline = time.monotonic() + 2
        while len(session.log) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
            client.get("/none")
    assert session.log == ["commit", "close"]  # one after the other, never both at once


def test_websocket_routes_get_a_session():
    session = Session()
    app = make_app(session)

    @app.websocket("/ws")
    async def ws(socket: WebSocket, db=Db):
        await socket.accept()
        await socket.send_text(type(db).__name__)

    async def main():
        async with AsyncTestClient(app) as client:
            socket = await client.websocket_connect("/ws")
            assert await socket.receive_text() == "Session"
            async with asyncio.timeout(2):
                while "close" not in session.log:  # once the handler has ended
                    await asyncio.sleep(0.005)

    asyncio.run(main())
