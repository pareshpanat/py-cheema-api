"""Fields that a ``Model`` inherits from another ``Model``."""

from typing import ClassVar, Optional

from cheema import Cheema, Model, field
from cheema.testing import TestClient


class Owner(Model):
    name: str


class Record(Model):
    id: int
    owner: Optional[Owner] = None
    kind: str = "record"
    table: ClassVar[str] = "records"


class User(Record):
    name: str


class Strict(Record):
    model_config = {"inherit_fields": True}
    name: str


class OwnOnly(Record):
    model_config = {"inherit_fields": False}
    name: str


class Aliased(Model):
    user_id: int = field(alias="userId")


class AliasedChild(Aliased):
    name: str


class Wrapper(Model):
    user: User


ROW = {"id": 1, "name": "a", "password": "x", "table": "t", "owner": {"name": "o", "secret": 1}}
FULL = {"id": 1, "owner": {"name": "o"}, "kind": "record", "name": "a"}


def get(model, value):
    app = Cheema()
    app.get("/x", response_model=model)(lambda: value)
    return TestClient(app).get("/x")


def post(model, body):
    app = Cheema()

    @app.post("/x")
    def echo(item: model):
        return item

    return TestClient(app).post("/x", json=body)


def test_replies_keep_parent_fields():
    assert get(User, ROW).json() == FULL
    assert get(list[User], [ROW]).json() == [{"id": 1, "owner": {"name": "o"}, "name": "a"}]
    assert get(Optional[User], ROW).json()["id"] == 1
    assert get(Wrapper, {"user": ROW}).json() == {"user": FULL}
    assert get(AliasedChild, {"userId": 7, "name": "a"}).json() == {"name": "a", "user_id": 7}


def test_parent_fields_of_a_reply_are_not_validated():
    response = get(User, {"id": "not a number", "name": "a"})
    assert response.status_code == 200
    assert response.json()["id"] == "not a number"
    assert get(User, {"name": "a"}).json() == {"name": "a", "owner": None, "kind": "record"}


def test_request_bodies_are_unchanged_by_default():
    assert post(User, {"name": "a"}).json() == {"name": "a"}
    assert post(User, {"id": "bad", "name": "a"}).json() == {"name": "a"}
    assert post(Wrapper, {"user": {"id": 1, "name": "a"}}).json() == {"user": {"name": "a"}}


def test_inherit_fields_validates_parent_fields():
    assert post(Strict, {"id": 2, "name": "a"}).json() == {"id": 2, "owner": None, "kind": "record", "name": "a"}
    assert post(Strict, {"name": "a"}).status_code == 422
    assert post(Strict, {"id": "bad", "name": "a"}).status_code == 422
    assert get(Strict, {"name": "a"}).status_code == 422
    assert get(Strict, ROW).json() == FULL
    assert set(Strict.schema()["properties"]) == {"id", "owner", "kind", "name"}
    assert set(Strict.schema()["required"]) == {"id", "name"}
    assert set(User.schema()["properties"]) == {"name"}


def test_inherit_fields_false_keeps_a_model_to_its_own_fields():
    assert get(OwnOnly, ROW).json() == {"name": "a"}
    assert get(list[OwnOnly], [ROW]).json() == [{"name": "a"}]
