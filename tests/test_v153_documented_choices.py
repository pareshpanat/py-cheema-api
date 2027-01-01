"""Behaviour that the docs describe and apps rely on. A change to any of these belongs in a major version."""
import asyncio
import functools

import pytest

from cheema import (
    AsyncTestClient,
    AuditLog,
    Cheema,
    CORSMiddleware,
    Depends,
    File,
    HTTPError,
    JSONResponse,
    MemoryAuditSink,
    MemoryCache,
    Model,
    RateLimitMiddleware,
    Request,
    RouteCache,
    SecurityPolicy,
    TestClient,
    UploadFile,
    WebSocket,
    bearer_auth,
    public,
)
from cheema.integrations.pagination import PageParams, parse_pagination


class Order(Model):
    items: list[str]
    copy: int = 1


def test_a_field_named_like_a_dict_method_is_read_by_key():
    app = Cheema()

    @app.post("/")
    def create(order: Order):
        return [order["items"], order["copy"], callable(order.items), dict(order.items())]

    sent = {"items": ["tea"], "copy": 2}
    assert TestClient(app).post("/", json=sent).json() == [["tea"], 2, True, sent]


def test_an_optional_model_with_a_default_is_read_from_the_query():
    app = Cheema()

    @app.post("/query")
    def query(order: Order | None = None):
        return order

    @app.post("/body")
    def body(order: Order = None):
        return order

    client = TestClient(app)
    sent = {"items": ["tea"], "copy": 2}
    assert client.post("/query", json=sent).json() is None
    assert client.post("/body", json=sent).json() == sent


def test_which_middleware_runs_in_front_of_a_mounted_app(tmp_path):
    (tmp_path / "a.txt").write_text("a")
    child, app, seen = Cheema(), Cheema(), []
    child.get("/x")(lambda: 1)
    app.get("/own")(lambda: 1)
    app.mount("/child", child)
    app.mount_static("/static", str(tmp_path))

    @app.use
    async def own_routes(req, call_next):
        seen.append(("use", req.path))
        return await call_next(req)

    class Everything:
        def __init__(self, inner):
            self.inner = inner

        async def __call__(self, scope, receive, send):
            if scope["type"] == "http":
                seen.append(("use_asgi", scope["path"]))
            await self.inner(scope, receive, send)

    app.use_asgi(Everything)
    client = TestClient(app)
    for path in ("/own", "/static/a.txt", "/child/x"):
        assert client.get(path).status_code == 200
    assert seen == [
        ("use_asgi", "/own"), ("use", "/own"), ("use_asgi", "/static/a.txt"), ("use", "/static/a.txt"), ("use_asgi", "/child/x"),
    ]


def test_a_heartbeat_keeps_a_client_that_only_listens():
    app = Cheema()

    @app.websocket("/feed")
    async def feed(ws: WebSocket):
        await ws.accept()
        ws.start_heartbeat(interval=0.02, idle_timeout=0.06)
        await ws.receive()

    async def main():
        async with AsyncTestClient(app) as client:
            ws = await client.websocket_connect("/feed")
            return [await asyncio.wait_for(ws.receive(), 1) for _ in range(6)]

    assert [m["text"] for m in asyncio.run(main())] == ["cheema:ping"] * 6


def test_an_error_the_handler_raises_is_not_cached():
    app, runs = Cheema(cache=MemoryCache()), []

    @app.get("/raised", cache=RouteCache(statuses={200, 404}))
    async def raised():
        runs.append("raised")
        raise HTTPError(404, "no such product")

    @app.get("/returned", cache=RouteCache(statuses={200, 404}))
    async def returned():
        runs.append("returned")
        return JSONResponse({"error": "no such product"}, status=404)

    client = TestClient(app)
    for path in ("/raised", "/returned") * 2:
        assert client.get(path).status_code == 404
    assert runs == ["raised", "returned", "raised"]


def test_an_upload_is_always_read_whole():
    app = Cheema()

    @app.post("/")
    async def upload(f: UploadFile = File()):
        first = await f.read()
        f.seek(4)
        rest = f.file.read()
        return [first.decode(), rest.decode(), (await f.read()).decode()]

    assert TestClient(app).post("/", files={"f": b"0123456789"}).json() == ["0123456789", "456789", "0123456789"]


def test_empty_cors_lists_mean_the_defaults():
    app = Cheema()
    app.use_asgi(CORSMiddleware(allow_origins=["https://a.com"], allow_methods=[], allow_headers=[]))
    asked = {"origin": "https://a.com", "access-control-request-method": "DELETE", "access-control-request-headers": "x-id"}
    answer = TestClient(app).options("/x", headers=asked).headers
    assert "DELETE" in answer["access-control-allow-methods"] and answer["access-control-allow-headers"] == "x-id"


def test_an_optional_bearer_token_may_be_missing_but_not_of_another_kind():
    app = Cheema()

    @app.get("/")
    async def who(token=Depends(bearer_auth(auto_error=False))):
        return token

    client = TestClient(app)
    assert client.get("/").json() is None
    assert client.get("/", headers={"authorization": "Bearer abc"}).text == "abc"
    assert client.get("/", headers={"authorization": "Basic dTpw"}).status_code == 401


def test_the_audit_log_names_the_request_only_when_it_gets_it():
    app, kept = Cheema(), MemoryAuditSink()
    app.use_audit(AuditLog([kept]))

    @app.get("/x")
    async def x(req: Request):
        app.audit("order.seen")
        app.audit("order.seen", request=req)

    TestClient(app).get("/x")
    with_request, without = kept.query()
    assert (without.ip, without.method, without.path) == (None, None, None)
    assert (with_request.method, with_request.path) == ("GET", "/x")


@pytest.mark.parametrize(
    ("query", "offset", "limit"),
    [("page=3&size=50", 100, 50), ("offset=100&limit=50", 100, 50), ("page=3&limit=50", 40, 50), ("", 0, 20)],
)
def test_page_goes_with_size_and_offset_with_limit(query, offset, limit):
    app = Cheema()

    @app.get("/")
    async def rows(page: PageParams = Depends(functools.partial(parse_pagination, max_size=60))):
        return [page.offset, page.limit]

    assert TestClient(app).get(f"/?{query}").json() == [offset, limit]


def test_deny_by_default_reports_and_startup_check_refuses():
    def start(**policy):
        app = Cheema(production=True, security=SecurityPolicy(deny_by_default=True, public_docs=True, **policy))
        app.get("/open")(lambda: 1)
        app.get("/marked")(public(lambda: 1))
        found = [item for f in app.security_report() if f.code == "route_without_auth" for item in f.items]
        with TestClient(app) as client:
            return found, client.get("/open").status_code

    found, status = start()
    assert status == 200 and len(found) == 1 and "/open" in found[0]
    with pytest.raises(RuntimeError, match="/open"):
        start(startup_check="refuse")


def test_the_environment_is_read_by_from_env_only(monkeypatch):
    monkeypatch.setenv("CHEEMA_PROBLEM_DETAILS", "true")
    kinds = [TestClient(app).get("/no").headers["content-type"].split(";")[0] for app in (Cheema(), Cheema.from_env())]
    assert kinds == ["application/json", "application/problem+json"]


def test_the_rate_limit_counts_each_path_unless_told_otherwise():
    def statuses(**options):
        app = Cheema()
        app.use_asgi(RateLimitMiddleware(2, 60, **options))
        app.get("/u/{i}")(lambda i: i)
        client = TestClient(app)
        return [client.get(path).status_code for path in ("/u/1", "/u/1", "/u/1", "/u/2")]

    assert statuses() == [200, 200, 429, 200]
    assert statuses(key_func=lambda scope: scope["client"][0]) == [200, 200, 429, 429]


def test_a_plain_generator_runs_in_a_thread_when_the_handler_yields():
    async def main():
        loop, threads = asyncio.get_running_loop(), []
        app = Cheema()

        @app.get("/")
        def rows():
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                threads.append("worker")
            yield {"a": 1}

        async with AsyncTestClient(app) as client:
            reply = await client.get("/")
        assert loop.is_running() and reply.text == '{"a":1}\n'
        return threads

    assert asyncio.run(main()) == ["worker"]
