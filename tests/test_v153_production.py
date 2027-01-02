"""The production check: what counts as auth, where secrets are looked for, mounts, and field markers."""
import dataclasses
import sys
import time
from typing import Annotated, ClassVar, Optional

import pytest

from cheema import (
    Body,
    Cheema,
    Depends,
    File,
    Form,
    Model,
    Query,
    Security,
    SecurityPolicy,
    SessionMiddleware,
    UploadFile,
    auth_check,
    field,
    jwt_auth,
    oauth2_authorization_code,
    oauth2_bearer,
    oauth2_client_credentials,
    require_roles,
)
from cheema.production import rate_limit_key
from cheema.testing import TestClient

CLOSED = {"openapi_url": None, "docs_url": None, "redoc_url": None}
STRONG = "Zx9qwertyuiopasdfghjklzxcvbnm1234567"
DENY = SecurityPolicy(deny_by_default=True)


def items(app, code, policy=None):
    return [item for f in app.security_report(policy) if f.code == code for item in f.items]


def test_documenting_security_is_not_an_auth_check():
    app = Cheema(production=True, security=SecurityPolicy.strict(), **CLOSED)

    @app.get("/payroll", security=[{"BearerAuth": []}])
    async def payroll():
        return 1

    with pytest.raises(RuntimeError, match="/payroll"), TestClient(app) as c:
        c.get("/payroll")


def test_ways_to_say_that_a_documented_route_is_covered():
    @auth_check
    async def mine():
        return "ann"

    app = Cheema(security=SecurityPolicy(deny_by_default=True, public_paths=["/open"]), **CLOSED)
    app.get("/open", security=[{"B": []}])(lambda: 1)
    app.get("/mine", security=[{"B": []}], dependencies=[Depends(mine)])(lambda: 1)
    app.get("/jwt", dependencies=[Security(jwt_auth(STRONG), scopes=["a"])])(lambda: 1)
    assert items(app, "route_without_auth") == []

    class Gate:
        def __init__(self, app=None):
            self.app = app

        async def __call__(self, scope, receive, send, nxt=None):
            raise AssertionError

    covered = Cheema(security=DENY, **CLOSED)
    covered.get("/x", security=[{"B": []}])(lambda: 1)
    assert items(covered, "route_without_auth")
    covered.middleware._asgi_mws.append(auth_check(Gate()))
    assert items(covered, "route_without_auth") == []


def route(dependency):
    return lambda app: app.get("/", dependencies=[Depends(dependency)])(lambda: 1)


@pytest.mark.parametrize(
    "use",
    [
        lambda s: route(oauth2_bearer("/t", secret=s)),
        lambda s: route(oauth2_authorization_code("/a", "/t", secret=s)),
        lambda s: route(oauth2_client_credentials("/t", secret=s)),
        lambda s: route(require_roles("a", user=oauth2_bearer("/t", secret=s))),
        lambda s: lambda app: app.use_asgi(SessionMiddleware(secret_key=STRONG, secret_key_fallbacks=[s])),
        lambda s: lambda app: app.add_actuator(auth=jwt_auth(s)),
        lambda s: lambda app: app.add_actuator(auth=Depends(oauth2_bearer("/t", secret=s))),
        lambda s: lambda app: app.add_status_route(auth=jwt_auth(s)),
        lambda s: lambda app: app.mount("/c", Cheema(**CLOSED), auth=Security(jwt_auth(s), scopes=["a"])),
        lambda s: lambda app: app.mount_host("c.example.com", Cheema(**CLOSED), auth=require_roles("a", user=jwt_auth(s))),
    ],
)
def test_weak_secrets_are_found_wherever_they_are_used(use):
    for secret, found in (("secret", True), (STRONG, False)):
        app = Cheema(**CLOSED)
        use(secret)(app)
        assert bool(items(app, "weak_secret")) is found


def test_open_host_mounts_are_reported():
    app = Cheema(**CLOSED)
    app.mount_host("Admin.example.com", Cheema(**CLOSED))
    app.mount_host("api.example.com", Cheema(**CLOSED), auth=lambda req: False)
    app.mount("/sub", Cheema(**CLOSED))
    assert items(app, "mount_without_auth", DENY) == ["/sub", "host admin.example.com"]
    assert items(app, "mount_without_auth") == []


def test_the_rate_limit_advice_counts_addresses():
    fix = next(f.fix for f in Cheema(**CLOSED).security_report() if f.code == "no_rate_limit")
    assert fix.startswith("add RateLimitMiddleware(max_requests=...) behind") and "rate_limit_key" in fix
    assert rate_limit_key({"client": ("1.2.3.4", 5), "headers": []}) == "ip:1.2.3.4"


def ignored(model, **kind):
    app = Cheema(**CLOSED)

    async def handler(data):
        return 1

    handler.__annotations__ = {"data": Annotated[model, Form()] if kind.get("form") else model}
    app.post("/")(handler)
    found = items(app, "field_marker_ignored")
    return found[0].partition("(")[2].rstrip(")").split(", ") if found else []


def test_markers_that_lose_something_are_named():
    class M(Model):
        limit: Annotated[int, Body(ge=1)]
        other_limit: Annotated[int, field(ge=1), Body(le=5)]
        alias: Annotated[int, Body(alias="x")]
        default: Annotated[int, Body(default=5)]
        as_default: int = Body()
        inside: list[Annotated[int, Query(ge=1)]] = field(min_items=1)

    assert ignored(M) == [f"M.{name}" for name in M.__annotations__]


def test_markers_that_lose_nothing_are_left_alone():
    class M(Model):
        described: Annotated[int, field(ge=1), Body(description="how many")]
        both: Annotated[int, Body(ge=1)] = field(ge=1)
        optional: Optional[Annotated[int, Body(ge=1)]] = field(ge=1)
        text: Annotated[str, Body(min_length=1, pattern="a")] = field(min_len=1, regex="a")
        bare: Annotated[int, Body()]
        plain: Annotated[int, Body(default=5)] = 5
        shared: ClassVar[Annotated[int, Body(ge=1)]] = 3

    assert ignored(M) == []

    class Upload(Model):
        name: str
        file: UploadFile = File()
        more: Annotated[UploadFile, File(description="x")] = None

    assert ignored(Upload, form=True) == []

    @dataclasses.dataclass
    class D:
        a: int = 1
        made: Annotated[int, Body(ge=1)] = dataclasses.field(default=2, init=False)
        kind: ClassVar[Annotated[int, Body(ge=1)]] = 1

    assert ignored(D) == []


def test_a_dataclass_does_not_apply_field():
    @dataclasses.dataclass
    class D:
        a: Annotated[int, field(ge=1), Body(ge=1)]

    assert ignored(D) == ["D.a"]


@pytest.mark.skipif(sys.version_info < (3, 12), reason="type statement")
def test_markers_behind_a_type_statement():
    names: dict = {"Annotated": Annotated, "Body": Body}
    exec("type Age = Annotated[int, Body(ge=18)]\ntype Tree = dict[str, Tree | Age]\ntype Pair[T] = tuple[T, Annotated[T, Body(ge=1)]]", names)

    class M(Model):
        __annotations__ = {"age": names["Age"], "tree": names["Tree"], "pair": names["Pair"][int], "n": int}

    assert ignored(M) == ["M.age", "M.tree", "M.pair"]


def test_shared_nested_types_take_no_time():
    from cheema.production import _ignored_markers

    shared = Annotated[int, Body(ge=1)]
    for _ in range(60):
        shared = tuple[shared, shared]

    started = time.perf_counter()
    assert set(_ignored_markers(shared, {}, "M.a")) == {"M.a"}
    assert time.perf_counter() - started < 1
