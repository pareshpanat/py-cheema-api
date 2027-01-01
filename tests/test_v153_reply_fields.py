"""Replies hold only declared fields, and not those a route leaves out, whatever the handler returns."""

import json
import sqlite3
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import (
    Annotated,
    AsyncIterator,
    ClassVar,
    Generator,
    Generic,
    Iterator,
    Mapping,
    NewType,
    NotRequired,
    Optional,
    Sequence,
    TypedDict,
    TypeVar,
    Union,
)

import pytest

from cheema import (
    Cheema,
    CSVResponse,
    EventSourceResponse,
    Model,
    SSEEvent,
    field,
    model_validator,
)
from cheema.testing import TestClient

T = TypeVar("T")


class User(Model):
    id: int


class Named(Model):
    id: int
    name: str


class Page(Model, Generic[T]):
    item: T


@dataclass
class Rec:
    id: int


@dataclass
class Secretive:
    id: int
    password: str = "SECRET"
    nick: Optional[str] = None


class Typed(TypedDict):
    id: int


UserName = NewType("UserName", User)
ROW = {"id": 1, "password": "SECRET"}


def client(model, handler, app=None, **options):
    made = Cheema(**(app or {}))
    made.get("/", response_model=model, **options)(handler)
    return TestClient(made)


def holder(annotation):
    return type("Out", (Model,), {"__annotations__": {"x": annotation}, "__module__": __name__})


FIELDS = [
    (tuple[User, ...], [ROW]),
    (set[User], [ROW]),
    (frozenset[User], [ROW]),
    (Sequence[User], [ROW]),
    (Mapping[str, User], {"k": ROW}),
    (OrderedDict[str, User], {"k": ROW}),
    (defaultdict[str, User], {"k": ROW}),
    (Optional[Annotated[User, "doc"]], ROW),
    (list[Annotated[User, "doc"]], [ROW]),
    (dict[str, tuple[User, ...]], {"k": [ROW]}),
    (UserName, ROW),
    (Page[User], {"item": ROW}),
    (Optional[Sequence[Rec]], [ROW]),
]


@pytest.mark.parametrize("annotation, value", FIELDS, ids=[str(a) for a, _ in FIELDS])
def test_undeclared_keys_inside_any_field_are_dropped(annotation, value):
    response = client(holder(annotation), lambda: {"x": value}).get("/")
    assert response.status_code == 200
    assert "SECRET" not in response.text
    assert '"id":1' in response.text


def test_undeclared_keys_deep_inside():
    Inner = holder(tuple[User, ...])
    Outer = holder(list[Inner])
    assert client(Outer, lambda: {"x": [{"x": [ROW]}]}).get("/").json() == {"x": [{"x": [{"id": 1}]}]}


def test_a_field_in_a_typed_dict_with_not_required():
    class Box(TypedDict):
        user: NotRequired[User]

    assert client(holder(Box), lambda: {"x": {"user": ROW}}).get("/").json() == {"x": {"user": {"id": 1}}}


def test_type_alias_field():
    typing = pytest.importorskip("typing")
    if not hasattr(typing, "TypeAliasType"):
        pytest.skip("Python 3.12")
    Users = typing.TypeAliasType("Users", list[User])
    assert client(holder(Users), lambda: {"x": [ROW]}).get("/").json() == {"x": [{"id": 1}]}


def test_what_a_validated_reply_may_hold_is_kept():
    class Parent(Model):
        base: str

    class Out(Parent):
        kind: ClassVar[str]
        users: tuple[User, ...]
        anything: dict

        @model_validator()
        def more(cls, data):
            return {**data, "count": len(data["users"])}

    sent = {"base": "b", "kind": "k", "users": [ROW], "anything": {"password": 1}, "other": 1}
    assert client(Out, lambda: sent).get("/").json() == {"base": "b", "kind": "k", "users": [{"id": 1}], "anything": {"password": 1}, "count": 1}


def test_an_encoder_inside_a_validated_reply_keeps_its_own_keys():
    app = Cheema()
    app.json_encoder(Rec, lambda r: {"id": r.id, "link": f"/r/{r.id}"})
    app.get("/", response_model=holder(tuple[Rec, ...]))(lambda: {"x": [Rec(1)]})
    assert TestClient(app).get("/").json() == {"x": [{"id": 1, "link": "/r/1"}]}


def test_fields_can_be_left_unfiltered_as_containers_can():
    response = client(holder(tuple[User, ...]), lambda: {"x": [ROW]}, app={"filter_response_containers": False}).get("/")
    assert response.json() == {"x": [ROW]}


# --- handlers that yield


STREAMS = [User, Rec, Typed, Optional[User], Union[User, Named], Annotated[Rec, "doc"], Iterator[User], AsyncIterator[User], Generator[Rec, None, None], list[Rec]]


@pytest.mark.parametrize("model", STREAMS, ids=str)
@pytest.mark.parametrize("response_class", [None, EventSourceResponse, CSVResponse])
def test_a_yield_handler_sends_declared_keys_only(model, response_class):
    async def rows():
        yield dict(ROW)

    def plain_rows():
        yield dict(ROW)

    for handler in (rows, plain_rows, lambda: plain_rows()):
        if handler not in (rows, plain_rows) and model is User:
            continue  # a validated model needs an object
        text = client(model, handler, response_class=response_class).get("/").text
        assert "SECRET" not in text
        assert "id" in text


def test_a_yield_handler_with_the_return_annotation():
    app = Cheema(response_model_from_annotation=True)

    @app.get("/")
    async def rows() -> AsyncIterator[User]:
        yield dict(ROW)

    assert TestClient(app).get("/").text == '{"id":1}\n'


def test_streams_of_anything_are_left_alone():
    def rows():
        yield dict(ROW)

    assert json.loads(client(Union[list, User], rows).get("/").text) == ROW
    assert json.loads(client(dict, rows).get("/").text) == ROW
    assert json.loads(client(Rec, rows, app={"filter_response_containers": False}).get("/").text) == ROW


def test_a_table_for_one_declared_class():
    def table():
        return sqlite3.connect(":memory:", check_same_thread=False).execute("select 1 as id, 'SECRET' as password")

    assert client(Rec, table).get("/").json() == [{"id": 1}]
    assert client(list[Rec], table).get("/").json() == [{"id": 1}]


# --- include, exclude, exclude_unset, exclude_none


def generator():
    yield {"id": 1, "password": "SECRET", "nick": None}


TRIMMED = [
    (Secretive, lambda: Secretive(1)),
    (None, lambda: Secretive(1)),
    (Optional[Secretive], lambda: Secretive(1)),
    (list[Secretive], lambda: [Secretive(1)]),
    (list[Secretive], lambda: (dict(ROW),)),
    (None, lambda: (Secretive(1), Secretive(2))),
    (list[Secretive], lambda: generator()),
    (Secretive, generator),
    (None, generator),
    (None, lambda: sqlite3.connect(":memory:", check_same_thread=False).execute("select 1 as id, 'SECRET' as password, null as nick")),
]


@pytest.mark.parametrize("model, handler", TRIMMED)
@pytest.mark.parametrize("options", [{"response_model_exclude": {"password"}}, {"response_model_include": {"id"}}], ids=["exclude", "include"])
def test_left_out_fields_are_not_sent(model, handler, options):
    for response_class in (None, CSVResponse):
        if response_class and not isinstance(handler(), (list, tuple)) and isinstance(handler(), Secretive):
            continue  # one object is no list of rows
        text = client(model, handler, response_class=response_class, **options).get("/").text
        assert "SECRET" not in text
        assert "1" in text


def test_the_reply_keeps_its_shape_when_trimmed():
    options = {"response_model_exclude": {"password"}, "response_model_exclude_none": True}
    assert client(None, lambda: Secretive(1), **options).get("/").json() == {"ok": True, "result": {"id": 1}}
    assert client(None, lambda: [Secretive(1)], **options).get("/").json() == [{"id": 1}]
    assert client(None, lambda: (Secretive(1),), **options).get("/").json() == {"ok": True, "result": [{"id": 1}]}
    assert client(None, generator, **options).get("/").text == '{"id":1}\n'
    assert client(None, lambda: "text", **options).get("/").text == "text"
    assert client(None, lambda: [1, "a"], **options).get("/").json() == [1, "a"]


def test_events_are_trimmed():
    def events():
        yield SSEEvent(data={"id": 1, "password": "SECRET"}, event="user")
        yield {"id": 2, "password": "SECRET"}
        yield "text"

    text = client(None, events, response_class=EventSourceResponse, response_model_exclude={"password"}).get("/").text
    assert "SECRET" not in text
    assert "event: user" in text and "data: text" in text


def test_pydantic_replies_are_trimmed():
    pydantic = pytest.importorskip("pydantic")

    class Person(pydantic.BaseModel):
        id: int
        password: str = "SECRET"
        nick: Optional[str] = None

    class Child(Person):
        extra: str = "SECRET"

    for model, value in [(Person, Person(id=1)), (None, Person(id=1)), (Optional[Person], Person(id=1)), (list[Person], [Person(id=1)])]:
        for options in ({"response_model_exclude": {"password", "nick"}}, {"response_model_include": {"id"}}, {"response_model_exclude_unset": True}):
            found = client(model, lambda value=value: value, **options).get("/").json()
            assert found in ({"id": 1}, [{"id": 1}]), (model, options)
    assert client(list[Person], lambda: [Person(id=1, nick="n")], response_model_exclude_unset=True).get("/").json() == [{"id": 1, "nick": "n"}]
    # A subclass instance in a field sends the declared fields.
    assert client(holder(Person), lambda: {"x": Child(id=1, password="p")}).get("/").json() == {"x": {"id": 1, "password": "p", "nick": None}}


class Out(Model):
    id: int
    user_name: str = field(alias="userName")
    home: Optional["Home"] = None


class Home(Model):
    zip_code: str = field(alias="zipCode")
    town: str = "x"


def test_aliases_and_the_trim_options():
    sent = {"id": 1, "userName": "ada", "home": {"zipCode": "1"}}
    assert client(Out, lambda: sent, response_model_exclude_unset=True).get("/").json() == {"id": 1, "user_name": "ada", "home": {"zip_code": "1"}}
    assert client(list[Out], lambda: [sent], response_model_exclude={"user_name", "home"}).get("/").json() == [{"id": 1}]
    assert client(list[Out], lambda: [sent], response_model_include={"user_name"}).get("/").json() == [{"userName": "ada"}]
    assert client(Out, lambda: sent, response_model_exclude={"userName", "home"}).get("/").json() == {"id": 1}


def test_an_alias_deeper_down_does_not_hide_a_top_level_field():
    class Inner(Model):
        user: str = field(alias="name")

    class Top(Model):
        name: str
        inner: Inner

    sent = {"name": "a", "inner": {"name": "b"}}
    assert client(list[Top], lambda: [sent], response_model_exclude={"user"}).get("/").json() == [sent]


def test_exclude_none_reaches_objects_at_every_depth():
    @dataclass
    class Outer:
        inner: Secretive
        many: list[Secretive] = dataclass_field(default_factory=list)

    value = Outer(Secretive(1, "p"), [Secretive(2, "q")])
    assert client(None, lambda: [value], response_model_exclude_none=True).get("/").json() == [
        {"inner": {"id": 1, "password": "p"}, "many": [{"id": 2, "password": "q"}]}
    ]


def test_a_csv_keeps_a_column_that_is_empty_in_the_first_row():
    def handler():
        yield {"a": 1, "b": None, "secret": 1}
        yield {"a": 2, "b": "x", "secret": 2}

    app = Cheema()
    app.get("/", response_class=CSVResponse, response_model_exclude_none=True, response_model_exclude={"secret"})(handler)
    assert TestClient(app).get("/").text == "a,b\r\n1,\r\n2,x\r\n"


@pytest.mark.parametrize("model", [list[list[User]], Iterator[list[User]], Iterator[tuple[User, ...]]], ids=str)
def test_an_event_that_holds_several_objects_is_filtered(model):
    def handler():
        yield [ROW]
        yield "text"

    app = Cheema()
    app.get("/", response_model=model, response_class=EventSourceResponse)(handler)
    assert TestClient(app).get("/").text == 'data: [{"id":1}]\n\ndata: text\n\n'
