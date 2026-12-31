"""Routes and request models in modules with postponed annotations (PEP 563 / 649).

The future import below is the point of this file: do not remove it.
"""

from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, NotRequired, TypedDict

import pytest

from cheema import (
    APIRouter,
    AsyncTestClient,
    Cheema,
    Depends,
    Model,
    Query,
    Request,
    TestClient,
    WebSocket,
    field,
)

if TYPE_CHECKING:
    from decimal import Context


class Tag(Model):
    label: str


class SignUp(Model):
    email: Annotated[str, field(min_len=3)]
    age: int
    tags: list[Tag]
    referrer: Node | None = None


class Node(Model):
    value: int
    children: list["Node"] | None = None


@dataclass
class Base:
    id: int


@dataclass
class Item(Base):
    price: float


class Options(TypedDict):
    count: int
    note: NotRequired[str]


def paging(limit: int = 10) -> int:
    return limit


def _app() -> Cheema:
    app = Cheema()

    @app.post("/signup")
    def signup(body: SignUp):
        return {"age": body.age, "tag": body.tags[0].label}

    @app.post("/node")
    def node(body: Node):
        return {"child": body.children[0].value}

    @app.post("/item")
    def item(body: Item):
        return {"id": body.id, "price": body.price}

    @app.post("/options")
    def options(body: Options):
        return body

    @app.get("/query")
    def query(request: Request, n: int, flag: bool = False, ids: list[int] = Query(default=[])):
        return {"n": n, "flag": flag, "ids": ids, "path": request.path}

    @app.get("/dep")
    def dep(limit: int = Depends(paging)):
        return {"limit": limit}

    return app


def test_model_body_is_validated():
    client = TestClient(_app())
    res = client.post("/signup", json={"email": "a@b.c", "age": 3, "tags": [{"label": "x"}]})
    assert res.status_code == 200
    assert res.json() == {"age": 3, "tag": "x"}

    res = client.post("/signup", json={"email": "a", "age": 3, "tags": []})
    assert res.status_code == 422
    assert res.json()["detail"]["errors"][0]["loc"] == ["body", "email"]

    res = client.post("/signup", json={"email": "a@b.c", "age": "3", "tags": []})
    assert res.status_code == 422
    assert res.json()["detail"]["errors"][0]["loc"] == ["body", "age"]


def test_self_referencing_model():
    client = TestClient(_app())
    assert client.post("/node", json={"value": 1, "children": [{"value": 2}]}).json() == {"child": 2}
    assert client.post("/node", json={"value": 1, "children": [{"value": "2"}]}).status_code == 422


def test_dataclass_and_typed_dict_bodies():
    client = TestClient(_app())
    assert client.post("/item", json={"id": 1, "price": 2}).json() == {"id": 1, "price": 2.0}
    assert client.post("/item", json={"id": "1", "price": 2}).status_code == 422
    assert client.post("/options", json={"count": 1}).status_code == 200
    assert client.post("/options", json={"note": "n"}).status_code == 422
    assert client.post("/options", json={"count": "1"}).status_code == 422


def test_query_and_dependency_parameters_are_converted():
    client = TestClient(_app())
    res = client.get("/query?n=5&flag=true&ids=1&ids=2")
    assert res.json() == {"n": 5, "flag": True, "ids": [1, 2], "path": "/query"}
    assert client.get("/query?n=five").status_code == 422
    assert client.get("/dep?limit=7").json() == {"limit": 7}


def test_openapi_uses_resolved_types():
    spec = TestClient(_app()).get("/openapi.json").json()
    schemas = spec["components"]["schemas"]
    assert schemas["SignUp"]["properties"]["age"] == {"type": "integer"}
    assert schemas["SignUp"]["properties"]["email"] == {"type": "string", "minLength": 3}
    assert schemas["Item"]["properties"]["price"] == {"type": "number"}
    assert schemas["Options"]["required"] == ["count"]
    children = schemas["Node"]["properties"]["children"]
    assert children["items"] == {"$ref": "#/components/schemas/Node"}
    params = {p["name"]: p["schema"] for p in spec["paths"]["/query"]["get"]["parameters"]}
    assert params["n"] == {"type": "integer"}


def test_types_local_to_a_factory_through_a_router():
    def factory() -> Cheema:
        class Inner(Model):
            size: int

        class Outer(Model):
            inner: Inner

        def offset(start: Start = 0):
            return start

        Start = int
        router = APIRouter(prefix="/api")

        @router.post("/outer", response_model=Outer)
        def create(body: Outer, start: int = Depends(offset)):
            return {"inner": {"size": body.inner.size + start}}

        app = Cheema()
        app.include_router(router)
        return app

    client = TestClient(factory())
    assert client.post("/api/outer?start=1", json={"inner": {"size": 1}}).json() == {"inner": {"size": 2}}
    assert client.post("/api/outer", json={"inner": {"size": "1"}}).status_code == 422


def test_websocket_parameters_are_converted():
    app = Cheema()

    @app.websocket("/ws/{room}")
    async def room_socket(ws: WebSocket, room: int):
        await ws.accept()
        await ws.send_json({"room": room + 1})

    async def scenario():
        async with AsyncTestClient(app) as client:
            ws = await client.websocket_connect("/ws/4")
            assert await ws.receive_json() == {"room": 5}
            await ws.close()

    asyncio.run(scenario())


def test_type_checking_only_annotation_warns_and_keeps_the_others():
    app = Cheema()

    @app.get("/hint")
    def hint(n: int, context: Context = None) -> Context:
        return {"n": n}

    # Warned when the app is first used: until then the class could still be defined further down.
    with pytest.warns(UserWarning, match="'context'"):
        assert TestClient(app).get("/hint?n=2").json() == {"n": 2}


@pytest.mark.skipif(sys.version_info < (3, 14), reason="deferred annotations are Python 3.14+")
def test_deferred_annotations_with_undefined_return_type():
    source = """
from cheema import Cheema
app = Cheema()

@app.get("/x")
def x(n: int) -> OnlyForTypeCheckers:
    return {"n": n}
"""
    namespace: dict = {"__name__": "deferred"}
    exec(compile(source, "deferred", "exec", dont_inherit=True), namespace)
    assert TestClient(namespace["app"]).get("/x?n=3").json() == {"n": 3}
