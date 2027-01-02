"""What the fixes of the app, its gates and its replies must leave working."""
import asyncio
from enum import Enum

import pytest

from cheema import Cheema, Depends, HTTPError
from cheema.testing import TestClient


def test_a_cleanup_keeps_its_own_option():
    closed = []

    class Pool:
        async def close(self, timeout: float = 5.0):
            async with asyncio.timeout(timeout):
                closed.append("pool")

    class Producer:
        def close(self, timeout=None):
            closed.append(("producer", timeout))

    def close_all(*values):
        closed.append(len(values))

    def close_with_app(value, app=None):
        closed.append(type(app).__name__)

    app = Cheema()
    app.add_state_resource("pool", Pool, cleanup=Pool.close)
    app.add_state_resource("producer", Producer, cleanup=Producer.close)
    app.add_state_resource("all", lambda: 1, cleanup=close_all)
    app.add_state_resource("app", lambda: 1, cleanup=close_with_app)
    with TestClient(app):
        pass
    assert closed == ["Cheema", 1, ("producer", None), "pool"]


def test_a_gate_with_two_optional_sign_ins_takes_either():
    from cheema import api_key_auth, basic_auth

    def gate(key=Depends(api_key_auth(auto_error=False)), login=Depends(basic_auth(auto_error=False))):
        if key != "k1" and (login is None or login.password != "pw"):
            raise HTTPError(403, "No")

    child = Cheema()
    child.get("/x")(lambda: "in")
    app = Cheema()
    app.mount("/sub", child, auth=gate)
    client = TestClient(app)
    assert client.get("/sub/x", headers={"x-api-key": "k1"}).status_code == 200
    assert client.get("/sub/x", headers={"authorization": "Basic YTpwdw=="}).status_code == 200
    assert client.get("/sub/x", headers={"x-api-key": "k2"}).status_code == 403
    assert client.get("/sub/x").status_code == 403


@pytest.mark.parametrize("cache", [True, False])
@pytest.mark.parametrize("nested", [True, False])
def test_a_gate_that_ignores_its_optional_sign_in_still_needs_one(cache, nested):
    from cheema import basic_auth

    sign_in = basic_auth(auto_error=False)

    async def user(login=Depends(sign_in, cache=cache)):
        return login

    def gate(login=Depends(user if nested else sign_in, cache=cache)):
        pass

    child = Cheema()
    child.get("/x")(lambda: "in")
    app = Cheema()
    app.mount("/sub", child, auth=gate)
    client = TestClient(app)
    assert client.get("/sub/x").status_code == 401
    assert client.get("/sub/x", headers={"authorization": "Basic YTpwdw=="}).status_code == 200


def test_a_copied_reply_is_whole(tmp_path):
    from cheema import (
        EventSourceResponse,
        FileResponse,
        JSONResponse,
        RedirectResponse,
        Response,
        StreamingResponse,
    )
    from cheema.app import _own_response
    from cheema.response import MutableHeaders

    path = tmp_path / "f.txt"
    path.write_text("text")

    class Own(JSONResponse):
        __slots__ = ("note",)

    own = Own({"a": 1})
    own.note = "kept"
    assert _own_response(own).note == "kept"
    for reply in (own, Response(body=b"x"), JSONResponse({}), RedirectResponse("/x"), FileResponse(str(path)), StreamingResponse([b"x"]), EventSourceResponse([])):
        reply.note = "mine"
        copied = _own_response(reply)
        assert type(copied) is type(reply) and copied is not reply
        assert copied.__dict__ == reply.__dict__
        copied.headers = [*(copied.headers or []), (b"x-a", b"1")]
        assert (b"x-a", b"1") not in (reply.headers or [])
    reply = Response(headers=MutableHeaders([(b"x-a", b"1")]))
    copied = _own_response(reply)
    copied.headers["x-a"] = "2"
    assert reply.headers["x-a"] == "1"


def test_an_error_in_a_gate_or_an_exception_handler_is_shown_without_logging(capsys, monkeypatch):
    import logging

    monkeypatch.setattr(logging.getLogger("cheema"), "propagate", False)  # pytest's own handlers listen at the root

    def gate(request):
        raise RuntimeError("database down")

    app = Cheema()
    app.mount("/sub", Cheema(), auth=gate)

    @app.get("/bad")
    def bad():
        raise ValueError("first")

    @app.exception_handler(ValueError)
    def broken(request, exc):
        raise LookupError("handler is broken")

    @app.get("/plain")
    def plain():
        raise OSError("plain")

    client = TestClient(app)
    assert client.get("/sub/x").status_code == 500
    assert "RuntimeError: database down" in capsys.readouterr().err
    assert client.get("/bad").status_code == 500
    assert "LookupError: handler is broken" in capsys.readouterr().err
    assert client.get("/plain").status_code == 500
    assert capsys.readouterr().err == ""

    app._redact_secrets = True
    message = "password=hunter2hunter2"
    app.exception_handler(ValueError)(lambda request, exc: {}[message])
    assert client.get("/bad").status_code == 500
    shown = capsys.readouterr().err
    assert "KeyError" in shown and "hunter2" not in shown
    with monkeypatch.context() as silenced:
        silenced.setattr(logging.getLogger("cheema.error"), "disabled", True)
        assert client.get("/bad").status_code == 500
        assert capsys.readouterr().err == ""
    app.exception_handler(ValueError)(broken)

    monkeypatch.setattr(logging.getLogger("cheema"), "handlers", [logging.StreamHandler()])
    assert client.get("/bad").status_code == 500
    assert capsys.readouterr().err.count("LookupError: handler is broken") == 1


def test_scopes_of_a_user_object_count():
    from dataclasses import dataclass, field

    from cheema import Security

    @dataclass
    class User:
        scopes: set = field(default_factory=lambda: {"read"})

    def me():
        return User()

    app = Cheema(dependencies=[Depends(me)])

    @app.get("/read")
    def read(user=Security(me, scopes=["read"])):
        return "ok"

    @app.get("/write")
    def write(user=Security(me, scopes=["write"])):
        return "ok"

    class Scope(str, Enum):
        READ = "read"

    client = TestClient(app)
    assert client.get("/read").status_code == 200
    assert client.get("/write").status_code == 403
    for user, status in ((None, 403), (object(), 403), ({"scopes": ("read",)}, 200), ({"scope": "write"}, 403), (User({Scope.READ}), 200)):
        app.dependency_overrides[me] = lambda user=user: user
        assert client.get("/read").status_code == status
