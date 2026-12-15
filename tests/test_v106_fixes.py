"""Fixes in 1.0.6: date and time objects in response models, dependency parameters
and converter-free paths in the OpenAPI document."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from typing import Annotated, Optional
from uuid import UUID, uuid4

import pytest

from cheema import (
    Body,
    Cheema,
    Depends,
    Form,
    Header,
    HTTPError,
    Model,
    Query,
    Request,
    Response,
    TestClient,
    WebSocket,
)
from cheema.models import compile_model_validator


class Event(Model):
    name: str
    start: datetime
    day: date
    at: Optional[time] = None
    ids: list[UUID] = []
    ends: Optional[datetime] = None


# --- 1. datetime, date, time and UUID objects in response models -------------------

def test_response_model_accepts_datetime_objects():
    app = Cheema()
    event_id = uuid4()

    @app.get("/event", response_model=Event)
    def event():
        return {
            "name": "launch",
            "start": datetime(2026, 12, 15, 10, 30, tzinfo=timezone.utc),
            "day": date(2026, 12, 15),
            "at": time(9, 15),
            "ids": [event_id],
            "ends": None,
        }

    r = TestClient(app).get("/event")
    assert r.status_code == 200
    assert r.json() == {
        "name": "launch",
        "start": "2026-12-15T10:30:00+00:00",
        "day": "2026-12-15",
        "at": "09:15:00",
        "ids": [str(event_id)],
        "ends": None,
    }


def test_response_model_still_accepts_iso_strings():
    app = Cheema()

    @app.get("/event", response_model=Event)
    def event():
        return {"name": "x", "start": "2026-12-15T10:30:00Z", "day": "2026-12-15"}

    r = TestClient(app).get("/event")
    assert r.status_code == 200
    assert r.json()["start"] == "2026-12-15T10:30:00+00:00"


def test_model_validator_keeps_objects_and_checks_dates():
    validate = compile_model_validator(Event)
    start = datetime(2026, 1, 1, 8)
    out = validate({"name": "x", "start": start, "day": date(2026, 1, 2)})
    assert out["start"] is start
    assert out["day"] == date(2026, 1, 2)

    # A datetime at midnight is accepted for a date field, as in Pydantic.
    out = validate({"name": "x", "start": start, "day": datetime(2026, 1, 2)})
    assert out["day"] == date(2026, 1, 2) and type(out["day"]) is date

    with pytest.raises(HTTPError) as exc:
        validate({"name": "x", "start": start, "day": datetime(2026, 1, 2, 5)})
    assert exc.value.detail["errors"][0]["type"] == "value_error.date.not_exact"

    # A date is still not a datetime, and other types are still rejected.
    with pytest.raises(HTTPError):
        validate({"name": "x", "start": date(2026, 1, 1), "day": date(2026, 1, 2)})
    with pytest.raises(HTTPError):
        validate({"name": "x", "start": 1700000000, "day": date(2026, 1, 2)})


def test_request_body_dates_unchanged():
    app = Cheema()

    @app.post("/events")
    def create(event: Event):
        return {"start_type": type(event["start"]).__name__, "day_type": type(event["day"]).__name__}

    client = TestClient(app)
    r = client.post("/events", json={"name": "x", "start": "2026-12-15T10:30:00", "day": "2026-12-15"})
    assert r.status_code == 200
    assert r.json() == {"start_type": "datetime", "day_type": "date"}
    r = client.post("/events", json={"name": "x", "start": "not a date", "day": "2026-12-15"})
    assert r.status_code == 422


# --- 2. dependency parameters in the OpenAPI document -------------------------------

class Pager:
    def __init__(self, limit: Annotated[int, Query(ge=1, le=100)] = 10, offset: int = 0):
        self.limit = limit
        self.offset = offset


def get_tenant(x_tenant: Annotated[str, Header(alias="X-Tenant")]) -> str:
    return x_tenant


def get_scope(tenant: Annotated[str, Depends(get_tenant)], region: str = "eu") -> str:
    return f"{tenant}:{region}"


def audit(request: Request, trace: Optional[str] = None) -> None:
    return None


def _params(app: Cheema, path: str, method: str = "get") -> list[dict]:
    return app.openapi()["paths"][path][method].get("parameters", [])


def test_class_dependency_params_in_openapi():
    app = Cheema()

    @app.get("/items")
    def items(pager: Annotated[Pager, Depends()]):
        return {"limit": pager.limit, "offset": pager.offset}

    params = {p["name"]: p for p in _params(app, "/items")}
    assert set(params) == {"limit", "offset"}
    assert params["limit"]["in"] == "query"
    assert params["limit"]["required"] is False
    assert params["limit"]["schema"] == {"type": "integer", "minimum": 1, "maximum": 100}
    assert params["offset"]["schema"] == {"type": "integer"}

    r = TestClient(app).get("/items?limit=5&offset=2")
    assert r.json() == {"limit": 5, "offset": 2}


def test_nested_and_route_level_dependency_params_in_openapi():
    app = Cheema(dependencies=[Depends(audit)])

    @app.get("/scoped", dependencies=[Depends(get_tenant)])
    def scoped(scope: Annotated[str, Depends(get_scope)], q: Optional[str] = None):
        return {"scope": scope}

    params = _params(app, "/scoped")
    names = [(p["in"], p["name"]) for p in params]
    # Each parameter is listed once, even though get_tenant is used twice.
    assert names == [("query", "trace"), ("header", "X-Tenant"), ("query", "region"), ("query", "q")]
    tenant = next(p for p in params if p["name"] == "X-Tenant")
    assert tenant["required"] is True

    r = TestClient(app).get("/scoped?region=us", headers={"X-Tenant": "acme"})
    assert r.json() == {"scope": "acme:us"}


def test_dependency_body_and_injected_values_not_listed_as_params():
    class Item(Model):
        name: str

    def current_user(request: Request, response: Response, item: Item) -> str:
        return "me"

    app = Cheema()

    @app.post("/items")
    def create(item: Item, response: Response, user: Annotated[str, Depends(current_user)], dry_run: bool = False):
        return {"ok": True}

    params = _params(app, "/items", "post")
    assert [(p["in"], p["name"]) for p in params] == [("query", "dry_run")]
    body = app.openapi()["paths"]["/items"]["post"]["requestBody"]
    assert body["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/Item"}


def test_dependency_form_params_in_openapi():
    def login_form(username: Annotated[str, Form()], password: Annotated[str, Form()]):
        return username

    app = Cheema()

    @app.post("/login")
    def login(user: Annotated[str, Depends(login_form)]):
        return {"user": user}

    body = app.openapi()["paths"]["/login"]["post"]["requestBody"]
    schema = body["content"]["application/x-www-form-urlencoded"]["schema"]
    assert set(schema["properties"]) == {"username", "password"}
    assert sorted(schema["required"]) == ["password", "username"]


def test_required_markers_documented_as_required():
    @dataclass
    class Note:
        text: str

    app = Cheema()

    @app.post("/notes")
    def notes(q: Annotated[str, Query()], note: Note = Body(), page: Annotated[int, Query()] = 1):
        return {}

    params = {p["name"]: p for p in _params(app, "/notes", "post")}
    assert params["q"]["required"] is True
    assert params["page"]["required"] is False
    assert app.openapi()["paths"]["/notes"]["post"]["requestBody"]["required"] is True


def test_websocket_docs_include_dependency_params():
    app = Cheema()

    @app.websocket("/ws/{room:int}")
    async def ws(socket: WebSocket, room: int, pager: Annotated[Pager, Depends()]):
        await socket.accept()

    doc = app.openapi()["x-cheema-websockets"][0]
    assert doc["path"] == "/ws/{room}"
    assert {p["name"] for p in doc["parameters"]} == {"room", "limit", "offset"}


# --- 3. path converters are not part of OpenAPI paths --------------------------------

def test_openapi_paths_drop_converters():
    app = Cheema()

    @app.get("/items/{item_id:int}")
    def item(item_id: int):
        return {"id": item_id}

    @app.get("/files/{name}/{rest:path}")
    def files(name, rest):
        return {"name": name, "rest": rest}

    @app.get("/things/{thing_id:uuid}/{score:float}")
    def thing(thing_id, score):
        return {}

    paths = app.openapi()["paths"]
    assert "/items/{item_id}" in paths
    assert "/files/{name}/{rest}" in paths
    assert "/things/{thing_id}/{score}" in paths
    assert not any(":" in p for p in paths)

    assert _params(app, "/items/{item_id}") == [{"name": "item_id", "in": "path", "required": True, "schema": {"type": "integer"}}]
    # Without an annotation, the converter gives the type.
    thing_params = {p["name"]: p["schema"] for p in _params(app, "/things/{thing_id}/{score}")}
    assert thing_params == {"thing_id": {"type": "string", "format": "uuid"}, "score": {"type": "number"}}

    # Routing still uses the converter.
    client = TestClient(app)
    assert client.get("/items/7").json() == {"id": 7}
    assert client.get("/items/seven").status_code == 404
