"""Typed parameters, parameter models, dependency bodies and cleanup."""

import dataclasses
import datetime as dt
import sys
import uuid
from contextlib import contextmanager
from decimal import Decimal
from enum import Enum
from typing import Annotated, Literal, Optional

import pytest

from cheema import (
    Body,
    Cheema,
    Cookie,
    Depends,
    File,
    Header,
    HTTPError,
    Model,
    Query,
    Request,
    StreamingResponse,
)
from cheema.testing import TestClient


class Color(Enum):
    RED = "red"


class Item(Model):
    id: int


class Other(Model):
    name: str


class Filters(Model):
    q: str
    limit: int = 10
    tags: list[str] = []
    since: Optional[dt.date] = None


@dataclasses.dataclass
class Agent:
    user_agent: str
    x_tries: int = 0


def test_typed_params_are_opt_in():
    for typed in (False, True):
        app = Cheema(typed_params=typed)

        @app.get("/x")
        def x(d: dt.date, u: uuid.UUID, n: Decimal, c: Color, k: Literal["a", "b"], ids: set[int] = Query(default=None)):
            return {"types": [type(v).__name__ for v in (d, u, n, c, k)], "ids": sorted(ids) if typed else None}

        client = TestClient(app)
        good = {"d": "2026-01-02", "u": str(uuid.uuid4()), "n": "1.5", "c": "red", "k": "a", "ids": ["2", "1", "1"]}
        reply = client.get("/x", params=good).json()
        if typed:
            assert reply == {"types": ["date", "UUID", "Decimal", "Color", "str"], "ids": [1, 2]}
            bad = client.get("/x", params={**good, "d": "nope", "c": "blue"})
            assert bad.status_code == 422
            assert [e["loc"] for e in bad.json()["detail"]["errors"]] == [["query", "d"], ["query", "c"]]
        else:
            assert reply["types"] == ["str"] * 5


def test_bytes_file():
    app = Cheema(typed_params=True)

    @app.post("/x")
    def x(data: bytes = File()):
        return {"got": data.decode()}

    assert TestClient(app).post("/x", files={"data": b"hello"}).json() == {"got": "hello"}


def test_parameter_models():
    app = Cheema()

    @app.get("/q")
    def q(filters: Annotated[Filters, Query()]):
        return {"q": filters.q, "limit": filters.limit, "tags": filters.tags, "since": str(filters.since)}

    @app.get("/h")
    def h(agent: Agent = Header()):
        return dataclasses.asdict(agent)

    @app.get("/c")
    def c(prefs: Item = Cookie()):
        return prefs

    client = TestClient(app)
    reply = client.get("/q?q=x&limit=3&tags=a&tags=b&since=2026-01-02")
    assert reply.json() == {"q": "x", "limit": 3, "tags": ["a", "b"], "since": "2026-01-02"}
    bad = client.get("/q?limit=no")
    assert [e["loc"] for e in bad.json()["detail"]["errors"]] == [["query", "q"], ["query", "limit"]]
    assert client.get("/h", headers={"user-agent": "ua", "x-tries": "2"}).json() == {"user_agent": "ua", "x_tries": 2}
    assert client.get("/c", headers={"cookie": "id=4"}).json() == {"id": 4}
    names = [p["name"] for p in app.openapi()["paths"]["/q"]["get"]["parameters"]]
    assert names == ["q", "limit", "tags", "since"]


def test_every_bad_input_is_reported():
    app = Cheema()

    @app.post("/x")
    def x(item: Item, a: int, b: int):
        return {}

    errors = TestClient(app).post("/x?a=z", json={"id": "no"}).json()["detail"]["errors"]
    assert [e["loc"] for e in errors] == [["body", "id"], ["query", "a"], ["query", "b"]]


def test_dependencies_do_not_run_after_a_bad_parameter():
    ran = []

    def audit():
        ran.append(1)

    app = Cheema()

    @app.get("/x")
    def x(n: int, _=Depends(audit)):
        return {}

    assert TestClient(app).get("/x?n=no").status_code == 422
    assert not ran


def test_complex_types_come_from_the_body():
    app = Cheema()

    @app.post("/list")
    def many(items: list[Item]):
        return items

    @app.post("/union")
    def either(value: Item | Other):
        return value

    @app.post("/dict")
    def mapping(data: dict):
        return data

    def current(item: Item):
        return item.id

    @app.post("/dep")
    def dep(n=Depends(current)):
        return {"n": n}

    client = TestClient(app)
    assert client.post("/list", json=[{"id": 1}]).json() == [{"id": 1}]
    assert client.post("/list", json=[{"id": "x"}]).status_code == 422
    assert client.post("/union", json={"name": "a"}).json() == {"name": "a"}
    assert client.post("/dict", json={"a": 1}).json() == {"a": 1}
    assert client.post("/dict", json=[1]).status_code == 422
    assert client.post("/dep", json={"id": 5}).json() == {"n": 5}
    assert client.post("/dep", json={"id": "x"}).status_code == 422


def test_body_in_a_dependency_is_validated_only_when_asked():
    def current(item: Item = Body()):
        return item

    for validate, status in ((False, 200), (True, 422)):
        app = Cheema(validate_dependency_bodies=validate)

        @app.post("/x")
        def x(value=Depends(current)):
            return value

        assert TestClient(app).post("/x", json={"id": "bad"}).status_code == status


def test_dependency_cleanup_runs_code_after_yield():
    for full in (False, True):
        log = []

        def session():
            log.append("open")
            yield "s"
            log.append("commit")

        async def watch():
            try:
                yield
            except HTTPError as exc:
                log.append(f"saw {exc.status}")
                raise

        app = Cheema(dependency_cleanup=full)

        @app.get("/ok")
        def ok(s=Depends(session)):
            return {}

        @app.get("/fail")
        def fail(w=Depends(watch), s=Depends(session)):
            raise HTTPError(418, "no")

        client = TestClient(app)
        assert client.get("/ok").status_code == 200
        assert log == (["open", "commit"] if full else ["open"])
        log.clear()
        assert client.get("/fail").status_code == 418
        assert log == (["open", "saw 418"] if full else ["open"])


def test_dependency_cleanup_waits_for_a_stream_and_enters_context_managers():
    log = []

    @contextmanager
    def connection():
        log.append("enter")
        yield "conn"
        log.append("exit")

    app = Cheema(dependency_cleanup=True)

    @app.get("/x")
    def x(conn=Depends(connection)):
        assert conn == "conn"

        def rows():
            log.append("row")
            yield "a"

        return StreamingResponse(rows())

    assert TestClient(app).get("/x").text == "a"
    assert log == ["enter", "row", "exit"]


def test_failing_cleanup_is_an_error_not_a_lost_commit():
    def session():
        yield
        raise RuntimeError("commit failed")

    app = Cheema(dependency_cleanup=True)

    @app.get("/x")
    def x(s=Depends(session)):
        return {}

    assert TestClient(app).get("/x").status_code == 500


class MyRequest(Request):
    @property
    def agent(self):
        return self.headers.get("user-agent", "")


def test_request_subclass():
    app = Cheema()

    @app.get("/x")
    def x(request: MyRequest):
        return {"agent": request.agent}

    assert TestClient(app).get("/x", headers={"user-agent": "me"}).json() == {"agent": "me"}


@pytest.mark.skipif(sys.version_info < (3, 12), reason="the type statement needs Python 3.12")
def test_type_statement_aliases():
    namespace: dict = {}
    exec(
        "from typing import Annotated\n"
        "from cheema import Cheema, Depends\n"
        "def who(): return 'me'\n"
        "type Who = Annotated[str, Depends(who)]\n"
        "app = Cheema()\n"
        "@app.get('/a')\n"
        "def a(u: Who): return {'u': u}\n"
        "@app.get('/b')\n"
        "def b(u: Annotated[Who, 'meta']): return {'u': u}\n",
        namespace,
    )
    client = TestClient(namespace["app"])
    assert client.get("/a").json() == {"u": "me"}
    assert client.get("/b").json() == {"u": "me"}
