"""Types named before they are defined."""
from __future__ import annotations

import asyncio
import warnings
from datetime import date

import pytest

from cheema import (
    APIRouter,
    AsyncTestClient,
    Cheema,
    Depends,
    Model,
    TestClient,
    WebSocket,
)

try:
    from pydantic import BaseModel
except ImportError:  # optional: the pydantic case is skipped, the rest still runs
    BaseModel = None


class Early(Model):
    a: int


class Holds(Model):  # names a class defined at the bottom of this file
    inner: LaterModel


def _need(body: LaterModel):
    return body["a"]


def _app(**kwargs):
    app = Cheema(response_model_from_annotation=True, **kwargs)

    @app.post("/pydantic")
    def pydantic_body(body: LaterPydantic):
        return {"a": body.a}

    @app.post("/model")
    def model_body(body: LaterModel):
        return {"a": body.a}

    @app.post("/nested")
    def nested_body(body: Holds):
        return {"a": body["inner"]["a"]}

    @app.post("/depends")
    def depends(a=Depends(_need)):
        return {"a": a}

    @app.get("/out/early", response_model="Early")
    def out_early():
        return {"a": 1, "password": "x"}

    @app.get("/out/later", response_model="LaterModel")
    def out_later():
        return {"a": 1, "password": "x"}

    @app.get("/out/list", response_model=list["LaterModel"])
    def out_list():
        return [{"a": 1, "password": "x"}]

    @app.get("/out/nested", response_model=Holds)
    def out_nested():
        return {"inner": {"a": 1, "password": "x"}}

    @app.get("/out/annotation")
    def out_annotation() -> LaterModel:
        return {"a": 1, "password": "x"}

    router = APIRouter()

    @router.post("/model")
    def routed(body: LaterModel):
        return {"a": body.a}

    app.include_version("v1", router, deprecated=date(2026, 1, 1))
    return app


APP = _app()  # built here, before the classes below exist


@pytest.mark.parametrize("path, sent", [
    pytest.param("/pydantic", {"a": 1}, marks=pytest.mark.skipif(BaseModel is None, reason="no pydantic")),
    ("/model", {"a": 1}), ("/depends", {"a": 1}), ("/v1/model", {"a": 1}),
    ("/nested", {"inner": {"a": 1}}),
])
def test_a_body_class_defined_later_is_read_and_checked(path, sent):
    client = TestClient(APP)
    assert client.post(path, json=sent).json() == {"a": 1}
    bad = {"inner": {"a": "no"}} if path == "/nested" else {"a": "no"}
    assert client.post(path, json=bad).status_code == 422


@pytest.mark.parametrize("path, expected", [
    ("/out/early", {"a": 1}), ("/out/later", {"a": 1}), ("/out/list", [{"a": 1}]),
    ("/out/nested", {"inner": {"a": 1}}), ("/out/annotation", {"a": 1}),
])
def test_a_reply_is_filtered_by_a_name(path, expected):
    assert TestClient(APP).get(path).json() == expected


def test_the_schema_knows_the_later_classes():
    spec = _app().openapi()  # no request has been made
    assert spec["paths"]["/model"]["post"]["requestBody"]
    assert {"LaterModel", "LaterPydantic", "Holds"} <= set(spec["components"]["schemas"])


def test_what_a_version_added_to_a_route_is_kept():
    spec = APP.openapi()
    assert spec["paths"]["/v1/model"]["post"]["deprecated"] is True
    assert TestClient(APP).post("/v1/model", json={"a": 1}).headers["deprecation"]


def test_the_switch_leaves_replies_as_before_and_still_reads_bodies():
    client = TestClient(_app(resolve_later_response_models=False))
    assert client.get("/out/early").json() == {"a": 1, "password": "x"}
    assert client.get("/out/later").json() == {"a": 1, "password": "x"}
    assert client.post("/model", json={"a": "no"}).status_code == 422


def test_a_name_that_never_appears_warns_once_and_keeps_answering():
    app = Cheema()

    @app.get("/x", response_model="Nowhere")
    def x():
        return {"a": 1}

    client = TestClient(app)
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        assert client.get("/x").json() == {"a": 1}
        assert client.get("/x").json() == {"a": 1}
    assert len([w for w in seen if "Nowhere" in str(w.message)]) == 1


def test_a_class_defined_after_the_first_use_is_still_picked_up():
    namespace: dict = {"__name__": "late"}
    exec(compile('''
from __future__ import annotations
from cheema import Cheema, Model
app = Cheema()

@app.get("/x", response_model="Late")
def x():
    return {"a": 1, "password": "x"}
''', "late", "exec", dont_inherit=True), namespace)
    import sys
    import types

    module = types.ModuleType("late")
    module.__dict__.update(namespace)
    sys.modules["late"] = module
    try:
        app = namespace["app"]
        with pytest.warns(UserWarning, match="Late"):
            app.openapi()
        exec("class Late(Model):\n    a: int\n", namespace)
        assert TestClient(app).get("/x").json() == {"a": 1}
    finally:
        del sys.modules["late"]


def test_a_websocket_parameter_class_defined_later():
    app = Cheema()

    @app.websocket("/ws")
    async def ws(socket: WebSocket, limit: LaterAlias = 3):
        await socket.accept()
        await socket.send_json({"limit": limit})

    async def scenario():
        async with AsyncTestClient(app) as client:
            socket = await client.websocket_connect("/ws", params={"limit": "5"})
            assert await socket.receive_json() == {"limit": 5}
            await socket.close()

    asyncio.run(scenario())


class LaterModel(Model):
    a: int


class LaterPydantic(BaseModel or Model):
    a: int


LaterAlias = int
