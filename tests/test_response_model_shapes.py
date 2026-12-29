"""``response_model`` around a model sends only the declared fields."""

import dataclasses
import sqlite3
from typing import Annotated, Generic, Literal, Optional, TypedDict, TypeVar, Union

import pytest

from cheema import APIRouter, Cheema, JSONResponse, Model, NDJSONResponse, field
from cheema.testing import TestClient


class Out(Model):
    id: int
    name: str


class Team(Model):
    lead: Out
    members: list[Out]


class Node(Model):
    id: int
    children: list["Node"]


class Cat(Model):
    kind: Literal["cat"]
    lives: int


class Dog(Model):
    kind: Literal["dog"]
    name: str


T = TypeVar("T")


class Page(Model, Generic[T]):
    items: list[T]
    total: int


@dataclasses.dataclass
class Record:
    id: int


class Typed(TypedDict):
    id: int


ROW = {"id": 1, "name": "a", "password": "x"}
CLEAN = {"id": 1, "name": "a"}


def get(model, value, **kwargs):
    app = Cheema(**kwargs.pop("app", {}))
    app.get("/x", response_model=model, **kwargs)(lambda: value)
    return TestClient(app).get("/x")


@pytest.mark.parametrize(
    "model, value, expected",
    [
        (list[Out], [ROW, ROW], [CLEAN, CLEAN]),
        (Optional[Out], ROW, CLEAN),
        (Optional[Out], None, None),
        (Out | None, ROW, CLEAN),
        (list[Out | None], [ROW, None], [CLEAN, None]),
        (dict[str, Out], {"a": ROW}, {"a": CLEAN}),
        (list[Team], [{"lead": ROW, "members": [ROW], "secret": 1}], [{"lead": CLEAN, "members": [CLEAN]}]),
        (
            list[Node],
            [{"id": 1, "x": 1, "children": [{"id": 2, "x": 1, "children": []}]}],
            [{"id": 1, "children": [{"id": 2, "children": []}]}],
        ),
        (
            list[Annotated[Union[Cat, Dog], field(discriminator="kind")]],
            [{"kind": "cat", "lives": 9, "name": "z"}],
            [{"kind": "cat", "lives": 9}],
        ),
        # Without a discriminator, a key that any member declares is kept.
        (list[Cat | Dog], [{"kind": "cat", "lives": 9, "name": "z", "secret": 1}], [{"kind": "cat", "lives": 9, "name": "z"}]),
        (Page[Out], {"items": [ROW], "total": 1, "secret": 1}, {"items": [CLEAN], "total": 1}),
        (list[Record], [ROW], [{"id": 1}]),
        (Record, ROW, {"id": 1}),
        (list[Typed], [ROW], [{"id": 1}]),
        # Values are not validated or converted.
        (list[Out], [{"id": "not a number"}], [{"id": "not a number"}]),
        # A plain dict among the choices allows any keys.
        (Out | dict, ROW, ROW),
    ],
)
def test_only_declared_keys_are_sent(model, value, expected):
    response = get(model, value)
    assert response.status_code == 200
    assert response.json() == expected


def test_inherited_fields_are_kept_in_lists():
    class Base(Model):
        id: int

    class Child(Base):
        name: str

    assert get(list[Child], [ROW]).json() == [CLEAN]


def test_the_reply_keeps_its_outer_shape():
    assert get(list[Out], (ROW,)).json() == {"ok": True, "result": [CLEAN]}
    assert get(Optional[Record], Record(1)).json() == {"ok": True, "result": {"id": 1}}


def test_raw_responses_are_left_alone():
    assert get(list[Out], JSONResponse([ROW])).json() == [ROW]


def test_opt_out():
    assert get(list[Out], [ROW], app={"filter_response_containers": False}).json() == [ROW]


def test_warns_when_no_key_matches(caplog):
    assert get(list[Out], [{"ID": 1}]).json() == [{}]
    assert "removed every key" in caplog.text


def test_router_routes_are_filtered():
    router = APIRouter(prefix="/r")

    @router.get("/x", response_model=list[Out])
    def rows():
        return [ROW]

    app = Cheema()
    app.include_router(router)
    assert TestClient(app).get("/r/x").json() == [CLEAN]


def test_streamed_rows_are_filtered():
    assert get(list[Out], [ROW], response_class=NDJSONResponse).text.strip() == '{"id":1,"name":"a"}'
    app = Cheema()
    app.get("/x", response_model=list[Out], response_class=NDJSONResponse)(lambda: (row for row in [ROW]))
    assert TestClient(app).get("/x").text.strip() == '{"id":1,"name":"a"}'


def test_table_columns_are_filtered():
    app = Cheema()

    @app.get("/x", response_model=list[Out])
    def rows():
        db = sqlite3.connect(":memory:", check_same_thread=False)
        return db.execute(
            "with recursive n(i) as (select 1 union all select i + 1 from n where i < 1200) "
            "select i as id, 'a' as name, 'x' as password from n"
        )

    client = TestClient(app)
    body = client.get("/x").json()
    assert len(body) == 1200 and body[0] == CLEAN
    lines = client.get("/x", headers={"accept": "text/csv"}).text.splitlines()
    assert lines[:2] == ["id,name", "1,a"] and len(lines) == 1201


def test_openapi_has_a_schema_for_wrapped_models():
    app = Cheema()
    app.get("/many", response_model=list[Out])(lambda: [])
    app.get("/maybe", response_model=Optional[Out])(lambda: None)
    app.get("/map", response_model=dict[str, Out])(lambda: {})
    app.get("/plain", response_model=list[str])(lambda: [])
    paths = app.openapi()["paths"]

    def schema(path):
        return paths[path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]

    ref = {"$ref": "#/components/schemas/Out"}
    assert schema("/many") == {"type": "array", "items": ref}
    assert schema("/maybe") == {"nullable": True, "allOf": [ref]}
    assert schema("/map") == {"type": "object", "additionalProperties": ref}
    assert "content" not in paths["/plain"]["get"]["responses"]["200"]
    assert "Out" in app.openapi()["components"]["schemas"]


def test_return_annotation_is_ignored_by_default():
    app = Cheema()

    @app.get("/x")
    def one() -> Out:
        return ROW

    assert TestClient(app).get("/x").json() == ROW


def test_return_annotation_when_switched_on():
    app = Cheema(response_model_from_annotation=True)

    @app.get("/one")
    def one() -> Out:
        return ROW

    @app.get("/many")
    def many() -> "list[Out]":
        return [ROW]

    @app.get("/raw")
    def raw() -> Out:
        return JSONResponse(ROW)

    @app.get("/plain")
    def plain() -> dict:
        return ROW

    @app.get("/explicit", response_model=Record)
    def explicit() -> Out:
        return ROW

    client = TestClient(app)
    assert client.get("/one").json() == CLEAN
    assert client.get("/many").json() == [CLEAN]
    assert client.get("/raw").json() == ROW
    assert client.get("/plain").json() == ROW
    assert client.get("/explicit").json() == {"id": 1}
    assert app.openapi()["paths"]["/many"]["get"]["responses"]["200"]["content"]


def test_pydantic_models():
    pydantic = pytest.importorskip("pydantic")

    class User(pydantic.BaseModel):
        id: int
        hidden: str = pydantic.Field("", exclude=True)
        token: Optional[pydantic.SecretStr] = None

    class Stored(User):
        password: str

    stored = Stored(id=1, password="x")
    assert get(User, stored).json() == {"id": 1, "token": None}
    assert get(list[User], [stored]).json() == [{"id": 1, "token": None}]
    row = {"id": 1, "hidden": "h", "token": "t", "password": "x"}
    assert get(list[User], [row]).json() == [{"id": 1, "token": "**********"}]


def test_mcp_declares_no_output_schema_for_unvalidated_shapes():
    app = Cheema()
    mcp = app.add_mcp()

    @mcp.expose
    @app.get("/x", response_model=dict[str, Out])
    def rows():
        """Rows by key."""
        return {"a": ROW}

    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    reply = TestClient(app).post("/mcp", json=body, headers={"accept": "application/json, text/event-stream"})
    (tool,) = reply.json()["result"]["tools"]
    assert "outputSchema" not in tool
