from datetime import date, datetime, timezone

import pytest

from cheema import APIRouter, Cheema, HTTPError, Request, TestClient


def _routers():
    v1 = APIRouter(tags=["items"])
    v2 = APIRouter(tags=["items"])

    @v1.get("/items/{item_id:int}")
    async def get_item(item_id: int):
        return {"id": item_id, "version": 1}

    @v2.get("/items/{item_id:int}")
    async def get_item_v2(item_id: int, req: Request):
        return {"id": item_id, "version": 2, "self": req.url_path_for("v2:get_item_v2", item_id=item_id)}

    async def health():
        return {"ok": True}

    v1.get("/health")(health)
    v2.get("/health")(health)
    return v1, v2


def test_versions_served_side_by_side():
    app = Cheema()
    v1, v2 = _routers()
    app.include_version("v1", v1)
    app.include_version("v2", v2)
    client = TestClient(app)
    assert client.get("/v1/items/3").json() == {"id": 3, "version": 1}
    assert client.get("/v2/items/3").json() == {"id": 3, "version": 2, "self": "/v2/items/3"}
    assert client.get("/v1/health").status_code == 200
    assert client.get("/v2/health").status_code == 200
    assert "deprecation" not in client.get("/v2/items/1").headers


def test_versioned_route_names_and_operation_ids():
    app = Cheema()
    v1, v2 = _routers()
    app.include_version("v1", v1)
    app.include_version("v2", v2)
    assert app.url_path_for("v1:get_item", item_id=1) == "/v1/items/1"
    assert app.url_path_for("v2:health") == "/v2/health"
    doc = TestClient(app).get("/openapi.json").json()
    op_ids = [op["operationId"] for path in doc["paths"].values() for op in path.values()]
    assert len(op_ids) == len(set(op_ids))
    assert "v1_get_item" in op_ids and "v2_health" in op_ids


def test_deprecated_version_headers_and_openapi():
    app = Cheema()
    v1, v2 = _routers()
    app.include_version(
        "v1",
        v1,
        deprecated=date(2026, 1, 1),
        sunset=datetime(2027, 6, 30, 12, 0, tzinfo=timezone.utc),
        link="https://example.com/migrate-to-v2",
    )
    app.include_version("v2", v2)
    client = TestClient(app)
    r = client.get("/v1/items/1")
    assert r.status_code == 200
    stamp = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())
    assert r.headers["deprecation"] == f"@{stamp}"
    assert r.headers["sunset"] == "Wed, 30 Jun 2027 12:00:00 GMT"
    assert r.headers["link"] == '<https://example.com/migrate-to-v2>; rel="deprecation"; type="text/html"'
    doc = client.get("/openapi.json").json()
    assert doc["paths"]["/v1/health"]["get"]["deprecated"] is True
    assert doc["paths"]["/v2/health"]["get"].get("deprecated", False) is False
    assert app.api_versions["v1"] == {
        "version": "v1",
        "prefix": "/v1",
        "deprecated": True,
        "sunset": "Wed, 30 Jun 2027 12:00:00 GMT",
        "link": "https://example.com/migrate-to-v2",
    }


def test_deprecated_true_marks_openapi_without_date_header():
    app = Cheema()
    v1, _ = _routers()
    app.include_version("v1", v1, deprecated=True, sunset="Sat, 01 May 2027 00:00:00 GMT")
    r = TestClient(app).get("/v1/health")
    assert "deprecation" not in r.headers
    assert r.headers["sunset"] == "Sat, 01 May 2027 00:00:00 GMT"


def test_sunset_only_link_uses_sunset_relation():
    app = Cheema()
    v1, _ = _routers()
    app.include_version("v1", v1, sunset=date(2027, 1, 1), link="https://example.com/sunset")
    r = TestClient(app).get("/v1/health")
    assert r.headers["link"].endswith('rel="sunset"; type="text/html"')
    assert r.headers["sunset"] == "Fri, 01 Jan 2027 00:00:00 GMT"


def test_custom_prefix_and_validation():
    app = Cheema()
    v1, _ = _routers()
    app.include_version("2024-01-01", v1, prefix="/api/2024-01-01")
    assert TestClient(app).get("/api/2024-01-01/health").status_code == 200
    assert app.url_path_for("2024-01-01:health") == "/api/2024-01-01/health"
    with pytest.raises(ValueError):
        app.include_version("", v1)
    with pytest.raises(ValueError):
        app.include_version("v/1", v1)
    with pytest.raises(ValueError):
        app.include_version("v3", v1, prefix="v3")


def test_errors_on_deprecated_versions_keep_working():
    app = Cheema()
    v1 = APIRouter()

    @v1.get("/fail")
    async def fail():
        raise HTTPError(400, "Bad input")

    app.include_version("v1", v1, deprecated=date(2026, 1, 1))
    r = TestClient(app).get("/v1/fail")
    assert r.status_code == 400
    assert r.json()["error"] == "Bad input"
