import json
import re

from cheema import (
    Cheema,
    FileResponse,
    HTTPError,
    PrometheusMiddleware,
    Request,
)
from cheema.app import _host_matches, _scope_host
from cheema.observability import MetricsMiddleware
from cheema.testing import TestClient


def test_slash_redirects_are_valid_urls():
    app = Cheema()
    for path in ("/日本/", "/a b/", "/plain/", "/q?/"):
        app.get(path, name=path)(lambda: 1)
    c = TestClient(app)
    assert c.get("/日本").headers["location"] == "/%E6%97%A5%E6%9C%AC/"
    assert c.get("/a b").headers["location"] == "/a%20b/"
    assert c.get("/plain?x=1&y=2").headers["location"] == "/plain/?x=1&y=2"


def test_slash_redirect_in_a_mounted_app_keeps_the_prefix():
    child, app = Cheema(), Cheema()

    @child.post("/login")
    async def login():
        return 1

    app.mount("/admin", child)
    r = TestClient(app).post("/admin/login/")
    assert (r.status_code, r.headers["location"]) == (307, "/admin/login")


def test_self_hosted_docs_files_in_a_mounted_app(tmp_path):
    for name in ("swagger-ui-bundle.js", "swagger-ui.css", "redoc.standalone.js"):
        (tmp_path / name).write_text(name)
    child, app = Cheema(), Cheema()
    child.enable_docs_self_host(str(tmp_path))
    app.mount("/sub", child)
    c = TestClient(app)
    for page in ("/sub/docs", "/sub/redoc"):
        urls = re.findall(r'(?:src|href)="(/[^"]+)"', c.get(page).text)
        assert urls and all(u.startswith("/sub/") and c.get(u).status_code == 200 for u in urls)
    assert 'src="/_cheema_docs_assets/' in TestClient(child).get("/docs").text
    own = Cheema(swagger_js_url="/js/mine.js")
    app.mount("/own", own)
    assert 'src="/js/mine.js"' in c.get("/own/docs").text  # your own URL stays as you wrote it


def _spa(tmp_path, **options):
    (tmp_path / "index.html").write_text("INDEX")
    (tmp_path / "a.css").write_text("css")
    app = Cheema(**options)

    @app.get("/api/items")
    async def items():
        return []

    app.mount_static("/", str(tmp_path), spa_fallback=True)
    return TestClient(app)


def test_spa_page_is_only_for_get_and_head(tmp_path):
    c = _spa(tmp_path)
    assert c.get("/some/page").text == "INDEX"
    assert c.head("/some/page").status_code == 200
    assert c.get("/api/items").json() == []
    for path in ("/api/items", "/api/typo", "/api/typo/"):
        assert c.post(path).status_code == 404
    assert c.delete("/a.css").status_code == 200  # files answer as before


def test_static_files_and_method_not_allowed(tmp_path):
    c = _spa(tmp_path, method_not_allowed=True)
    r = c.post("/api/items")
    assert (r.status_code, r.headers["allow"]) == (405, "GET, HEAD")
    r = c.delete("/a.css")
    assert (r.status_code, r.headers["allow"]) == (405, "GET, HEAD")
    assert c.get("/a.css").text == "css"
    assert c.post("/api/typo").status_code == 404


def test_head_of_a_file_sends_only_its_headers(tmp_path):
    big = tmp_path / "big.bin"
    with open(big, "wb") as f:
        f.truncate(3_000_000)
    app = Cheema()
    app.mount_static("/files", str(tmp_path))

    @app.get("/download")
    async def download():
        return FileResponse(str(big), filename="big.bin")

    class Own(FileResponse):
        async def send(self, send):
            await super().send(send)

    @app.get("/own")
    async def own():
        return Own(str(big))

    c = TestClient(app)
    for path in ("/files/big.bin", "/download"):
        got, head = c.get(path), c.head(path)
        assert head.content == b"" and head.status_code == 200
        assert head.headers == got.headers and head.headers["content-length"] == "3000000"
    etag = c.get("/download").headers["etag"]
    assert c.head("/download", headers={"if-none-match": etag}).status_code == 304
    assert c.head("/own").headers["content-length"] == "3000000"


def test_static_files_and_mounts_have_one_route_in_metrics(tmp_path):
    (tmp_path / "a.txt").write_text("a")
    events = []
    child, app = Cheema(), Cheema()

    @child.get("/u/{i}")
    async def u(i: int):
        return i

    async def foreign(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    middle = Cheema()
    middle.mount("/in", child)
    app.mount_static("/static", str(tmp_path))
    app.mount("/sub", child)
    app.mount("/mid", middle)
    app.mount("/other", foreign)
    app.mount("/shut", child, auth=lambda req: False)
    app.mount_host("h.test", child)
    app.use_asgi(MetricsMiddleware([lambda e: events.append((e.path, e.route))]))
    c = TestClient(app)
    for path in ("/static/a.txt", '/static/x"} 1', "/sub/u/3", "/mid/in/u/3", "/sub/nope", "/other/a/b", "/shut/u/1"):
        c.get(path)
    c.get("/u/3", headers={"host": "h.test"})
    assert [route for _path, route in events] == [
        "/static/{path}", "/static/{path}", "/sub/u/{i}", "/mid/in/u/{i}", "__unmatched__", "/other/{path}", "/shut/{path}", "/u/{i}",
    ]
    assert events[0][0] == "/static/a.txt"


def test_static_paths_do_not_add_series_to_the_metrics_page(tmp_path):
    app = Cheema()
    app.mount_static("/static", str(tmp_path))
    app.use_asgi(PrometheusMiddleware())
    c = TestClient(app)
    for i in range(20):
        c.get(f"/static/{i}")
    assert set(re.findall(r'route="([^"]*)"', c.get("/metrics").text)) == {"/static/{path}"}


def test_mounts_by_ipv6_host():
    def host(value):
        return _scope_host({"headers": [(b"host", value)]})

    assert host(b"[::1]:8000") == host(b"[::1]") == "[::1]"
    assert host(b"Example.com:80") == "example.com"
    assert _host_matches("[::1]", host(b"[::1]:8000"))


def test_http_error_headers_keep_repeated_names():
    app = Cheema()

    class Slow(HTTPError):
        headers = {"Retry-After": "30"}

    @app.get("/two")
    async def two():
        raise HTTPError(401, "No", headers=[("WWW-Authenticate", "Bearer"), ("x-a", "1"), ("WWW-Authenticate", "Basic")])

    @app.get("/slow")
    async def slow():
        raise Slow(503, "Slow down")

    sent = []

    async def spy(scope, receive, send):
        async def keep(message):
            sent.append(message)
            await send(message)
        await app(scope, receive, keep)

    c = TestClient(spy)
    c.get("/two")
    assert [v for k, v in sent[0]["headers"] if k == b"www-authenticate"] == [b"Bearer", b"Basic"]
    assert c.get("/slow").headers["retry-after"] == "30"
    assert HTTPError(400, headers={"a": "1"}).headers == {"a": "1"}
    assert HTTPError(400).headers is None
    repeated = HTTPError(400, headers=[("a", "1"), ("a", "2")])
    assert repeated.headers["a"] == "2" and repeated.headers.get("b") is None
    assert HTTPError(400, headers=repeated.headers).headers.items() == [("a", "1"), ("a", "2")]


def test_json_encoders_of_the_app_reach_the_reply():
    from cheema.response import APP_ENCODERS

    class Money:
        pass

    seen = []
    child, app = Cheema(strict_json=True), Cheema()
    app.json_encoder(Money, lambda m: "money")

    async def look(req: Request):
        seen.append(APP_ENCODERS.get())
        return 1

    app.get("/x")(look)
    child.get("/x")(look)
    app.mount("/sub", child)

    async def spy(scope, receive, send):
        await app(scope, receive, send)
        seen.append(APP_ENCODERS.get())

    c = TestClient(spy)
    c.get("/x")
    c.get("/sub/x")
    assert [e and set(e) for e in seen] == [{Money}, None, {float}, None]
    assert json.loads(c.get("/x").text) == 1
