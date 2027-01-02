"""With ``validate_annotated=True``, ``Annotated`` plain values are checked in JSON bodies, wherever they are nested."""
from __future__ import annotations

import asyncio
import dataclasses
from datetime import date
from decimal import Decimal
from enum import Enum
from typing import (
    Annotated,
    Literal,
    NewType,
    NotRequired,
    Optional,
    Required,
    TypedDict,
    Union,
)

import pytest

from cheema import (
    Body,
    Cheema,
    Depends,
    Form,
    Model,
    Query,
    Request,
    SecurityPolicy,
    UploadFile,
    field,
)
from cheema.models import compile_type_validator, type_validator
from cheema.testing import AsyncTestClient, MCPTestClient, TestClient

UserId = NewType("UserId", int)


class Line(Model):
    qty: int


@dataclasses.dataclass
class Noted:
    count: Annotated[int, "how many"] = 1
    price: Annotated[int, field(gt=0)] = 1
    when: Annotated[date, "day"] = date(2026, 1, 1)


class Options(TypedDict, total=False):
    limit: Annotated[int, field(gt=0)]


class Payload(Model):
    noted: Noted = None
    options: Options = None
    ids: list[Annotated[int, field(gt=0)]] = None
    tags: dict[str, Annotated[str, field(max_len=2)]] = None
    code: Optional[Annotated[str, field(max_len=2)]] = None
    maybe: list[Annotated[Optional[int], field(gt=0)]] = None
    words: list[Annotated[Literal["x"], "doc"]] = None
    days: list[Annotated[date, "day"]] = None
    prices: list[Annotated[Decimal, "price"]] = None
    ratios: list[Annotated[float, field(multiple_of=0.1)]] = None


def echo_app() -> Cheema:
    """Answers with what the handler was given, type names included."""
    app = Cheema(validate_annotated=True)

    @app.post("/body")
    async def body(data: Payload):
        return {key: repr(value) for key, value in data.items() if key != "noted" and value is not None}

    @app.post("/noted")
    async def noted(data: Noted):
        return {"count": repr(data.count), "price": repr(data.price), "when": repr(data.when)}

    return app


@pytest.mark.parametrize(
    "payload, loc",
    [
        ({"noted": {"count": "many"}}, ["body", "noted", "count"]),
        ({"noted": {"price": -1}}, ["body", "noted", "price"]),
        ({"noted": {"when": "soon"}}, ["body", "noted", "when"]),
        ({"noted": {"count": None}}, ["body", "noted", "count"]),
        ({"options": {"limit": 0}}, ["body", "options", "limit"]),
        ({"ids": [1, -1]}, ["body", "ids", 1]),
        ({"ids": ["1"]}, ["body", "ids", 0]),
        ({"tags": {"a": "long"}}, ["body", "tags", "a"]),
        ({"code": "long"}, ["body", "code"]),
        ({"maybe": [-1]}, ["body", "maybe", 0]),
        ({"words": ["y"]}, ["body", "words", 0]),
        ({"days": ["soon"]}, ["body", "days", 0]),
        ({"prices": ["free"]}, ["body", "prices", 0]),
        ({"ratios": [True]}, ["body", "ratios", 0]),
    ],
)
def test_bad_value_is_refused(payload, loc):
    reply = TestClient(echo_app()).post("/body", json=payload)
    assert reply.status_code == 422, reply.text
    assert reply.json()["detail"]["errors"][0]["loc"][: len(loc)] == loc


@pytest.mark.parametrize(
    "payload",
    [
        {"options": {"limit": 1}},
        {"options": {}},
        {"ids": [1, 2]},
        {"tags": {"a": "ok"}},
        {"code": None},
        {"maybe": [None, 5]},
        {"words": ["x"]},
        {"days": ["2026-03-04"]},
        {"prices": [1.5, "2.50"]},
        {"ratios": [1, 0.3]},
    ],
)
def test_good_value_arrives_as_it_was_sent(payload):
    reply = TestClient(echo_app()).post("/body", json=payload)
    assert reply.status_code == 200, reply.text
    assert reply.json() == {key: repr(value) for key, value in payload.items() if value is not None}


def test_dataclass_fields_arrive_as_they_did_before():
    client = TestClient(echo_app())
    reply = client.post("/noted", json={"count": 2, "when": "2026-03-04"})
    assert reply.json() == {"count": "2", "price": "1", "when": "'2026-03-04'"}


def test_a_list_body_and_a_dependency_are_checked():
    app = Cheema(validate_annotated=True)

    async def read(data: Noted):
        return data.count

    @app.post("/list")
    async def many(ids: list[Annotated[int, field(gt=0)]] = Body()):
        return ids

    @app.post("/dep")
    async def dep(count: int = Depends(read)):
        return {"count": count}

    client = TestClient(app)
    assert client.post("/list", json=[1]).json() == [1]
    assert client.post("/list", json=[0]).status_code == 422
    assert client.post("/dep", json={"count": 3}).json() == {"count": 3}
    assert client.post("/dep", json={"count": "x"}).status_code == 422


def test_what_the_option_leaves_alone():
    """Each of these would change what handlers get, or refuse what works today."""

    class Wrapped(Model):
        user: UserId = None
        lines: list[Annotated[Line, "a line"]] = None
        either: list[Union[Annotated[int, "n"], date]] = None

    app = Cheema(validate_annotated=True)

    @app.post("/w")
    async def w(data: Wrapped):
        return {"user": data.user, "lines": data.lines, "either": [repr(v) for v in data.either or []]}

    client = TestClient(app)
    payload = {"user": "5", "lines": [{"qty": "x"}], "either": ["2026-01-02"]}
    assert client.post("/w", json=payload).json() == {**payload, "either": ["'2026-01-02'"]}


def test_text_values_are_left_as_before():
    class Fields(Model):
        ids: list[Annotated[int, field(gt=0)]] = None
        one: Optional[Annotated[int, "n"]] = None

    class Files(Model):
        docs: list[Annotated[UploadFile, "doc"]]

    app = Cheema(validate_annotated=True)

    @app.get("/q")
    async def q(data: Fields = Query()):
        return data

    @app.post("/body")
    async def body(data: Fields):
        return data

    @app.post("/f")
    async def f(data: Files = Form()):
        return {"name": data.docs[0].filename}

    client = TestClient(app)
    assert client.get("/q?ids=1&ids=2&one=3").json() == {"ids": [1, 2], "one": 3}
    form = {"content-type": "application/x-www-form-urlencoded"}
    assert client.post("/body", content=b"one=5", headers=form).json() == {"ids": None, "one": "5"}
    assert client.post("/body", json={"one": "5"}).status_code == 422  # JSON after a form is still checked
    reply = client.post("/f", files={"docs": ("a.txt", b"hi", "text/plain")})
    assert reply.json() == {"name": "a.txt"}


def test_replies_are_sent_as_before():
    """Checking replies too would turn answers that work today into 500s."""

    class Out(Model):
        ids: list[Annotated[int, field(gt=0)]]

    app = Cheema(validate_annotated=True)

    @app.get("/out", response_model=Out)
    async def out():
        return {"ids": [-1, "two"]}

    reply = TestClient(app).get("/out")
    assert reply.status_code == 200
    assert reply.json() == {"ids": [-1, "two"]}


@pytest.mark.parametrize(
    "annotation, raw",
    [
        (float, b"1" + b"0" * 400),
        (list[Annotated[float, "n"]], b"[1" + b"0" * 400 + b"]"),
        (bytes, b'"\\ud800"'),
        (Annotated[int, field(multiple_of=0.5)], b"1" + b"0" * 400),
        (Annotated[Decimal, field(gt=0)], b'"sNaN"'),
    ],
)
def test_a_value_too_odd_to_convert_is_a_422_not_a_500(annotation, raw):
    class Odd(Model):
        pass

    Odd.__annotations__ = {"v": annotation}
    app = Cheema(validate_annotated=True)

    @app.post("/o")
    async def o(data: Odd):
        return {}

    reply = TestClient(app).post("/o", content=b'{"v":' + raw + b"}", headers={"content-type": "application/json"})
    assert reply.status_code == 422, reply.text


def test_null_inside_an_annotated_list_or_dict_is_still_taken():
    @dataclasses.dataclass
    class Rows:
        by_name: Annotated[dict[str, Optional[str]], "d"]
        numbers: Annotated[list[Optional[float]], "d"]
        grid: Annotated[list[list[Optional[int]]], "d"] = None

    class Model_(Model):
        rows: Optional[Annotated[list[Optional[int]], "row"]] = None
        table: list[Annotated[list[Optional[int]], "row"]] = None

    app = Cheema(validate_annotated=True)

    @app.post("/rows")
    async def rows(data: Rows):
        return dataclasses.asdict(data)

    @app.post("/model")
    async def model(data: Model_):
        return data

    client = TestClient(app)
    body = {"by_name": {"a": None}, "numbers": [1.5, None], "grid": [[None, 1]]}
    assert client.post("/rows", json=body).json() == body
    body = {"rows": [None], "table": [[1, None]]}
    assert client.post("/model", json=body).json() == body


def test_text_and_raw_bodies_are_left_as_before():
    app = Cheema(validate_annotated=True)

    @app.post("/t")
    async def t(data: Optional[Annotated[int, "n"]] = Body()):
        return {"got": repr(data)}

    client = TestClient(app)
    for content_type, got in (("text/plain", "'12345'"), ("application/octet-stream", "b'12345'")):
        reply = client.post("/t", content=b"12345", headers={"content-type": content_type})
        assert reply.json() == {"got": got}, reply.text


def test_wrapped_unions_are_left_as_before():
    class Data(Model):
        u: list[Annotated[Union[date, int], "d"]] = None
        v: Optional[Annotated[list[Union[int, str]], "d"]] = None

    app = Cheema(validate_annotated=True)

    @app.post("/d")
    async def d(data: Data):
        return data

    body = {"u": ["zz"], "v": [1.5]}
    assert TestClient(app).post("/d", json=body).json() == body


def test_limits_on_the_field_and_inside_annotated_both_count():
    class Data(Model):
        x: Optional[Annotated[float, "d"]] = field(multiple_of=0.1)
        y: Optional[Annotated[int, field(ge=1)]] = field(le=10)
        z: list[Annotated[Optional[Annotated[int, field(ge=1)]], field(le=10)]] = None

    app = Cheema(validate_annotated=True)

    @app.post("/d")
    async def d(data: Data):
        return data

    client = TestClient(app)
    good = {"x": 0.3, "y": 10, "z": [1, None, 10]}
    assert client.post("/d", json=good).json() == good
    for bad in ({"x": 0.35}, {"y": 0}, {"y": 11}, {"z": [0]}, {"z": [11]}):
        assert client.post("/d", json={**good, **bad}).status_code == 422, bad


def test_an_optional_annotated_body_still_takes_null():
    app = Cheema(validate_annotated=True)

    @app.post("/n")
    async def n(data: Optional[Annotated[int, field(ge=1)]] = Body(default=None)):
        return {"n": data}

    client = TestClient(app)
    assert client.post("/n", content=b"null", headers={"content-type": "application/json"}).json() == {"n": None}
    assert client.post("/n", json=5).json() == {"n": 5}
    assert client.post("/n", json=0).status_code == 422


def test_a_form_request_does_not_switch_the_check_off_for_the_next_one():
    """Servers can start a request in the context of the one before it on the connection."""
    app = Cheema(validate_annotated=True)

    @app.post("/f")
    async def f(data: Optional[Annotated[int, "n"]] = Body()):
        return {"got": data}

    @app.post("/raw")
    async def raw(request: Request):
        return compile_type_validator(list[Annotated[int, field(ge=1)]])(await request.json())

    async def both():
        async with AsyncTestClient(app) as client:
            first = await client.post("/f", content=b"a=b", headers={"content-type": "application/x-www-form-urlencoded"})
            second = await client.post("/raw", json=[0])
        return first.status_code, second.status_code

    assert asyncio.run(both()) == (200, 422)


def test_without_the_option_nothing_new_is_checked():
    app = Cheema()

    @app.post("/body")
    async def body(data: Payload):
        return {"ids": data.ids, "code": data.code}

    reply = TestClient(app).post("/body", json={"ids": ["x", -1], "code": "long"})
    assert reply.json() == {"ids": ["x", -1], "code": "long"}


def test_apps_with_and_without_the_option_do_not_affect_each_other():
    loose = Cheema()
    strict = Cheema(validate_annotated=True)

    @loose.post("/n")
    async def loose_n(data: Noted):
        return data.count

    @strict.post("/n")
    async def strict_n(data: Noted):
        return data.count

    async def call_loose():
        reply = TestClient(loose).post("/n", json={"count": "x"})
        return reply.status_code

    @strict.get("/nested")
    async def nested():
        async with AsyncTestClient(loose) as client:
            return (await client.post("/n", json={"count": "x"})).status_code

    strict.mount("/loose", loose)
    for _ in range(2):
        assert TestClient(strict).post("/n", json={"count": "x"}).status_code == 422
        assert TestClient(loose).post("/n", json={"count": "x"}).status_code == 200
        assert TestClient(strict).post("/loose/n", json={"count": "x"}).status_code == 200
        assert TestClient(strict).get("/nested").json() == 200


def test_an_optional_body_that_is_left_out_is_still_taken():
    app = Cheema(validate_annotated=True)

    @app.post("/one")
    async def one(name: Annotated[str, field(max_len=5)] = Body(default=None)):
        return {"name": name}

    @app.post("/two")
    async def two(
        name: Annotated[str, "x"] = Body(default=None),
        n: Annotated[int, "n"] = Body(default=None),
    ):
        return {"name": name, "n": n}

    @dataclasses.dataclass
    class Nick:
        nick: Annotated[str, field(max_len=5)] = None

    @app.post("/nick")
    async def nick(data: Nick):
        return {"nick": data.nick}

    client = TestClient(app)
    assert client.post("/one").json() == {"name": None}
    assert client.post("/one", json=None).json() == {"name": None}
    assert client.post("/one", json="toolong").status_code == 422
    assert client.post("/two", json={"n": 1}).json() == {"name": None, "n": 1}
    assert client.post("/two", json={"n": "x"}).status_code == 422
    assert client.post("/nick", json={"nick": None}).json() == {"nick": None}
    assert client.post("/nick", json={"nick": "toolong"}).status_code == 422


def test_decimal_limits_are_compared_exactly():
    class Limits(Model):
        top: list[Annotated[Decimal, field(le=Decimal("0.1"))]] = None
        low: list[Annotated[Decimal, field(ge=0.3)]] = None
        above: list[Annotated[Decimal, field(gt=1)]] = None
        ratio: list[Annotated[float, field(le=Decimal("0.1"))]] = None

    app = Cheema(validate_annotated=True)

    @app.post("/d")
    async def d(data: Limits):
        return "ok"

    client = TestClient(app)
    for good in ({"top": ["0.1", 0.1]}, {"low": ["0.3", 0.3]}, {"above": ["1.00000000000000000001"]}, {"ratio": [0.1]}):
        assert client.post("/d", json=good).status_code == 200, good
    for bad in ({"top": ["0.10000000000000000001"]}, {"low": ["0.29999999999999999999"]}, {"above": ["1"]}, {"ratio": [0.2]}):
        assert client.post("/d", json=bad).status_code == 422, bad


def test_a_type_validator_registered_later_is_respected():
    class Code(str, Enum):
        a = "a"

    class Data(Model):
        codes: list[Annotated[Code, "c"]] = None

    app = Cheema(validate_annotated=True)

    @app.post("/c")
    async def c(data: Data):
        return "ok"

    client = TestClient(app)
    assert client.post("/c", json={"codes": ["zz"]}).status_code == 422

    @type_validator(Code)
    def take_anything(value):
        return value

    # A type with its own validator is not a plain value, so it is left as without the option.
    assert client.post("/c", json={"codes": ["zz"]}).status_code == 200


def test_mcp_tool_calls_follow_the_option():
    app = Cheema(validate_annotated=True)

    mcp = app.add_mcp(allow_writes=True)

    @app.post("/n")
    @mcp.expose()
    async def n(data: Noted):
        """Count things."""
        return data.count

    with MCPTestClient(app) as client:
        name = client.list_tools()[0]["name"]
        refused = client.call_tool(name, {"body": {"count": "x"}})
        assert refused["isError"] and "valid integer" in refused["content"][0]["text"]
        assert not client.call_tool(name, {"body": {"count": 2}}).get("isError")


def test_not_required_and_required_keys_are_checked():
    Positive = Annotated[int, field(gt=0)]

    class Keys(TypedDict):
        a: Required[Positive]
        b: NotRequired[Positive]
        c: Annotated[NotRequired[int], field(gt=0)]
        d: NotRequired[Annotated[list[Positive], "ids"]]
        e: NotRequired[int]

    app = Cheema(validate_annotated=True)

    @app.post("/k")
    async def k(data: Keys = Body()):
        return data

    client = TestClient(app)
    good = {"a": 1, "b": 2, "c": 3, "d": [4], "e": "left alone"}
    assert client.post("/k", json=good).json() == good
    for bad in ({"a": 0}, {"a": 1, "b": "x"}, {"a": 1, "c": 0}, {"a": 1, "d": [0]}):
        assert client.post("/k", json=bad).status_code == 422, bad


def test_a_nan_decimal_against_a_decimal_limit_is_a_422():
    class Data(Model):
        prices: list[Annotated[Decimal, field(le=Decimal("5"))]] = None

    app = Cheema(validate_annotated=True)

    @app.post("/p")
    async def p(data: Data):
        return "ok"

    assert TestClient(app).post("/p", json={"prices": ["NaN"]}).status_code == 422


class Loose(Model):
    ids: list[Annotated[int, field(gt=0)]] = None


class Tight(Model):
    ids: list[int] = None


async def reads_tight(data: Tight):
    return "ok"


async def reads_loose(data: Loose):  # module level, so an override's annotations resolve
    return data.ids


def _notice(app: Cheema) -> list[str]:
    return [item for f in app.security_report() if f.code == "annotated_not_validated" for item in f.items]


def test_the_security_check_names_the_routes_that_take_unchecked_values():
    Positive = Annotated[int, field(gt=0)]

    class Fine(Model):
        own: Annotated[int, field(gt=0)] = None  # a field's own Annotated is checked either way
        tags: list[str] = None
        pair: Annotated[list[int], field(max_items=2)] = None

    class Keys(TypedDict):
        b: NotRequired[Positive]

    class Loose(Model):
        ids: list[Positive] = None

    class Outer(Model):
        inner: list[Loose] = None

    app = Cheema()

    async def read(data: Loose):
        return data

    @app.post("/fine")
    async def fine(data: Fine):
        return "ok"

    @app.post("/model")
    async def model(data: Outer):
        return "ok"

    @app.post("/typed")
    async def typed(data: Keys = Body()):
        return "ok"

    @app.post("/dataclass")
    async def noted(data: Noted):
        return "ok"

    @app.put("/list")
    async def many(ids: Optional[list[Positive]] = Body(default=None)):
        return "ok"

    @app.post("/dependency")
    async def dependency(data=Depends(read)):
        return "ok"

    @app.get("/query")
    async def query(ids: list[Positive] = Query()):
        return "ok"

    @app.post("/own")  # a body's own Annotated is checked either way
    async def own(n: Positive = Body(), m: Annotated[list[int], "numbers"] = Body()):
        return "ok"

    @app.post("/inside")
    async def inside(ids: Annotated[list[Positive], "numbers"] = Body()):
        return "ok"

    assert [item.split("  ")[0] for item in _notice(app)] == [
        "POST /model",
        "POST /typed",
        "POST /dataclass",
        "PUT /list",
        "POST /dependency",
        "POST /inside",
    ]
    [finding] = [f for f in app.security_report() if f.code == "annotated_not_validated"]
    assert finding.level == "warning"


def test_no_notice_once_the_option_is_on_or_the_code_is_ignored():
    for options in ({"validate_annotated": True}, {"security": SecurityPolicy(ignore=["annotated_not_validated"])}):
        app = Cheema(**options)

        @app.post("/n")
        async def n(data: Noted):
            return "ok"

        assert _notice(app) == []


def test_a_not_required_list_or_dict_is_not_rebuilt():
    Key = Annotated[str, field(max_len=3)]
    Positive = Annotated[int, field(gt=0)]

    class Keys(TypedDict):
        days: NotRequired[dict[Key, date]]
        ratios: NotRequired[dict[Key, float]]
        ids: NotRequired[list[Positive]]

    class Other(TypedDict):
        x: int

    class Reply(Model):
        t: Keys

    app = Cheema(validate_annotated=True)

    @app.post("/k")
    async def k(data: Keys = Body()):
        return {name: repr(value) for name, value in data.items()}

    @app.post("/u")
    async def u(data: Union[Other, Keys] = Body()):
        return data

    @app.get("/r", response_model=Reply)
    async def r():
        return {"t": {"ids": None}}

    client = TestClient(app)
    sent = {"days": {"k": "junk"}, "ratios": {"k": 1}, "ids": "abc"}
    assert client.post("/k", json=sent).json() == {name: repr(value) for name, value in sent.items()}
    assert client.post("/u", json={"ids": "abc"}).status_code == 200
    assert client.get("/r").json() == {"t": {"ids": None}}
    assert _notice(app) == []


def test_replies_and_form_bodies_skip_the_not_required_keys():
    Positive = Annotated[int, field(gt=0)]

    class Keys(TypedDict):
        a: NotRequired[Positive]

    class Reply(Model):
        t: Keys

    app = Cheema(validate_annotated=True)

    @app.post("/f")
    async def f(data: Keys = Body()):
        return data

    @app.get("/r", response_model=Reply)
    async def r():
        return {"t": {"a": -1}}

    client = TestClient(app)
    form = {"content-type": "application/x-www-form-urlencoded"}
    assert client.post("/f", content=b"a=5", headers=form).json() == {"a": "5"}
    assert client.get("/r").json() == {"t": {"a": -1}}


def test_the_notice_follows_dependencies_the_way_requests_do():
    app = Cheema(validate_dependency_bodies=True)

    async def wrapped(data: Annotated[Loose, "doc"]):
        return "ok"

    async def marked(data: Loose = Body()):
        return "ok"

    async def loose(data: Loose):
        return "ok"

    async def nothing():
        return "ok"

    @app.post("/wrapped")
    async def a(x=Depends(wrapped)):
        return "ok"

    @app.get("/marked")
    async def b(x=Depends(marked)):
        return "ok"

    @app.post("/replaced")
    async def c(x=Depends(reads_tight)):
        return "ok"

    @app.post("/removed")
    async def d(x=Depends(loose)):
        return "ok"

    app.dependency_overrides[reads_tight] = reads_loose
    app.dependency_overrides[loose] = nothing
    assert len(_notice(app)) == 3
    app.dependency_overrides[reads_tight] = loose
    app.dependency_overrides[loose] = reads_loose  # a chain of two, as a request follows it
    assert [item.split("  ")[0] for item in _notice(app)] == ["POST /wrapped", "GET /marked", "POST /replaced", "POST /removed"]
    strict = Cheema(validate_annotated=True)
    strict.post("/replaced")(c)
    strict.dependency_overrides[reads_tight] = loose
    strict.dependency_overrides[loose] = reads_loose
    assert TestClient(strict).post("/replaced", json={"ids": [0]}).status_code == 422  # the notice was right


def test_the_notice_remembers_what_it_found_across_routes():
    class Leaf(Model):
        n: int = 0

    class Node(Model):
        leaf: Leaf = None
        again: Optional["Node"] = None
        ids: list[Annotated[int, "id"]] = None

    class Plain(Model):
        leaf: Leaf = None

    app = Cheema()
    for i, model in enumerate((Plain, Node, Plain, Node)):

        async def handler(data: model):
            return "ok"

        app.post(f"/{i}")(handler)

    assert [item.split("  ")[0] for item in _notice(app)] == ["POST /1", "POST /3"]


@pytest.mark.parametrize("limit", [Decimal("5"), 5, 5.0])
def test_nan_inside_annotated_is_refused_against_any_limit(limit):
    class Data(Model):
        prices: list[Annotated[Decimal, field(le=limit)]] = None
        ratios: list[Annotated[float, field(le=limit)]] = None

    app = Cheema(validate_annotated=True)

    @app.post("/p")
    async def p(data: Data):
        return "ok"

    client = TestClient(app)
    assert client.post("/p", json={"prices": ["NaN"]}).status_code == 422
    assert client.post("/p", content=b'{"ratios": [NaN]}', headers={"content-type": "application/json"}).status_code == 422


def test_nan_on_a_plain_field_with_a_decimal_limit_is_a_422():
    class Data(Model):
        price: Decimal = field(le=Decimal("5"))
        ratio: float = field(le=Decimal("5"))

    class Ratio(Model):  # alone, so the compiled fast path takes it
        ratio: float = field(le=Decimal("5"))

    app = Cheema()

    @app.post("/p")
    async def p(data: Data):
        return "ok"

    @app.post("/r")
    async def r(data: Ratio):
        return "ok"

    client = TestClient(app)
    cases = [("/p", b'{"price": "NaN", "ratio": 1}'), ("/p", b'{"price": 1, "ratio": NaN}'), ("/r", b'{"ratio": NaN}')]
    for path, body in cases:
        reply = client.post(path, content=body, headers={"content-type": "application/json"})
        assert reply.status_code == 422, reply.text


# -- found in the review of the joined code ------------------------------------------------------


def _post(app: Cheema, annotation, raw: bytes, **marker):
    @app.post("/v")
    async def v(data: annotation = Body(**marker)):
        return {"got": repr(data)}

    return TestClient(app).post("/v", content=raw, headers={"content-type": "application/json"})


@pytest.mark.parametrize("checks", [False, True])
def test_a_null_body_gets_the_same_answer_with_and_without_the_option(checks):
    class A(Model):
        t: Literal["a"]

    class B(Model):
        t: Literal["b"]

    tagged = Annotated[Union[Annotated[A, "x"], B, None], field(discriminator="t")]
    assert _post(Cheema(validate_annotated=checks), tagged, b"null").status_code == 422
    assert _post(Cheema(validate_annotated=checks), Optional[Annotated[int, field(ge=1)]], b"null").json() == {"got": "None"}


@pytest.mark.parametrize("bare, good, bad", [(list, [1, 2], [1, 2, 3]), (dict, {"a": 1}, {"a": 1, "b": 2, "c": 3})])
def test_the_length_of_a_bare_list_or_dict_is_checked(bare, good, bad):
    class Data(Model):
        v: list[Annotated[bare, field(max_items=2)]]

    app = Cheema(validate_annotated=True)

    @app.post("/d")
    async def d(data: Data):
        return data

    client = TestClient(app)
    assert client.post("/d", json={"v": [good]}).json() == {"v": [good]}
    assert client.post("/d", json={"v": [bad]}).status_code == 422


def test_limits_outside_and_inside_count_for_a_body_of_its_own():
    both = Annotated[Optional[Annotated[int, field(ge=1)]], field(le=10)]
    assert [_post(Cheema(validate_annotated=True), both, raw).status_code for raw in (b"0", b"1", b"10", b"11")] == [422, 200, 200, 422]


@pytest.mark.parametrize("inner", [b"o=1", b"{}"])
def test_a_call_to_another_app_inside_a_dependency_changes_nothing(inner):
    other = Cheema(validate_annotated=True)

    @other.post("/other")
    async def takes(data: dict = Body()):
        return "ok"

    app = Cheema(validate_annotated=True, validate_dependency_bodies=True)

    async def calls():
        kind = "application/json" if inner == b"{}" else "application/x-www-form-urlencoded"
        async with AsyncTestClient(other) as client:
            assert (await client.post("/other", content=inner, headers={"content-type": kind})).status_code == 200

    async def reads(a: dict = Body(), _=Depends(calls), v: list[Annotated[int, field(ge=1)]] = Body()):
        return v

    @app.post("/v")
    async def v(data=Depends(reads)):
        return "ok"

    client = TestClient(app)
    assert client.post("/v", json={"a": {}, "v": [0]}).status_code == 422
    assert client.post("/v", json={"a": {}, "v": [1]}).status_code == 200


def test_a_dependency_that_reads_the_raw_body_in_between_changes_nothing():
    async def raw(data: bytes = Body(media_type="application/octet-stream")):
        return data

    async def reads(a: dict = Body(), _=Depends(raw), v: list[Annotated[int, field(ge=1)]] = Body()):
        return v

    app = Cheema(validate_annotated=True, validate_dependency_bodies=True)

    @app.post("/v")
    async def v(data=Depends(reads)):
        return data

    client = TestClient(app)
    assert client.post("/v", json={"a": {}, "v": [0]}).status_code == 422
    assert client.post("/v", json={"a": {}, "v": [1]}).json() == [1]


def test_the_notice_leaves_out_what_the_option_does_not_check():
    @dataclasses.dataclass
    class Made:
        n: int
        ids: list[Annotated[int, field(gt=0)]] = dataclasses.field(init=False, default_factory=list)

    app = Cheema()

    @app.post("/init")
    async def init(data: Made):
        return "ok"

    @app.post("/form")
    async def form(data: Noted = Body(media_type="application/x-www-form-urlencoded")):
        return "ok"

    @app.post("/bare")
    async def bare(data: list[Annotated[list, "numbers"]] = Body()):
        return "ok"

    @app.post("/maybe")
    async def maybe(data: list[Annotated[Optional[dict], field(alias="numbers")]] = Body()):
        return "ok"

    @app.post("/blank")
    async def blank(data: Noted = Body(media_type=" ")):
        return "ok"

    @app.post("/custom")
    async def custom(data: Noted = Body(media_type="application/vnd.api+json")):
        return "ok"

    assert [item.split("  ")[0] for item in _notice(app)] == ["POST /blank", "POST /custom"]


def test_with_require_content_type_a_form_cannot_go_around_the_check():
    app = Cheema(validate_annotated=True, require_content_type=True)

    @app.post("/p")
    async def p(data: Payload):
        return "ok"

    client = TestClient(app)
    assert client.post("/p", json={"code": "long"}).status_code == 422
    for kind in ("application/x-www-form-urlencoded", "text/plain"):
        assert client.post("/p", content=b"code=long", headers={"content-type": kind}).status_code == 415
