"""Roles and scopes, the bearer guard, the attempt store and stored password hashes."""
import enum
import time

import pytest

from cheema import (
    Cheema,
    Depends,
    HTTPError,
    LoginGuard,
    MemoryAttemptStore,
    Request,
    RoleHierarchy,
    Security,
    hash_password,
    needs_rehash,
    require_roles,
    require_scopes,
    roles_of,
    verify_password,
)
from cheema.integrations.auth import build_bearer_guard, build_scope_guard
from cheema.testing import TestClient


class Role(str, enum.Enum):
    ADMIN = "admin"
    EDITOR = "editor"


class Level(enum.Enum):
    TOP = 1


def status(check_of, user):
    app = Cheema()

    @app.get("/")
    async def read(me=Depends(check_of(lambda: user))):
        return 1

    with TestClient(app) as c:
        return c.get("/").status_code


def test_a_claim_whose_name_has_dots():
    name = "https://app.example.com/roles"
    assert roles_of({name: ["admin"]}, name) == {"admin"}
    assert roles_of({"realm": {"roles": ["a"]}}, "realm.roles") == {"a"}
    assert roles_of({"realm.roles": ["b"], "realm": {"roles": ["a"]}}, "realm.roles") == {"b"}
    assert status(lambda u: require_roles("admin", user=u, claim=name), {name: ["admin"]}) == 200
    assert status(lambda u: require_scopes("read", user=u, claim=name), {name: "read write"}) == 200
    assert status(lambda u: require_roles("admin", user=u, claim=name), {"roles": ["admin"]}) == 403


def test_enum_roles_match_by_value_and_by_member():
    assert roles_of({"roles": [Role.ADMIN]}) == {"admin"} == roles_of({"roles": Role.ADMIN})
    for wanted in ("admin", Role.ADMIN, "Role.ADMIN"):
        assert status(lambda u, w=wanted: require_roles(w, user=u), {"roles": [Role.ADMIN]}) == 200
        assert status(lambda u, w=wanted: require_roles(w, user=u), {"roles": [Role.EDITOR]}) == 403
        assert status(lambda u, w=wanted: require_roles(w, user=u), {"roles": {Role.ADMIN: False}}) == 403
    assert status(lambda u: require_roles(Role.ADMIN, user=u), {"roles": ["admin"]}) == 200
    assert status(lambda u: require_roles("Level.TOP", user=u), {"roles": [Level.TOP]}) == 200
    above = RoleHierarchy({Role.ADMIN: [Role.EDITOR]})
    assert status(lambda u: require_roles("editor", user=u, hierarchy=above), {"roles": [Role.ADMIN]}) == 200


def test_roles_in_a_dict_that_says_no():
    roles = {"a": True, "b": "true", "c": 1, "d": False, "e": "false", "f": "0", "g": " No ", "h": "off", "i": "", "j": None}
    assert roles_of({"roles": roles}) == {"a", "b", "c"}


def guarded(parser, need=(), **header):
    app = Cheema()
    guard = build_scope_guard(build_bearer_guard(token_parser=parser), required_scopes=list(need))

    @app.get("/")
    async def read(ctx=guard):
        return sorted(ctx.scopes)

    with TestClient(app) as c:
        return c.get("/", headers=header or {"authorization": "Bearer x"})


def test_the_bearer_guard_answers_401_for_any_bad_token():
    def refuse(token):
        raise ValueError("not a token")

    async def refuse_later(token):
        raise KeyError("kid")

    def teapot(token):
        raise HTTPError(418, "no")

    assert guarded(refuse).status_code == 401 and guarded(refuse_later).status_code == 401
    assert guarded(teapot).status_code == 418
    assert guarded(lambda t: {}, x="1").status_code == 401
    assert guarded(lambda t: {}, authorization="Basic abc").status_code == 401


@pytest.mark.parametrize(
    "claims, scopes",
    [
        ({"scope": "read write"}, ["read", "write"]), ({"scopes": ["read"]}, ["read"]), ({"scopes": "read write"}, ["read", "write"]),
        ({"scope": ["read"]}, ["read"]), ({"scope": "", "scopes": ["read"]}, []), ({"scope": 5}, []), ({}, []),
    ],
)
def test_the_bearer_guard_reads_scopes_as_text_or_a_list(claims, scopes):
    assert guarded(lambda t: claims).json() == scopes
    assert guarded(lambda t: claims, ["a"]).status_code == 403


def test_the_scope_guard_keeps_the_scopes_it_was_given():
    app = Cheema()
    bearer = build_bearer_guard(token_parser=lambda token: {"scope": token.replace("+", " ")})
    guard = build_scope_guard(Security(bearer.call, scopes=["read"]), required_scopes=["write"])

    @app.get("/")
    async def read(ctx=guard):
        return 1

    with TestClient(app) as c:
        assert [c.get("/", headers={"authorization": f"Bearer {t}"}).status_code for t in ("read", "write", "read+write")] == [403, 403, 200]


def test_the_scope_guard_reads_claims_in_a_dict():
    for given, need in ((["read"], []), ([], ["read"])):
        app = Cheema()

        async def claims(req: Request):
            return {"scope": req.headers["x-scope"]}

        @app.get("/")
        async def read(ctx=build_scope_guard(Security(claims, scopes=given), required_scopes=need)):
            return 1

        with TestClient(app) as c:
            assert [c.get("/", headers={"x-scope": s}).status_code for s in ("write", "read write")] == [403, 200]


class Req:
    def __init__(self, ip):
        self.scope = {"client": (ip, 1)}


def attempt(guard, user, ip):
    req = Req(ip)  # one request: a second one would count as a second attempt
    try:
        guard.check(req, user)
    except HTTPError as exc:
        return exc.status
    return guard.failure(req, user)


def test_the_attempt_store_keeps_to_its_size():
    store = MemoryAttemptStore(max_keys=100)
    guard = LoginGuard(store=store, max_failures=1)
    for i in range(2000):
        attempt(guard, f"u{i}", f"10.0.{i // 256}.{i % 256}")
    assert len(store) <= 200
    assert attempt(guard, "u1999", "10.0.7.207") == 429  # the newest locks are still there


def test_locks_that_ended_do_not_pile_up():
    store = MemoryAttemptStore()
    for i in range(50):
        store.lock(f"k{i}", 10.0)
    store.lock("later", 1000.0)
    for i in range(60):
        store.hit(f"new{i}", 5.0, 20.0)
    assert list(store._locks) == ["later"] and store.locked_until("later", 20.0) == 1000.0


def test_a_name_under_attack_is_not_forgotten_first():
    guard = LoginGuard(store=MemoryAttemptStore(max_keys=100), max_failures_per_ip=None)
    results = []
    for i in range(600):
        if i % 22 == 0:
            results.append(attempt(guard, "victim", "6.6.6.6"))
        attempt(guard, f"junk{i}", f"10.0.{i // 256}.{i % 256}")
    assert 429 in results


def test_a_cut_off_password_hash_matches_nothing():
    stored = hash_password("right", log_n=4)
    head, digest = stored.rsplit("$", 1)
    assert verify_password("right", stored)
    for kept in (2, 8, 20):
        cut = f"{head}${digest[:kept]}"
        assert not verify_password("right", cut) and needs_rehash(cut)
    started = time.perf_counter()
    assert not any(verify_password(f"guess{i}", f"{head}${digest[:2]}") for i in range(3))
    assert time.perf_counter() - started < 10
