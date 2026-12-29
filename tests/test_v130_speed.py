"""Shortcuts for common requests must behave exactly like the general paths they skip."""

from __future__ import annotations

import pytest

from cheema import Cheema, HTTPError, Model
from cheema.routing import Router
from cheema.testing import TestClient


def _router(*paths: str) -> Router:
    router = Router()
    for path in paths:
        router.add("GET", path, path)
    return router


def _matched(router: Router, path: str, method: str = "GET"):
    found = router.match(method, path)
    return None if found is None else (found.handler, found.params)


def test_literal_routes_match_like_before():
    router = _router("/", "/a", "/a/b/", "/a/{x}", "/u/{id:int}")
    assert _matched(router, "/") == ("/", {})
    assert _matched(router, "/a") == ("/a", {})
    assert _matched(router, "/a", "get") == ("/a", {})
    assert _matched(router, "/a/") == ("/a", {})
    assert _matched(router, "//a//b") == ("/a/b/", {})
    assert _matched(router, "/a/b") == ("/a/b/", {})
    assert _matched(router, "/a/c") == ("/a/{x}", {"x": "c"})
    assert _matched(router, "/u/7") == ("/u/{id:int}", {"id": "7"})
    assert _matched(router, "/u/x") is None
    assert _matched(router, "/a", "POST") is None


def test_a_literal_route_added_after_a_param_route_wins():
    router = _router("/a/{x}", "/a/me")
    assert _matched(router, "/a/me") == ("/a/me", {})
    assert _matched(router, "/a/you") == ("/a/{x}", {"x": "you"})
    with pytest.raises(ValueError):
        router.add("GET", "/a/me/", "again")
    assert _matched(router, "/a/me") == ("/a/me", {})


class _Base(Model):
    id: int
    note: str = "none"


class _Child(_Base):
    name: str


class _Wrapper(Model):
    items: list[_Child]


def test_parent_fields_are_kept_by_the_single_pass_validator():
    app = Cheema(access_log=False)

    @app.get("/one", response_model=_Child)
    def one():
        return {"name": "n", "id": 1, "secret": "x"}

    @app.get("/many", response_model=_Wrapper)
    async def many():
        return {"items": [{"name": "n", "id": 1, "secret": "x"}]}

    @app.post("/in")
    async def into(child: _Child):
        return dict(child)

    client = TestClient(app)
    for _ in range(2):  # the validator is built on the first request
        assert client.get("/one").json() == {"name": "n", "id": 1, "note": "none"}
        assert client.get("/many").json() == {"items": [{"name": "n", "id": 1, "note": "none"}]}
        # A request body still reads only the model's own fields.
        assert client.post("/in", json={"name": "n", "id": 1}).json() == {"name": "n"}


def test_replies_of_each_common_type():
    app = Cheema(access_log=False)

    class Odd(dict):
        pass

    for name, value in (("dict", {"a": 1}), ("list", [1]), ("odd", Odd(a=1)), ("str", "s"), ("int", 2), ("none", None)):
        def handler(value=value):
            return value

        app.get(f"/{name}")(lambda handler=handler: handler())

    client = TestClient(app)
    assert client.get("/dict").json() == {"a": 1}
    assert client.get("/list").json() == [1]
    assert client.get("/odd").json() == {"a": 1}
    assert client.get("/str").text == "s"
    assert client.get("/int").json() == 2
    assert client.get("/none").json() is None


def test_a_swapped_handler_is_still_called_the_right_way():
    app = Cheema(access_log=False)

    @app.get("/x")
    async def x():
        return "async"

    route = next(r for r in app._routes if r.path == "/x")
    client = TestClient(app)
    assert client.get("/x").text == "async"
    route.handler = lambda: "sync"
    assert client.get("/x").text == "sync"


def test_errors_are_still_collected_and_stop_dependencies():
    app = Cheema(access_log=False)

    @app.get("/n")
    def n(a: int, b: int):
        raise HTTPError(418, "unreachable")

    client = TestClient(app)
    errors = client.get("/n?a=x&b=y").json()["detail"]["errors"]
    assert [e["loc"][-1] for e in errors] == ["a", "b"]
