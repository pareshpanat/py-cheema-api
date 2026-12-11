import asyncio
import json
from http import HTTPStatus

from cheema import (
    Cheema,
    CheemaSettings,
    HTTPError,
    Model,
    ProblemDetailsResponse,
    RateLimitMiddleware,
    TestClient,
    TrustedHostMiddleware,
)

PROBLEM = "application/problem+json"


def _app(**kwargs):
    app = Cheema(**kwargs)

    class Item(Model):
        name: str

    @app.get("/missing")
    async def missing():
        raise HTTPError(404, "Item not found", {"item_id": 7})

    @app.get("/typed")
    async def typed():
        raise HTTPError(409, "Already exists", problem_type="https://example.com/probs/duplicate")

    @app.get("/boom")
    async def boom():
        raise RuntimeError("secret internals")

    @app.post("/items")
    async def create(item: Item):
        return item

    @app.get("/slow")
    async def slow():
        await asyncio.sleep(1)

    return app


def test_default_error_shape_is_unchanged():
    client = TestClient(_app())
    r = client.get("/missing")
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("application/json")
    assert r.json() == {"error": "Item not found", "detail": {"item_id": 7}}
    assert client.get("/nowhere").json() == {"error": "Not Found"}
    assert client.get("/boom").json() == {"error": "Internal Server Error"}


def test_http_error_as_problem_details():
    client = TestClient(_app(problem_details=True))
    r = client.get("/missing")
    assert r.status_code == 404
    assert r.headers["content-type"] == PROBLEM
    assert r.json() == {"type": "about:blank", "title": "Not Found", "status": 404, "detail": "Item not found", "instance": "/missing", "item_id": 7}

    r = client.get("/typed")
    assert r.json()["type"] == "https://example.com/probs/duplicate"
    assert r.json()["title"] == "Conflict"


def test_validation_error_keeps_errors_list():
    client = TestClient(_app(problem_details=True))
    r = client.post("/items", json={})
    assert r.status_code == 422
    body = r.json()
    assert body["title"] == HTTPStatus(422).phrase
    assert body["detail"] == "Validation Error"
    assert isinstance(body["errors"], list) and body["errors"]


def test_unmatched_route_and_server_errors():
    client = TestClient(_app(problem_details=True))
    r = client.get("/nowhere")
    assert r.status_code == 404
    assert r.json() == {"type": "about:blank", "title": "Not Found", "status": 404, "instance": "/nowhere"}
    r = client.get("/boom")
    assert r.status_code == 500
    assert "secret" not in r.text
    assert r.json()["title"] == "Internal Server Error"


def test_timeout_as_problem_details():
    client = TestClient(_app(problem_details=True, request_timeout=0.01))
    r = client.get("/slow")
    assert r.status_code == 408
    assert r.headers["content-type"] == PROBLEM
    assert r.json()["title"] == "Request Timeout"


def test_static_not_found_as_problem(tmp_path):
    app = Cheema(problem_details=True)
    app.mount_static("/static", str(tmp_path))
    r = TestClient(app).get("/static/nope.css")
    assert r.status_code == 404
    assert r.headers["content-type"] == PROBLEM


def test_custom_exception_handler_still_wins():
    app = _app(problem_details=True)

    @app.exception_handler(HTTPError)
    async def handle(req, exc):
        return {"custom": exc.status}

    assert TestClient(app).get("/missing").json() == {"custom": 404}


def test_problem_details_response_directly():
    resp = ProblemDetailsResponse(403, detail="No access to this project", type="https://example.com/probs/forbidden", instance="/projects/1", project_id=1)
    assert resp.status == 403
    assert dict(resp.headers)[b"content-type"] == b"application/problem+json"
    body = json.loads(bytes(resp.body))
    assert body == {"type": "https://example.com/probs/forbidden", "title": "Forbidden", "status": 403, "detail": "No access to this project", "instance": "/projects/1", "project_id": 1}


def test_problem_detail_mapping_edge_cases():
    from cheema.problem import problem_from_error

    assert problem_from_error(400, "Bad", ["a", "b"])["errors"] == ["a", "b"]
    assert problem_from_error(400, "Bad", "free text")["context"] == "free text"
    clash = problem_from_error(400, "Bad", {"status": "x", "type": "y"})
    assert clash["status"] == 400 and clash["context"] == {"status": "x", "type": "y"}
    assert "detail" not in problem_from_error(418, "Error")
    assert problem_from_error(599, "Odd")["title"] == "Error"


def test_middleware_errors_follow_the_setting():
    for enabled, expected_ct in ((False, "application/json; charset=utf-8"), (True, PROBLEM)):
        app = Cheema(problem_details=enabled)
        app.use_asgi(TrustedHostMiddleware(allowed_hosts=["good.test"]))

        @app.get("/")
        async def root():
            return {}

        r = TestClient(app).get("/", headers={"host": "evil.test"})
        assert r.status_code == 400
        assert r.headers["content-type"] == expected_ct
        if enabled:
            assert r.json()["detail"] == "Invalid Host header"
        else:
            assert r.json() == {"error": "Invalid Host header"}


def test_rate_limit_problem_details():
    app = Cheema(problem_details=True)
    app.use_asgi(RateLimitMiddleware(max_requests=1, window_seconds=60))

    @app.get("/")
    async def root():
        return {}

    client = TestClient(app)
    assert client.get("/").status_code == 200
    r = client.get("/")
    assert r.status_code == 429
    assert r.json()["title"] == "Too Many Requests"


def test_settings_and_openapi():
    settings = CheemaSettings(problem_details=True)
    app = Cheema.from_settings(settings)
    assert app._problem_details is True

    @app.get("/x")
    async def x():
        return {}

    doc = TestClient(app).get("/openapi.json").json()
    responses = doc["paths"]["/x"]["get"]["responses"]
    assert "application/problem+json" in responses["500"]["content"]
    assert "ProblemDetails" in doc["components"]["schemas"]
    assert "ErrorResponse" not in doc["components"]["schemas"]


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("CHEEMA_PROBLEM_DETAILS", "true")
    assert CheemaSettings.from_env().problem_details is True
    monkeypatch.delenv("CHEEMA_PROBLEM_DETAILS")
    assert CheemaSettings.from_env().problem_details is False
