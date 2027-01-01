"""Two models with one name in the schema, and ``ClassVar`` on a ``Model``."""
import json
from typing import ClassVar

from cheema import Cheema, Model, TestClient


def _item(module, **fields):
    return type("Item", (Model,), {"__annotations__": fields, "__module__": module})


UserItem = _item("users", name=str)
OrderItem = _item("orders", sku=int)


def test_two_models_with_one_name_get_their_own_schemas():
    app = Cheema()

    @app.post("/users")
    def users(x: UserItem):
        return {}

    @app.post("/orders")
    def orders(x: OrderItem):
        return {}

    doc = app.openapi()
    schemas = doc["components"]["schemas"]
    found = {}
    for path in ("/users", "/orders"):
        ref = doc["paths"][path]["post"]["requestBody"]["content"]["application/json"]["schema"]["$ref"]
        found[path] = set(schemas[ref.rsplit("/", 1)[1]]["properties"])
    assert found == {"/users": {"name"}, "/orders": {"sku"}}
    assert json.dumps(doc) == json.dumps(app._build_openapi_document())  # the same names every time


class Limits(Model):
    registry: ClassVar[dict]
    limit: ClassVar[int] = 5
    name: str


class OldLimits(Model):
    model_config = {"class_var_fields": True}
    limit: ClassVar[int] = 5


def test_a_client_cannot_set_a_class_var():
    app = Cheema()

    @app.post("/limits")
    def limits(x: Limits):
        return x

    reply = TestClient(app).post("/limits", json={"name": "n", "limit": 99, "registry": {}})
    assert reply.json() == {"name": "n", "limit": 5}
    assert "registry" not in app.openapi()["components"]["schemas"]["Limits"]["properties"]


def test_class_var_fields_can_be_switched_back_on():
    app = Cheema()

    @app.post("/limits")
    def limits(x: OldLimits):
        return x

    assert TestClient(app).post("/limits", json={"limit": 99}).json() == {"limit": 99}
