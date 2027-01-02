import typing
from datetime import date
from decimal import Decimal
from enum import IntEnum
from typing import Annotated, Any, Literal, Optional, Union

import pytest

from cheema import (
    BackgroundTasks,
    Body,
    Cheema,
    Cookie,
    Depends,
    Form,
    Header,
    Host,
    Model,
    Query,
    Request,
    Response,
    TestClient,
    field,
)


class Item(Model):
    name: str


class Level(IntEnum):
    LOW = 1
    HIGH = 9


def _upload(name, content, filename="x"):
    body = f'--B\r\ncontent-disposition: form-data; name="{name}"; filename="{filename}"\r\n\r\n{content}\r\n--B--\r\n'
    return {"content": body.encode(), "headers": {"content-type": "multipart/form-data; boundary=B"}}


@pytest.mark.parametrize("typed", [False, True])
def test_a_note_in_annotated_changes_nothing(typed):
    app = Cheema(typed_params=typed)

    @app.get("/q/{p}")
    def q(
        p: Annotated[int, "a note"],
        a: Annotated[int, "a note"],
        b: Annotated[float, Query(), "a note"],
        c: Annotated[list[int], "a note"],
        d: Annotated[Optional[bool], "a note"] = None,
        e: Optional[Annotated[int, "a note"]] = None,
        f: list[Annotated[int, "a note"]] = Query(default=[]),
        h: Annotated[int, Header(), "a note"] = 7,
        k: Annotated[int, "a note", Cookie()] = 8,
    ):
        return [p, a, b, c, d, e, f, h, k]

    client = TestClient(app)
    answer = client.get("/q/1?a=2&b=3.5&c=4&c=5&d=yes&e=6&f=7&f=8", headers={"h": "9", "cookie": "k=10"})
    assert answer.json() == [1, 2, 3.5, [4, 5], True, 6, [7, 8], 9, 10]
    assert client.get("/q/1?a=2&b=3.5&c=4").json() == [1, 2, 3.5, [4], None, None, [], 7, 8]
    for bad in ("/q/x?a=2&b=3&c=4", "/q/1?a=x&b=3&c=4", "/q/1?a=2&b=x&c=4", "/q/1?a=2&b=3&c=x", "/q/1?a=2&b=3&c=4&d=x", "/q/1?a=2&b=3&c=4&e=x"):
        assert client.get(bad).status_code == 422, bad


def test_a_note_on_what_the_framework_fills_in():
    app = Cheema()
    ran = []

    def dep(req: Annotated[Request, "a note"], tasks: Annotated[BackgroundTasks, "a note"], res: Annotated[Response, "a note"]):
        tasks.add_task(ran.append, 1)
        res.headers["x-dep"] = "1"
        return req.path

    @app.get("/r")
    def h(req: Annotated[Request, "a note"], path=Depends(dep)):
        return [req.method, path]

    answer = TestClient(app).get("/r")
    assert answer.json() == ["GET", "/r"]
    assert answer.headers["x-dep"] == "1" and ran == [1]


def test_a_note_on_the_body_of_a_dependency():
    class Cat(Model):
        kind: Literal["cat"]

    class Dog(Model):
        kind: Literal["dog"]

    def one(item: Annotated[Item, "a note"]):
        return item

    def many(items: Annotated[list[Item], "a note"]):
        return items

    def pet(pet: Annotated[Union[Cat, Dog], field(discriminator="kind")]):
        return pet

    def number(n: Annotated[int, Body(), "a note", field(ge=3)]):
        return n

    app = Cheema(validate_dependency_bodies=True)
    for dep in (one, many, pet, number):
        app.post("/" + dep.__name__)(lambda d=Depends(dep): d)
    client = TestClient(app)
    assert client.post("/one", json={"name": "a", "extra": 1}).json() == {"name": "a"}
    assert client.post("/one", json={"name": 1}).status_code == 422
    assert client.post("/many", json=[{"name": "a", "extra": 1}]).json() == [{"name": "a"}]
    assert client.post("/many", json=[{"name": 1}]).status_code == 422
    assert client.post("/pet", json={"kind": "dog", "extra": 1}).json() == {"kind": "dog"}
    assert client.post("/pet", json={"kind": "cow"}).json()["detail"]["errors"][0]["type"] == "value_error.discriminator.invalid"
    assert client.post("/number", json={"n": 3}).json() == 3
    assert client.post("/number", json={"n": 2}).status_code == 422
    assert client.post("/number", json={"n": "x"}).status_code == 422


def test_a_note_deep_inside_a_body_is_left_for_later():
    """Checking these would start to refuse requests that are accepted today."""
    class M(Model):
        xs: list[Annotated[int, field(ge=1)]]

    app = Cheema()

    @app.post("/")
    def h(m: M):
        return m

    assert TestClient(app).post("/", json={"xs": [0]}).status_code == 200


@pytest.mark.skipif(not hasattr(typing, "TypeAliasType"), reason="type X = ... needs Python 3.12")
def test_type_aliases_in_parameters():
    Age = typing.TypeAliasType("Age", Annotated[int, "a note"])
    Deep = typing.TypeAliasType("Deep", list["Deep"])  # type: ignore[misc]
    app = Cheema()

    @app.get("/")
    def h(a: Age, b: Optional[Age] = None, c: Optional[list[Age]] = None, d: Deep = Query(default=None)):
        return [a, b, c]

    client = TestClient(app)
    assert client.get("/?a=1&b=2&c=3").json() == [1, 2, [3]]
    assert client.get("/?a=x").status_code == 422


@pytest.mark.parametrize("url, status", [
    ("/dec?x=5.5", 200), ("/dec?x=-5", 422), ("/dec?x=100.0000000000000000001", 422), ("/dec?x=NaN", 422),
    ("/dec?x=sNaN", 422), ("/dec?x=abc", 422), ("/dec?x=Infinity", 422),
    ("/opt", 200), ("/opt?x=1", 200), ("/opt?x=0.05", 422), ("/opt?x=0.1", 200),
    ("/enum?x=9", 200), ("/enum?x=1", 422),
    ("/decs?x=1&x=2", 200), ("/decs?x=1&x=-2", 422),
    ("/own", 200), ("/own?x=5", 200), ("/own?x=1", 422),
    ("/free?x=abc", 200),
])
@pytest.mark.parametrize("typed", [False, True])
def test_number_limits_on_decimals_and_enums(typed, url, status):
    app = Cheema(typed_params=typed)

    @app.get("/dec")
    def dec(x: Decimal = Query(ge=0, le=100)):
        return str(x)

    @app.get("/opt")
    def opt(x: Optional[Decimal] = Query(default=None, ge=0.1)):
        return str(x)

    @app.get("/enum")
    def enum(x: Level = Query(ge=5)):
        return str(int(x))

    @app.get("/decs")
    def decs(x: list[Decimal] = Query(ge=0)):
        return [str(v) for v in x]

    @app.get("/own")
    def own(x: Decimal = Query(default="none", ge=2)):
        return str(x)

    @app.get("/free")
    def free(x: str = Query(ge=5)):
        return x

    answer = TestClient(app).get(url)
    assert answer.status_code == status, answer.text


def test_a_text_number_still_arrives_as_text():
    app = Cheema()

    @app.get("/")
    def h(x: Decimal = Query(ge=0)):
        return type(x).__name__

    assert TestClient(app).get("/?x=1.50").text == "str"


def test_limits_on_sets():
    app = Cheema(typed_params=True)

    @app.get("/")
    def h(
        a: set[str] = Query(default=set(), min_length=1, max_length=1),
        b: frozenset[str] = Query(default=frozenset(), pattern="^a"),
        c: set[int] = Query(default=set(), ge=5),
    ):
        return [sorted(a), sorted(b), sorted(c)]

    client = TestClient(app)
    assert client.get("/").json() == [[], [], []]
    assert client.get("/?a=x&b=ab&c=5").json() == [["x"], ["ab"], [5]]
    for bad in ("/?a=x&a=y", "/?b=b", "/?c=1"):
        answer = client.get(bad)
        assert answer.status_code == 422 and answer.json()["detail"]["errors"]


def test_a_nan_in_a_body_parameter_with_limits():
    app = Cheema()

    @app.post("/d")
    def d(x: Decimal = Body(ge=0)):
        return str(x)

    @app.post("/f")
    def f(x: float = Body(ge=Decimal("0.1"))):
        return x

    client = TestClient(app)
    assert client.post("/d", json="NaN").status_code == 422
    assert client.post("/d", json="sNaN").status_code == 422
    assert client.post("/d", json="1").status_code == 200
    headers = {"content-type": "application/json"}
    assert client.post("/f", content=b"NaN", headers=headers).status_code == 422
    assert client.post("/f", content=b"0.1", headers=headers).status_code == 200


@pytest.mark.parametrize("typed", [False, True])
def test_a_file_sent_for_a_text_field(typed):
    app = Cheema(typed_params=typed)

    @app.post("/str")
    def text(name: str = Form(max_length=5)):
        return name

    @app.post("/opt")
    def optional(name: Optional[int] = Form(default=None)):
        return [name]

    @app.post("/list")
    def many(name: list[str] = Form()):
        return name

    @app.post("/any")
    def anything(name=Form()):
        return type(name).__name__

    @app.post("/date")
    def day(name: date = Form()):
        return str(name)

    client = TestClient(app)
    for path in ("/str", "/opt", "/list", "/date"):
        answer = client.post(path, **_upload("name", "AAA"))
        assert answer.status_code == 422, path
        assert answer.json()["detail"]["errors"][0]["type"] == "type_error.form"
    assert "UploadFile" in client.post("/any", **_upload("name", "AAA")).text
    form = {"content": b"name=ab", "headers": {"content-type": "application/x-www-form-urlencoded"}}
    assert client.post("/str", **form).status_code == 200
    assert client.post("/list", **form).json() == ["ab"]


@pytest.mark.parametrize("sent, host", [
    ("[::1]:8000", "[::1]"), ("[::1]", "[::1]"), ("example.com:80", "example.com"), ("example.com", "example.com"),
])
def test_host_without_its_port(sent, host):
    app = Cheema()

    @app.get("/")
    def h(x: str = Host()):
        return {"host": x}

    assert TestClient(app).get("/", headers={"host": sent}).json() == {"host": host}


def test_a_header_alias_with_an_underscore():
    class Both(Model):
        token: str = field(alias="X_Token")

    app = Cheema()

    @app.get("/")
    def h(t: str = Header(alias="X_Token", default="none"), x_plain: str = Header(default="none")):
        return [t, x_plain]

    @app.get("/model")
    def model(b: Both = Header()):
        return b.token

    client = TestClient(app)
    assert client.get("/", headers={"X_Token": "a"}).json() == ["a", "none"]
    assert client.get("/", headers={"X-Token": "b"}).json() == ["b", "none"]
    assert client.get("/", headers={"X-Token": "b", "X_Token": "a"}).json() == ["b", "none"]
    assert client.get("/", headers={"x_plain": "a"}).json() == ["none", "none"]
    assert client.get("/model", headers={"X_Token": "a"}).text == "a"


def test_a_pydantic_model_reads_its_validation_aliases():
    pydantic = pytest.importorskip("pydantic")

    class F(pydantic.BaseModel):
        q: str = pydantic.Field(validation_alias="search")
        n: int = pydantic.Field(1, validation_alias=pydantic.AliasChoices("limit", "n_items"))
        first: Optional[str] = pydantic.Field(None, validation_alias=pydantic.AliasPath("names", 1))
        plain: int = 0
        old: int = pydantic.Field(0, alias="older")

    app = Cheema()

    @app.get("/")
    def h(f: Annotated[F, Query()]):
        return f

    client = TestClient(app)
    got = client.get("/?search=a&n_items=5&names=x&names=y&plain=2&older=3").json()
    assert got == {"q": "a", "n": 5, "first": "y", "plain": 2, "old": 3}
    assert client.get("/?q=a").status_code == 422


def test_a_pydantic_model_as_a_dependency():
    pydantic = pytest.importorskip("pydantic")

    class Page(pydantic.BaseModel):
        size: int = pydantic.Field(10, ge=1, le=100)
        tags: list[str] = pydantic.Field(default_factory=list)

        @pydantic.field_validator("size")
        @classmethod
        def bug(cls, v):
            if v == 13:
                raise RuntimeError("a bug")
            return v

    app = Cheema()

    @app.get("/")
    def h(p: Annotated[Page, Depends()]):
        return p

    client = TestClient(app)
    assert client.get("/").json() == {"size": 10, "tags": []}
    assert client.get("/?size=5").json()["size"] == 5
    refused = client.get("/?size=500")
    assert refused.status_code == 422
    assert refused.json()["detail"]["errors"][0]["loc"] == ["query", "size"]
    assert client.get("/?size=13").status_code == 500


def test_an_any_parameter_is_passed_on_as_sent():
    app = Cheema()

    @app.get("/")
    def h(x: Annotated[Any, "a note"]):
        return [x]

    assert TestClient(app).get("/?x=5").json() == ["5"]
