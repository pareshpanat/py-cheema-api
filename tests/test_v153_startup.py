import pytest

from cheema import Cheema
from cheema.testing import TestClient


def start(app):
    with TestClient(app):
        pass


@pytest.mark.parametrize("error", [ValueError("bad DSN"), TypeError("bad type")])
def test_a_startup_function_that_fails_runs_once_and_shows_its_error(error):
    calls = []

    def connect():
        calls.append("plain")
        raise error

    def connect_app(app):
        calls.append("app")
        raise error

    for fn in (connect, connect_app):
        app = Cheema()
        app.add_state_resource("db", fn)
        with pytest.raises(Exception, match=str(error)):
            start(app)
        app = Cheema()
        app.after_startup(fn)
        with pytest.raises(Exception, match=str(error)):
            start(app)
    assert calls == ["plain", "plain", "app", "app"]


def test_a_cleanup_that_fails_runs_once():
    calls = []

    def one(value):
        calls.append(value)
        raise ValueError("close")

    def two(value, app):
        calls.append((value, type(app).__name__))
        raise TypeError("close")

    def option(value, *, force=False):
        calls.append((value, force))

    app = Cheema()
    app.add_state_resource("a", lambda: "a", cleanup=one)
    app.add_state_resource("b", lambda app: "b", cleanup=two)
    app.add_state_resource("c", lambda: "c", cleanup=option)
    try:
        start(app)
    except Exception:
        pass
    assert calls == [("c", False), ("b", "Cheema"), "a"]


def _started(calls):
    app = Cheema()
    app.startup(lambda: calls.append("open"))

    def broken():
        calls.append("broken")
        raise RuntimeError("close")

    app.shutdown(broken)
    app.shutdown(lambda: calls.append("closed"))
    return app


def test_a_failed_startup_runs_the_shutdown_handlers():
    calls = []
    app, child = _started(calls), Cheema()

    @child.on_event("startup")
    async def fail():
        raise RuntimeError("child failed")

    app.mount("/c", child)
    with pytest.raises(Exception, match="child failed"):
        start(app)
    assert calls == ["open", "broken", "closed"]


def test_shutdown_handlers_wait_for_all_startup_handlers():
    calls = []
    app = _started(calls)

    def fail():
        raise RuntimeError("no database")

    app.startup(fail)
    with pytest.raises(Exception, match="no database"):
        start(app)
    assert calls == ["open"]
