"""The OpenAPI document: valid for its version, and true to what the routes take and send."""
import dataclasses
import enum
import json
import logging
import re
from collections import deque
from datetime import date, datetime
from decimal import Decimal
from typing import (
    Annotated,
    Any,
    Generic,
    Literal,
    Mapping,
    Optional,
    Required,
    Sequence,
    TypedDict,
    TypeVar,
    Union,
)
from uuid import UUID

import pytest

from cheema import (
    BackgroundTasks,
    Body,
    Cheema,
    Cookie,
    Depends,
    File,
    Form,
    Header,
    Model,
    Query,
    TestClient,
    UploadFile,
    WebSocket,
    field,
)
from cheema.testing import MCPTestClient

# -- a validator for the parts of OpenAPI that Cheema writes ------------------------------------

KEYS_30 = set(
    "title multipleOf maximum exclusiveMaximum minimum exclusiveMinimum maxLength minLength pattern maxItems minItems uniqueItems "
    "maxProperties minProperties required enum type not allOf oneOf anyOf items properties additionalProperties description format "
    "default nullable discriminator readOnly writeOnly xml externalDocs example deprecated".split()
)
TYPES = {"string", "number", "integer", "boolean", "array", "object"}
OPERATION = set("tags summary description externalDocs operationId parameters requestBody responses callbacks deprecated security servers".split())
METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}


def problems(doc):
    """What is wrong with an OpenAPI 3.0.3 or 3.1.0 document."""
    found = []
    newer = doc["openapi"] == "3.1.0"
    schemas = doc["components"]["schemas"]

    def refer(ref, at):
        assert ref.startswith("#/"), ref
        node = doc
        for key in ref[2:].split("/"):
            if not isinstance(node, dict) or key not in node:
                found.append(f"{at}: {ref} leads nowhere")
                return
            node = node[key]

    def schema(s, at):
        if isinstance(s, bool) and newer:
            return
        if not isinstance(s, dict):
            found.append(f"{at}: {s!r} is not a schema")
            return
        if "$ref" in s:
            refer(s["$ref"], at)
            if not newer and len(s) > 1:
                found.append(f"{at}: keys beside $ref")
        kinds = s.get("type")
        if newer:
            kinds = kinds if isinstance(kinds, list) else [kinds] if kinds is not None else []
            bad = [k for k in kinds if k not in TYPES | {"null"}]
            bad += [k for k in ("nullable", "definitions") if k in s]
            bad += [k for k in ("exclusiveMinimum", "exclusiveMaximum") if isinstance(s.get(k), bool)]
        else:
            bad = [k for k in s if k not in KEYS_30 | {"$ref"} and not k.startswith("x-")]
            bad += [] if kinds is None or kinds in TYPES else [kinds]
            bad += [k for k in ("exclusiveMinimum", "exclusiveMaximum") if k in s and not isinstance(s[k], bool)]
            if kinds == "array" and "items" not in s:
                bad.append("array without items")
        found.extend(f"{at}: {b!r} in {s}" for b in bad)
        for name in s.get("required", []):
            if name not in s.get("properties", {name: 1}):
                found.append(f"{at}: requires {name}, which it doesn't have")
        nullable = s.get("nullable") or (isinstance(s.get("type"), list) and "null" in s["type"])
        if nullable and "enum" in s and None not in s["enum"]:
            found.append(f"{at}: null is not one of {s['enum']}")
        if "discriminator" in s:
            for target in s["discriminator"].get("mapping", {}).values():
                refer(target, at)
                if {"$ref": target} not in s["oneOf"]:
                    found.append(f"{at}: {target} is not a choice")
        for name, part in {**s.get("properties", {}), **s.get("$defs", {})}.items():
            schema(part, f"{at}.{name}")
        for key in ("items", "not", "additionalProperties"):
            if key in s and not (key == "additionalProperties" and isinstance(s[key], bool)):
                schema(s[key], f"{at}[{key}]")
        for key in ("allOf", "anyOf", "oneOf", "prefixItems"):
            if key in s and not s[key]:
                found.append(f"{at}: empty {key}")
            for part in s.get(key, []):
                schema(part, f"{at}[{key}]")

    def content(c, at):
        for media, value in c.items():
            if "schema" in value:
                schema(value["schema"], f"{at} {media}")

    def operation(o, path, at):
        found.extend(f"{at}: key {k}" for k in o if k not in OPERATION and not k.startswith("x-"))
        names = set()
        for param in o.get("parameters", []):
            if "$ref" in param:
                refer(param["$ref"], at)
                param = doc["components"]["parameters"][param["$ref"].rsplit("/", 1)[1]]
            key = (param["in"], param["name"])
            if key in names or key[0] not in ("query", "header", "path", "cookie"):
                found.append(f"{at}: parameter {key}")
            names.add(key)
            schema(param["schema"], f"{at} {key}")
        if {n for where, n in names if where == "path"} != set(re.findall(r"{([^{}$]*)}", path)):
            found.append(f"{at}: path parameters {names}")
        content(o.get("requestBody", {"content": {}})["content"], at)
        if not o["responses"]:
            found.append(f"{at}: no responses")
        for code, response in o["responses"].items():
            if not re.fullmatch(r"[1-5](\d\d|XX)|default", code) or "description" not in response:
                found.append(f"{at}: response {code}")
            content(response.get("content", {}), f"{at} {code}")
            for header in response.get("headers", {}).values():
                schema(header["schema"], f"{at} {code} header")

    def item(path, value, at):
        for method, o in value.items():
            if method in METHODS:
                operation(o, path, f"{method} {at}")
            else:
                found.append(f"{at}: {method}")

    for path, value in doc["paths"].items():
        item(path, value, path)
    for name, value in doc.get("webhooks" if newer else "x-webhooks", {}).items():
        item("", value, name)
    allowed = {"openapi", "info", "servers", "paths", "components", "security", "tags", "externalDocs"} | ({"webhooks"} if newer else set())
    found.extend(f"key {k}" for k in doc if k not in allowed and not k.startswith("x-"))
    for name, value in schemas.items():
        if not re.fullmatch(r"[A-Za-z0-9._-]+", name):
            found.append(f"schema name {name}")
        schema(value, name)
    json.dumps(doc)
    return found


# -- an app with many types ----------------------------------------------------------------------


class Color(enum.Enum):
    RED = "red"
    BLUE = "blue"


class Inner(Model):
    n: int = field(gt=0, lt=10)


class Cat(Model):
    kind: Literal["cat"]
    lives: int


class Dog(Model):
    kind: Literal["dog"]
    good: bool


class Node(Model):
    name: str
    children: list["Node"] = None


@dataclasses.dataclass
class Point:
    x: float
    y: Optional[float] = None
    made: int = dataclasses.field(init=False, default=0)


class Row(TypedDict, total=False):
    id: Required[int]
    note: Optional[str]
    pet: Cat


class Everything(Model):
    text: str = field(min_len=1, max_len=5, regex="^a")
    number: Annotated[int, field(ge=1, le=5)]
    money: Decimal
    day: date
    moment: datetime
    id: UUID
    color: Color
    maybe_color: Optional[Color] = None
    choice: Optional[Literal["a", "b"]] = None
    meta: dict
    counts: dict[str, int]
    mapping: Mapping[str, Inner]
    items: list
    many: list[Inner] = field(min_items=1)
    tags: set[str]
    frozen: frozenset[int]
    queue: deque[int]
    pair: tuple[int, str]
    tail: tuple[int, ...]
    both: tuple[int, int]
    seq: Sequence[int]
    anything: Any
    obj: object
    either: int | float
    maybe: Optional[int] = None
    maybe_either: Union[int, str, None] = None
    maybe_inner: Optional[Inner] = None
    maybes: list[Optional[int]] = None
    pet: Union[Cat, Dog] = field(discriminator="kind")
    maybe_pet: Optional[Union[Cat, Dog]] = field(discriminator="kind")
    node: Node
    point: Point
    row: Row
    raw: bytes


class Filters(Model):
    size: int = 10
    sort_by: Optional[str] = None


def everything(version="3.0.3", **kw):
    app = Cheema(openapi_version=version, **kw)
    hook = {"event": {"post": {"requestBody": {"content": {"application/json": {"schema": {"type": "string", "nullable": True}}}}, "responses": {"200": {"description": "ok"}}}}}

    async def page(limit: int = Query(gt=0, default=1), token: Optional[str] = Header(default=None)):
        return limit

    async def reader(extra: Inner):
        return extra

    @app.post("/everything/{pid:int}", response_model=Everything, webhooks=hook)
    async def one(pid: int, body: Everything, q: Union[int, str] = Query(default=1), tags: set[str] = Query(default=None), sid: str = Cookie(default=""), p=Depends(page)):
        """One."""
        return body

    @app.post("/form")
    async def form(name: str = Form(min_length=2), files: list[UploadFile] = File(), at: Optional[int] = Form(default=None)):
        return 1

    @app.post("/bodies", response_model=list[Everything], responses={200: {"description": "mine", "headers": {"x-total": {"schema": {"type": "integer", "exclusiveMinimum": 0}}}}})
    async def bodies(a: Inner, b: Point, c: int = Body(gt=3), d=Depends(reader)):
        return []

    @app.get("/filters", response_model=dict[str, Optional[Node]])
    async def filters(f: Filters = Query(), x_request_id: str = Header()):
        return {}

    @app.put("/row", response_model=Union[Cat, Dog, None])
    async def row(r: Row):
        return None

    @app.get("/rows", response_model=Point)
    async def rows():
        yield 1

    @app.websocket("/ws")
    async def ws(w: WebSocket, x_token: str = Header()):
        pass

    return app


def pydantic_app(version="3.0.3"):
    pydantic = pytest.importorskip("pydantic")
    T = TypeVar("T")

    class Sub(pydantic.BaseModel):
        z: int = pydantic.Field(gt=1, description="depth")

    class Tree(pydantic.BaseModel):
        kids: list["Tree"] = []
        sub: Optional[Sub] = None

    Tree.model_rebuild(_types_namespace={"Tree": Tree, "Sub": Sub})

    class Page(pydantic.BaseModel, Generic[T]):
        items: list[T]

    class One(pydantic.BaseModel):
        class Item(pydantic.BaseModel):
            a: int

        i: Item

    class Two(pydantic.BaseModel):
        class Item(pydantic.BaseModel):
            b: str

        i: Item
        note: Optional[str] = pydantic.Field(None, examples=["x"])

    class C(pydantic.BaseModel):
        kind: Literal["c"] = "c"

    class D(pydantic.BaseModel):
        kind: Literal["d"] = "d"
        pair: tuple[int, str] = (1, "a")
        limits: dict[Annotated[str, pydantic.Field(pattern="^a")], int] = {}

    class Pet(pydantic.BaseModel):
        pet: Union[C, D] = pydantic.Field(discriminator="kind")
        sub: Annotated[Sub, pydantic.Field(description="with a note")]
        opt: Optional[Literal["a", "b"]] = None

    class Holder(Model):
        sub: Sub
        subs: list[Sub] = None
        maybe: Optional[Tree] = None

    app = Cheema(openapi_version=version)
    for number, (body, reply) in enumerate([(Sub, Sub), (Tree, Tree), (Page[Sub], Page[int]), (One, list[One]), (Two, Two), (Pet, Pet), (Holder, Holder), (Two.Item, One.Item)]):
        def handler(b):
            return b

        handler.__annotations__ = {"b": body}
        app.post(f"/{number}", name=f"h{number}", response_model=reply)(handler)
    return app


@pytest.mark.parametrize("version", ["3.0.3", "3.1.0"])
@pytest.mark.parametrize("make", [everything, pydantic_app])
def test_the_document_is_valid(make, version):
    doc = make(version).openapi()
    assert doc["openapi"] == version
    assert problems(doc) == []
    assert json.dumps(doc) == json.dumps(make(version).openapi())  # and the same every time


def test_problem_details_and_reused_parameters_are_valid_too():
    app = everything(problem_details=True)
    app.set_openapi_reuse_parameters()
    assert problems(app.openapi()) == []


@pytest.mark.parametrize("version", ["3.0.3", "3.1.0"])
def test_mcp_tool_schemas_are_json_schema(version):
    app = everything(version)
    mcp = app.add_mcp("/mcp", allow_writes=True)
    handler = next(r.handler for r in app._routes if r.name == "one")
    mcp.expose()(handler)
    tool = MCPTestClient(app).list_tools()[0]
    schemas = [tool["inputSchema"], tool["outputSchema"]]
    for schema in schemas:
        text = json.dumps(schema)
        assert "nullable" not in text and "#/components/schemas/" not in text.replace('"mapping": {"cat": "#/components/schemas/Cat", "dog": "#/components/schemas/Dog"}', "")
        for name in set(re.findall(r'"\$ref": "#/\$defs/([^"]+)"', text)):
            assert name in schema["$defs"]
    assert '"exclusiveMinimum": 0' in json.dumps(schemas) and '"exclusiveMinimum": true' not in json.dumps(schemas)
    jsonschema = pytest.importorskip("jsonschema")
    for schema in schemas:
        jsonschema.Draft202012Validator.check_schema(schema)
    check = jsonschema.Draft202012Validator(schemas[0])
    assert check.is_valid({"pid": 1, "limit": 1, "body": GOOD})
    assert not check.is_valid({"pid": 1, "limit": 0, "body": GOOD})
    assert not check.is_valid({"pid": 1, "body": {**GOOD, "meta": "text"}})


GOOD = {
    "text": "a", "number": 1, "money": "1.5", "day": "2026-01-01", "moment": "2026-01-01T00:00:00", "id": "0" * 32, "color": "red", "maybe_color": None,
    "choice": None, "meta": {"a": [1]}, "counts": {"a": 1}, "mapping": {"a": {"n": 1}}, "items": [1, "a"], "many": [{"n": 1}], "tags": ["a"], "frozen": [1],
    "queue": [1], "pair": [1, "a"], "tail": [1, 2, 3], "both": [1, 2], "seq": [1], "anything": 5, "obj": [None], "either": 1, "maybe": None, "maybe_either": None,
    "maybe_inner": None, "maybes": [1, None], "pet": {"kind": "cat", "lives": 9}, "maybe_pet": None, "node": {"name": "a", "children": []}, "point": {"x": 1},
    "row": {"id": 1}, "raw": "x",
}


# -- single things ---------------------------------------------------------------------------------


def operation(handler, version="3.0.3", path="/x", method="post", **kw):
    app = Cheema(openapi_version=version)
    getattr(app, method)(path, **kw)(handler)
    return app.openapi()["paths"][path][method], app


def props(tp, version="3.0.3"):
    model = type("M", (Model,), {"__annotations__": {"f": tp}, "__module__": __name__})

    def handler(b):
        return b

    handler.__annotations__ = {"b": model}
    _, app = operation(handler, version)
    return app.openapi()["components"]["schemas"]["M"]["properties"]["f"]


@pytest.mark.parametrize(
    "tp, schema",
    [
        (dict, {"type": "object"}),
        (dict[str, int], {"type": "object", "additionalProperties": {"type": "integer"}}),
        (Mapping[str, Any], {"type": "object", "additionalProperties": {}}),
        (list, {"type": "array", "items": {}}),
        (set[str], {"type": "array", "items": {"type": "string"}}),
        (tuple[int, str], {"type": "array", "items": {"anyOf": [{"type": "integer"}, {"type": "string"}]}, "minItems": 2, "maxItems": 2}),
        (tuple[int, ...], {"type": "array", "items": {"type": "integer"}}),
        (Any, {}),
        (object, {}),
        (int | float, {"anyOf": [{"type": "integer"}, {"type": "number"}]}),
        (Optional[str], {"type": "string", "nullable": True}),
        (Optional[Inner], {"type": "object", "properties": {"n": {"type": "integer", "minimum": 0, "exclusiveMinimum": True, "maximum": 10, "exclusiveMaximum": True}}, "required": ["n"], "nullable": True}),
        (Optional[Color], {"type": "string", "enum": ["red", "blue", None], "nullable": True}),
        # As before.
        (str, {"type": "string"}),
        (bytes, {"type": "string", "format": "binary"}),
        (list[int], {"type": "array", "items": {"type": "integer"}}),
        (Literal["a", "b"], {"type": "string", "enum": ["a", "b"]}),
        (type("Email", (str,), {}), {"type": "string"}),
    ],
    ids=str,
)
def test_field_types(tp, schema):
    assert props(tp) == schema


def test_null_in_31():
    assert props(Optional[str], "3.1.0") == {"type": ["string", "null"]}
    assert props(Annotated[int, field(gt=0)], "3.1.0") == {"type": "integer", "exclusiveMinimum": 0}


def test_a_schema_outside_a_document_is_as_before():
    """Forms an agent's user fills in are made from it, and they can't hold ``null``."""
    class M(Model):
        a: Optional[Literal["x", "y"]] = None
        b: Any = None
        c: Optional[int] = None

    assert M.schema()["properties"] == {"a": {"type": "string", "enum": ["x", "y"]}, "b": {"type": "string"}, "c": {"type": "integer"}}


def test_webhooks_have_a_place_in_each_version():
    assert "x-webhooks" in everything().openapi() and "webhooks" not in everything().openapi()
    assert "webhooks" in everything("3.1.0").openapi() and "x-webhooks" not in everything("3.1.0").openapi()


def test_examples_that_look_like_a_schema_are_left_alone():
    example = {"value": {"nullable": True, "name": "col", "schema": {"const": 1}}}

    def handler(b: dict = Body(example={"exclusiveMinimum": 3, "$ref": "x"})):
        return b

    for version in ("3.0.3", "3.1.0"):
        media = operation(handler, version, examples={"request": {"e": example}})[0]["requestBody"]["content"]["application/json"]
        assert media["examples"]["e"] == example
        assert media["example"] == {"exclusiveMinimum": 3, "$ref": "x"}


def test_a_header_is_documented_under_the_name_that_is_read():
    async def dep(x_from_dep: str = Header()):
        return x_from_dep

    def handler(x_token: str = Header(), other: str = Header(alias="X_Other"), d=Depends(dep), plain_q: str = "a"):
        return [x_token, other, d]

    doc, app = operation(handler, method="get")
    names = {p["name"]: p["in"] for p in doc["parameters"]}
    assert names == {"x-token": "header", "X-Other": "header", "x-from-dep": "header", "plain_q": "query"}
    assert TestClient(app).get("/x", headers={n: "1" for n, where in names.items() if where == "header"}).json() == ["1", "1", "1"]


class A(Model):
    x: int


class B(Model):
    y: int


async def reads_a(a: A):
    return a


async def reads_b(b: B, tasks: BackgroundTasks):
    return b


async def reads_number(c: int = Body()):
    return c


async def reads_raw(raw: bytes = Body(media_type="application/octet-stream")):
    return raw


REF_A, REF_B = {"$ref": "#/components/schemas/A"}, {"$ref": "#/components/schemas/B"}


def one(a: A):
    return [a]


def embedded(a: A = Body(embed=True)):
    return [a]


def two(a: A, b: B):
    return [a, b]


def model_and_number(a: A, c: int = Body(gt=1)):
    return [a, c]


def renamed(a: A, c: int = Body(alias="count")):
    return [a, c]


def not_embedded(a: A = Body(embed=False), c: int = Body()):
    return [a, c]


def one_in_dependency(a=Depends(reads_a)):
    return [a]


def same_in_dependency(a: A, d=Depends(reads_a)):
    return [a]


def another_in_dependency(a: A, b=Depends(reads_b)):
    return [a, b]


def key_in_dependency(a: A, b: B, c=Depends(reads_number)):
    return [a, b, c]


def raw_in_dependency(r=Depends(reads_raw)):
    return []


def unknown(b=Body()):
    return b


NUMBER = {"type": "integer", "minimum": 1, "exclusiveMinimum": True}


def keys(required=None, **parts):
    return {"type": "object", "properties": parts, "required": required or list(parts)}


@pytest.mark.parametrize(
    "handler, schema, good, reply",
    [
        (one, REF_A, {"x": 1}, [{"x": 1}]),
        (embedded, keys(a=REF_A), {"a": {"x": 1}}, [{"x": 1}]),
        (two, keys(a=REF_A, b=REF_B), {"a": {"x": 1}, "b": {"y": 2}}, [{"x": 1}, {"y": 2}]),
        (model_and_number, keys(a=REF_A, c=NUMBER), {"a": {"x": 1}, "c": 2}, [{"x": 1}, 2]),
        (renamed, keys(a=REF_A, count={"type": "integer"}), {"a": {"x": 1}, "count": 2}, [{"x": 1}, 2]),
        (not_embedded, {"allOf": [REF_A, keys(c={"type": "integer"})]}, {"x": 1, "c": 2}, [{"x": 1}, 2]),
        (one_in_dependency, REF_A, {"x": 1}, [{"x": 1}]),
        (same_in_dependency, REF_A, {"x": 1}, [{"x": 1}]),
        (another_in_dependency, {"allOf": [REF_A, REF_B]}, {"x": 1, "y": 2}, [{"x": 1}, {"y": 2}]),
        (key_in_dependency, keys(a=REF_A, b=REF_B, c={"type": "integer"}), {"a": {"x": 1}, "b": {"y": 2}, "c": 3}, [{"x": 1}, {"y": 2}, 3]),
        (unknown, {}, {"z": 1}, {"z": 1}),
    ],
    ids=lambda v: getattr(v, "__name__", None),
)
def test_the_body_documented_is_the_one_taken(handler, schema, good, reply):
    doc, app = operation(handler)
    assert doc["requestBody"] == {"required": True, "content": {"application/json": {"schema": schema}}}
    assert "parameters" not in doc
    assert TestClient(app).post("/x", json=good).json() == reply
    assert problems(app.openapi()) == []


def test_raw_bytes_read_by_a_dependency_are_not_documented():
    """A tool for an agent can send JSON only, so such a route would no longer start as one."""
    assert "requestBody" not in operation(raw_in_dependency)[0]


def test_a_tool_can_send_several_bodies():
    app = Cheema()
    mcp = app.add_mcp("/mcp", allow_writes=True)

    @mcp.expose()
    @app.post("/two")
    async def both(a: A, b: B):
        """Two bodies."""
        return {"x": a.x, "y": b.y}

    client = MCPTestClient(app)
    assert client.list_tools()[0]["inputSchema"]["properties"]["body"]["required"] == ["a", "b"]
    assert client.call_tool("both", {"body": {"a": {"x": 1}, "b": {"y": 2}}})["structuredContent"] == {"x": 1, "y": 2}


def test_what_responses_says_about_success_is_kept():
    mine = {200: {"description": "mine", "headers": {"X-Total": {"schema": {"type": "integer"}}}, "content": {"application/json": {"example": {"x": 1}}}}}
    for model, schema in ((A, REF_A), (list[A], {"type": "array", "items": REF_A})):
        ok = operation(lambda: 1, method="get", response_model=model, responses=mine)[0]["responses"]["200"]
        assert ok == {**mine[200], "content": {"application/json": {"example": {"x": 1}, "schema": schema}}}
    own = {200: {"description": "mine", "content": {"application/json": {"schema": {"type": "string"}}}}}
    assert operation(lambda: 1, method="get", response_model=A, responses=own)[0]["responses"]["200"] == own[200]
    plain = operation(lambda: 1, method="get", response_model=A, response_description="An A")[0]["responses"]["200"]
    assert plain == {"description": "An A", "content": {"application/json": {"schema": REF_A}}}


def test_a_dict_shared_by_routes_is_not_changed():
    shared = {404: {"description": "nf"}}
    extra = {"responses": {"200": {"description": "x"}}}
    app = Cheema()
    app.get("/1", responses=shared, examples={"responses": {404: {"e": {"value": "only for /1"}}}})(lambda: 1)
    app.get("/2", responses=shared, openapi_extra=extra)(lambda: 1)
    paths = app.openapi()["paths"]
    assert "content" in paths["/1"]["get"]["responses"]["404"]
    assert list(paths["/2"]["get"]["responses"]) == ["200", "422", "500"]
    assert (shared, extra) == ({404: {"description": "nf"}}, {"responses": {"200": {"description": "x"}}})


def test_two_routes_on_one_documented_path(caplog):
    app = Cheema()
    app.get("/i/{id:int}", summary="by number")(lambda id: id)
    app.get("/i/{id}", summary="by name")(lambda id: id)
    app.delete("/i/{id}", summary="delete")(lambda id: id)
    with caplog.at_level(logging.WARNING, logger="cheema.events"):
        item = app.openapi()["paths"]["/i/{id}"]
    assert (item["get"]["summary"], item["delete"]["summary"]) == ("by number", "delete")
    assert [r for r in caplog.records if "openapi.route_left_out" in r.getMessage() or getattr(r, "event", "") == "openapi.route_left_out"]


def test_a_pydantic_reply_is_documented_by_the_names_sent():
    pydantic = pytest.importorskip("pydantic")

    class Part(pydantic.BaseModel):
        part_no: int = pydantic.Field(alias="partNo")

    class User(pydantic.BaseModel):
        user_id: int = pydantic.Field(alias="userId")
        parts: list[Part] = []
        plain: Optional[Sub_] = None

    class Aliased(pydantic.BaseModel):
        model_config = {"serialize_by_alias": True}
        user_id: int = pydantic.Field(alias="userId")

    app = Cheema()

    @app.post("/u", response_model=User)
    def u(b: User):
        return b

    @app.post("/l", response_model=list[User])
    def listed(b: User):
        return [b]

    @app.post("/a", response_model=Aliased)
    def a(b: Aliased):
        return b

    doc = app.openapi()
    schemas = doc["components"]["schemas"]
    client = TestClient(app)
    sent = {"userId": 1, "parts": [{"partNo": 2}]}
    for path, many in (("/u", False), ("/l", True), ("/a", False)):
        post = doc["paths"][path]["post"]
        reply = post["responses"]["200"]["content"]["application/json"]["schema"]
        reply = schemas[(reply["items"] if many else reply)["$ref"].rsplit("/", 1)[1]]
        got = client.post(path, json=sent).json()
        got = got[0] if many else got
        assert set(got) == set(reply["properties"])
        body = schemas[post["requestBody"]["content"]["application/json"]["schema"]["$ref"].rsplit("/", 1)[1]]
        assert "userId" in body["properties"]
    assert set(schemas["Part_reply"]["properties"]) == {"part_no"} and set(schemas["Part"]["properties"]) == {"partNo"}
    assert schemas["User_reply"]["properties"]["parts"]["items"] == {"$ref": "#/components/schemas/Part_reply"}
    assert "Sub__reply" not in schemas and "Aliased_reply" not in schemas
    assert problems(doc) == []


try:
    import pydantic as _pydantic

    class Sub_(_pydantic.BaseModel):
        z: int
except ImportError:
    Sub_ = Any


def test_pydantic_models_that_share_a_name():
    pytest.importorskip("pydantic")
    doc = pydantic_app().openapi()
    schemas = doc["components"]["schemas"]
    first, second = (schemas[name]["properties"]["i"]["$ref"].rsplit("/", 1)[1] for name in ("One", "Two"))
    assert (set(schemas[first]["properties"]), set(schemas[second]["properties"])) == ({"a"}, {"b"})
    body = doc["paths"]["/7"]["post"]["requestBody"]["content"]["application/json"]["schema"]["$ref"].rsplit("/", 1)[1]
    assert set(schemas[body]["properties"]) == {"b"}
    assert schemas["Tree"]["properties"]["kids"]["items"] == {"$ref": "#/components/schemas/Tree"}
    assert "Page_int_" in schemas


def test_a_model_keeps_its_name_from_a_pydantic_one():
    pydantic = pytest.importorskip("pydantic")

    class Holder(pydantic.BaseModel):
        class A(pydantic.BaseModel):
            other: str

        a: A

    app = Cheema()

    @app.post("/p")
    def p(b: Holder):
        return 1

    @app.post("/m")
    def m(b: A):
        return 1

    doc = app.openapi()
    name = doc["paths"]["/m"]["post"]["requestBody"]["content"]["application/json"]["schema"]["$ref"].rsplit("/", 1)[1]
    assert set(doc["components"]["schemas"][name]["properties"]) == {"x"}
    assert set(doc["components"]["schemas"]["A"]["properties"]) == {"other"}


def test_a_pydantic_model_with_a_type_json_schema_cannot_say():
    pydantic = pytest.importorskip("pydantic")

    class Odd:
        pass

    class Loose(pydantic.BaseModel):
        model_config = {"arbitrary_types_allowed": True}
        odd: Odd = None

    class Keeps(Model):
        loose: Loose = None

    def handler(b: Keeps):
        return 1

    _, app = operation(handler)
    assert app.openapi()["components"]["schemas"]["Loose"] == {"type": "object", "title": "Loose"}


def test_a_tool_promises_no_shape_for_replies_that_are_not_checked():
    app = Cheema()
    mcp = app.add_mcp("/mcp")

    @mcp.expose()
    @app.get("/many", response_model=dict[str, A], responses={200: {"description": "mine"}, 404: {"description": "none"}})
    async def many():
        """Many."""
        return {}

    assert "outputSchema" not in MCPTestClient(app).list_tools()[0]
