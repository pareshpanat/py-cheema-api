"""Session fixation: a session id an attacker planted must not survive a login."""

from cheema import Cheema, MemorySessionBackend, Request, SessionMiddleware
from cheema.testing import TestClient


def _app(backend=None):
    app = Cheema()
    app.use_asgi(SessionMiddleware(secret_key="s" * 40, cookie_name="sid", backend=backend))

    @app.get("/start")
    async def start(req: Request):
        req.set_session_value("visits", 1)
        return {"ok": True}

    @app.post("/login-plain")
    async def login_plain(req: Request):
        req.set_session_value("user", "victim")
        return {"ok": True}

    @app.post("/login-rotated")
    async def login_rotated(req: Request):
        req.rotate_session()
        req.set_session_value("user", "victim")
        return {"ok": True}

    @app.get("/me")
    async def me(req: Request):
        return {"user": req.session.get("user"), "visits": req.session.get("visits")}

    @app.post("/logout")
    async def logout(req: Request):
        req.clear_session()
        return {"ok": True}

    return app


def _plant(app):
    """An attacker's own anonymous cookie, copied into a victim's browser."""
    attacker = TestClient(app)
    attacker.get("/start")
    victim = TestClient(app)
    victim._cookies.update(attacker._cookies)
    return attacker, victim


def test_without_rotation_a_planted_server_side_session_becomes_the_victims():
    # This documents why rotate_session() exists: the id is kept unless you ask for a new one.
    app = _app(MemorySessionBackend())
    attacker, victim = _plant(app)
    victim.post("/login-plain")
    assert attacker.get("/me").json()["user"] == "victim"


def test_rotate_session_gives_the_victim_a_new_id_and_locks_the_planted_one_out():
    backend = MemorySessionBackend()
    app = _app(backend)
    attacker, victim = _plant(app)
    planted = dict(victim._cookies)
    victim.post("/login-rotated")
    assert victim._cookies["sid"] != planted["sid"]
    assert attacker.get("/me").json() == {"user": None, "visits": None}
    # The victim keeps the data they had before logging in, and is now signed in.
    assert victim.get("/me").json() == {"user": "victim", "visits": 1}
    assert len(backend._store) == 1  # the old id is gone from the store


def test_rotate_session_is_harmless_without_a_backend():
    app = _app()
    client = TestClient(app)
    client.get("/start")
    client.post("/login-rotated")
    assert client.get("/me").json() == {"user": "victim", "visits": 1}


def test_rotate_session_on_a_new_visitor_just_starts_a_session():
    backend = MemorySessionBackend()
    client = TestClient(_app(backend))
    client.post("/login-rotated")
    assert client.get("/me").json()["user"] == "victim"
    assert len(backend._store) == 1


def test_logout_still_clears_after_a_rotation_request():
    backend = MemorySessionBackend()
    app = _app(backend)

    @app.post("/rotate-then-logout")
    async def rotate_then_logout(req: Request):
        req.rotate_session()
        req.clear_session()
        return {"ok": True}

    client = TestClient(app)
    client.post("/login-plain")
    client.post("/rotate-then-logout")
    assert client.get("/me").json()["user"] is None
    assert len(backend._store) == 0
