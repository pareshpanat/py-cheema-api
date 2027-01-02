"""The scopes of a route in the OpenAPI document."""

from cheema import (
    APIRouter,
    Cheema,
    Depends,
    Security,
    oauth2_bearer,
    require_scopes,
)

user = oauth2_bearer("/token", secret="s" * 40)


def security(app, path="/x"):
    return app.openapi()["paths"][path]["get"]["security"]


def test_scopes_of_a_sign_in_used_twice_are_all_documented():
    router = APIRouter(dependencies=[Depends(user)])

    @router.get("/x")
    def x(me=Depends(require_scopes("orders:read", user=user)), other=Security(user, scopes=["orders:write", "orders:read"])):
        return {}

    @router.get("/y")
    def y():
        return {}

    app = Cheema()
    app.include_router(router)
    (found,) = security(app)
    assert [sorted(s) for s in found.values()] == [["orders:read", "orders:write"]]
    assert list(security(app, "/y")[0].values()) == [[]]
