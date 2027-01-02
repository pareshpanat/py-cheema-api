"""Session changes reach the visitor wherever in the app they are made."""
from __future__ import annotations

import asyncio
import logging

import pytest

from cheema import (
    Cheema,
    CSRFMiddleware,
    HTTPError,
    MemorySessionBackend,
    Request,
    SessionMiddleware,
    WebSocket,
)
from cheema.middleware import ProxyHeadersMiddleware
from cheema.testing import AsyncTestClient, TestClient

KEY = "s" * 40


def accounts() -> Cheema:
    app = Cheema()

    @app.post("/login")
    async def login(req: Request):
        req.set_session_value("user", "ada")
        return 1

    @app.post("/replace")
    async def replace(req: Request):
        req.set_session({"user": "bob"})
        return req.session

    @app.post("/login-rotated")
    async def login_rotated(req: Request):
        req.rotate_session()
        req.set_session_value("user", "ada")
        return 1

    @app.post("/logout")
    async def logout(req: Request):
        req.clear_session()
        return req.session

    @app.get("/me")
    async def me(req: Request):
        return [req.session.get("user")]

    return app


def copies_the_scope(app):
    async def wrapped(scope, receive, send):
        await app(dict(scope), receive, send)

    return wrapped


def in_a_mount():
    app = Cheema()
    app.mount("/a", accounts())
    return app, "/a"


def in_a_mount_in_a_mount():
    app, prefix = in_a_mount()
    outer = Cheema()
    outer.mount("/o", app)
    return outer, "/o" + prefix


def behind_a_copying_middleware():
    app = accounts()
    app.use_asgi(copies_the_scope)
    return app, ""


def plain():
    return accounts(), ""


@pytest.mark.parametrize("backend", [MemorySessionBackend, lambda: None], ids=["backend", "cookie"])
@pytest.mark.parametrize("build", [plain, in_a_mount, in_a_mount_in_a_mount, behind_a_copying_middleware])
def test_sign_in_and_out_work_in_every_copy_of_the_scope(build, backend):
    app, prefix = build()
    store = backend()
    # Added after the app's own middleware, and so inside it: wrapped by hand to be outermost.
    served = SessionMiddleware(KEY, backend=store)(app)
    client = TestClient(served)

    assert "set-cookie" in client.post(prefix + "/login").headers
    assert client.get(prefix + "/me").json()[0] == "ada"
    first = dict(client._cookies)
    assert client.post(prefix + "/replace").json() == {"user": "bob"}
    assert client.get(prefix + "/me").json()[0] == "bob"
    client.post(prefix + "/login-rotated")
    assert client.get(prefix + "/me").json()[0] == "ada"
    if store is not None:
        assert client._cookies != first
        planted = TestClient(served)
        planted._cookies.update(first)
        assert planted.get(prefix + "/me").json()[0] is None
    out = client.post(prefix + "/logout")
    assert out.json() == {} and "Max-Age=0" in out.headers["set-cookie"]
    assert client._cookies == {}
    assert store is None or store._store == {}


@pytest.mark.parametrize("session_first", [True, False])
def test_sign_in_works_next_to_proxy_headers_in_either_order(session_first):
    app = accounts()
    mws = [SessionMiddleware(KEY), ProxyHeadersMiddleware()]
    for mw in mws if session_first else reversed(mws):
        app.use_asgi(mw)

    def behind_proxy(served):
        async def wrapped(scope, receive, send):
            await served({**scope, "client": ("127.0.0.1", 1)}, receive, send)

        return wrapped

    client = TestClient(behind_proxy(app))
    headers = {"x-forwarded-for": "203.0.113.9"}
    assert "set-cookie" in client.post("/login", headers=headers).headers
    assert client.get("/me", headers=headers).json()[0] == "ada"
    client.post("/logout", headers=headers)
    assert client._cookies == {}


def test_the_last_change_wins_whichever_app_made_it():
    child = accounts()
    app = Cheema()
    app.use_asgi(SessionMiddleware(KEY))

    @app.use
    async def visits(req, call_next):
        if req.path.endswith("/outer-clears"):
            req.clear_session()
        else:
            req.set_session_value("visits", req.session.get("visits", 0) + 1)
        return await call_next()

    app.mount("/a", child)
    app.get("/seen")(lambda req: req.session)
    client = TestClient(app)
    client.post("/a/login")
    client.get("/seen")
    assert "Max-Age=0" in client.post("/a/logout").headers["set-cookie"]


def test_keys_written_straight_into_the_scope_still_count():
    app = Cheema()

    def old_style(inner):
        async def wrapped(scope, receive, send):
            if scope["path"] == "/old":
                scope["cheema.session"] = {"user": "eve"}
                scope["cheema.session_dirty"] = True
            elif scope["path"] == "/old-clear":
                scope["cheema.session_clear"] = True
            await inner(scope, receive, send)

        return wrapped

    app.use_asgi(SessionMiddleware(KEY))
    app.use_asgi(CSRFMiddleware())
    app.use_asgi(old_style)

    @app.get("/old")
    async def old(req: Request):
        req.set_session_value("more", 1)
        return [req.session.get("user"), req.scope["cheema.session_dirty"], req.scope["cheema.session"]["more"]]

    @app.get("/old-clear")
    async def old_clear(req: Request):
        return 1

    @app.get("/me")
    async def me(req: Request):
        return [req.session.get("user")]

    client = TestClient(app)
    assert client.get("/old").json() == ["eve", True, 1]
    assert client.get("/me").json()[0] == "eve"
    client.get("/old-clear")
    assert "session" not in client._cookies


def test_what_was_read_before_a_change_stays_as_it_was():
    app = Cheema()
    app.use_asgi(SessionMiddleware(KEY))

    @app.get("/")
    async def home(req: Request):
        req.set_session({"user": "ada"})
        before = req.session
        req.clear_session()
        return [before, req.session]

    assert TestClient(app).get("/").json() == [{"user": "ada"}, {}]


def test_without_the_middleware_a_session_lasts_one_request():
    app = accounts()
    assert TestClient(app).post("/replace").json() == {"user": "bob"}


def test_csrf_in_a_mounted_app_keeps_its_token_in_the_session():
    child = Cheema()
    child.use_asgi(CSRFMiddleware())

    @child.get("/form")
    async def form(req: Request):
        return [req.csrf_token]

    @child.post("/send")
    async def send(req: Request):
        return [req.session.get("csrf_token")]

    app = Cheema()
    app.use_asgi(SessionMiddleware(KEY, backend=MemorySessionBackend()))
    app.mount("/c", child)
    client = TestClient(app)
    token = client.get("/c/form").json()[0]
    assert set(client._cookies) == {"session", "csrftoken"}
    assert client.post("/c/send").status_code == 403
    assert client.post("/c/send", headers={"x-csrf-token": token}).json() == [token]


def test_a_websocket_in_a_mounted_app_reads_the_session():
    child = Cheema()

    @child.websocket("/ws")
    async def ws(ws: WebSocket):
        await ws.accept()
        await ws.send_json(ws.session)

    app = accounts()
    app.use_asgi(SessionMiddleware(KEY))
    app.mount("/c", child)
    client = TestClient(app)
    client.post("/login")

    async def main():
        other = AsyncTestClient(app)
        other._cookies.update(client._cookies)
        session = await other.websocket_connect("/c/ws")
        try:
            return await session.receive_json()
        finally:
            await session.close()

    assert asyncio.run(main()) == {"user": "ada"}


def slow_app(backend):
    app = accounts()
    app.use_asgi(SessionMiddleware(KEY, backend=backend))
    gate = {"started": asyncio.Event(), "go": asyncio.Event()}

    @app.post("/slow")
    async def slow(req: Request, rotate: int = 0):
        gate["started"].set()
        await gate["go"].wait()
        if rotate:
            req.rotate_session()
        req.set_session_value("seen", 1)
        return 1

    return app, gate


@pytest.mark.parametrize("end", ["/logout", "/login-rotated"])
def test_a_request_still_running_at_sign_out_does_not_bring_the_session_back(end):
    backend = MemorySessionBackend()

    async def main():
        app, gate = slow_app(backend)
        client = AsyncTestClient(app)
        await client.post("/login")
        old = dict(client._cookies)
        other = AsyncTestClient(app)
        other._cookies.update(old)
        running = asyncio.ensure_future(other.post("/slow"))
        await gate["started"].wait()
        await client.post(end)
        gate["go"].set()
        late = await running
        assert late.status_code == 200 and "set-cookie" not in late.headers
        thief = AsyncTestClient(app)
        thief._cookies.update(old)
        return (await thief.get("/me")).json()[0]

    assert asyncio.run(main()) is None


def test_a_sign_in_still_works_when_the_old_session_ended_meanwhile():
    backend = MemorySessionBackend()

    async def main():
        app, gate = slow_app(backend)
        client = AsyncTestClient(app)
        await client.post("/login")
        running = asyncio.ensure_future(client.post("/slow?rotate=1"))
        await gate["started"].wait()
        backend._store.clear()
        gate["go"].set()
        assert "set-cookie" in (await running).headers

    asyncio.run(main())


def test_a_known_cookie_whose_session_the_store_lost_can_sign_in():
    backend = MemorySessionBackend()
    app = accounts()
    app.use_asgi(SessionMiddleware(KEY, backend=backend))
    client = TestClient(app)
    client.post("/login")
    backend._store.clear()  # as after a restart
    assert client.get("/me").json()[0] is None
    client.post("/login")
    assert client.get("/me").json()[0] == "ada"


def test_expired_sessions_are_dropped_from_memory(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr("cheema.middleware.time.time", lambda: now[0])
    backend = MemorySessionBackend()
    for n in range(50):
        backend.set(f"s{n}", {"n": n}, 30)
    backend.set("forever", {"n": 0}, 0)
    now[0] += 31
    backend.set("new", {}, 30)
    assert set(backend._store) == {"forever", "new"}
    assert backend.get("forever") == {"n": 0}


def test_the_shared_state_has_the_keys_caches_look_at():
    app = Cheema()
    app.use_asgi(SessionMiddleware(KEY))
    app.use_asgi(CSRFMiddleware())
    seen = []

    @app.get("/")
    async def home(req: Request):
        state = req.scope["cheema.session_state"]

        def now():
            return tuple(bool(state[k]) for k in ("dirty", "clear", "rotate", "csrf_read"))

        seen.append(now())  # the new CSRF token alone doesn't make it dirty
        assert req.csrf_token and now() == (False, False, False, True)
        req.rotate_session()
        assert now() == (True, False, True, True)
        req.clear_session()
        assert now() == (False, True, False, True)
        return 1

    assert TestClient(app).get("/").status_code == 200
    assert seen == [(False, False, False, False)]


def test_options_that_could_never_work_are_refused_at_the_start():
    for name in ("shake_128", "nonsense"):
        with pytest.raises(ValueError, match="signer_digest"):
            SessionMiddleware(KEY, signer_digest=name)
    for name in ("sha512_256", "sha256", "SHA512", "blake2b"):
        app = accounts()
        app.use_asgi(SessionMiddleware(KEY, signer_digest=name))
        client = TestClient(app)
        client.post("/login")
        assert client.get("/me").json()[0] == "ada"


def test_a_session_without_an_age_limit_lasts_until_the_browser_closes():
    app = accounts()
    app.use_asgi(SessionMiddleware(KEY, max_age=0))
    client = TestClient(app)
    assert "max-age" not in client.post("/login").headers["set-cookie"].lower()
    assert client.get("/me").json()[0] == "ada"


def test_half_a_surrogate_pair_can_be_kept_in_a_session():
    app = Cheema()
    app.use_asgi(SessionMiddleware(KEY))

    @app.post("/")
    async def keep(req: Request):
        req.set_session_value("name", "\ud800é")
        return 1

    @app.get("/")
    async def kept(req: Request):
        if req.session["name"] != "\ud800é":
            raise HTTPError(500)
        return 1

    client = TestClient(app)
    assert client.post("/").status_code == 200
    assert client.get("/").status_code == 200


def _session_app(**options):
    app = Cheema()
    app.use_asgi(SessionMiddleware(secret_key="s" * 40, **options))

    @app.get("/change")
    async def change(req: Request):
        req.session["cart"] = ["a"]
        return "ok"

    @app.get("/nested")
    async def nested(req: Request):
        req.session["kept"].append("b")
        return "ok"

    @app.get("/saved")
    async def saved(req: Request):
        kept = req.session.get("kept", [])
        kept.append("b")
        req.set_session_value("kept", kept)
        return req.session

    @app.get("/read")
    async def read(req: Request):
        return req.session

    @app.get("/odd")
    async def odd(req: Request):
        req.session[("a", 1)] = object()
        return "ok"

    return app


@pytest.mark.parametrize("server_side", [False, True])
@pytest.mark.parametrize("path", ["/change", "/nested"])
def test_a_session_changed_in_place_is_not_saved_and_that_is_logged_once(server_side, path, caplog):
    client = TestClient(_session_app(**({"backend": MemorySessionBackend()} if server_side else {})))
    with caplog.at_level(logging.WARNING):
        client.get("/saved")
        client.get("/read")
        assert not [r for r in caplog.records if getattr(r, "event", "") == "session.change_lost"]
        for _ in range(3):
            assert client.get(path).text == "ok"
    told = [r for r in caplog.records if getattr(r, "event", "") == "session.change_lost"]
    assert len(told) == 1 and "set_session_value()" in told[0].getMessage()
    assert told[0].route == path


def test_a_session_value_that_cannot_be_compared_is_no_error(caplog):
    client = TestClient(_session_app())
    with caplog.at_level(logging.WARNING):
        assert client.get("/odd").text == "ok"


def test_a_session_value_whose_repr_fails_is_no_error():
    class Detached:
        def __repr__(self):
            raise AttributeError("not loaded")

    app = _session_app()

    @app.get("/keep")
    async def keep(req: Request):
        req.session["user"] = Detached()
        return "ok"

    assert TestClient(app).get("/keep").text == "ok"


def test_sessions_are_not_checked_for_lost_changes_for_good(monkeypatch):
    import cheema.request as request_module

    compared: list = []
    as_text = request_module.session_as_text
    monkeypatch.setattr(request_module, "session_as_text", lambda data: compared.append(1) or as_text(data))
    client = TestClient(_session_app())
    for _ in range(1010):
        client.get("/read")
    assert len(compared) == 1000

    compared.clear()
    app = _session_app(backend=MemorySessionBackend())

    @app.get("/large")
    async def large(req: Request):
        req.set_session({"text": "x" * 30_000})
        return "ok"

    client = TestClient(app)
    client.get("/large")
    for _ in range(5):
        client.get("/read")
    assert len(compared) == 1  # a large one takes too long to check each time
