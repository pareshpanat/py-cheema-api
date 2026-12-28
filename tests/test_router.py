from cheema import Cheema, TestClient
from cheema.routing import Router


def test_router_param():
    r=Router()
    async def h(): ...
    r.add('GET','/users/{id}',h)
    m=r.match('GET','/users/123')
    assert m and m.params['id']=='123'


def _router(*paths):
    r = Router()
    for path in paths:
        r.add("GET", path, path)
    return r


def _matched(router, path):
    m = router.match("GET", path)
    return (m.handler, m.params) if m else None


def test_param_route_is_tried_when_the_literal_branch_has_no_route():
    r = _router("/users/me/settings", "/users/{uid}/posts", "/users/{uid}")
    assert _matched(r, "/users/me/settings") == ("/users/me/settings", {})
    assert _matched(r, "/users/me/posts") == ("/users/{uid}/posts", {"uid": "me"})
    assert _matched(r, "/users/me") == ("/users/{uid}", {"uid": "me"})
    assert _matched(r, "/users/me/nothing") is None


def test_fallback_keeps_literal_priority_converters_and_params():
    r = _router("/a/b/c", "/a/{x}/d", "/{y}/b/e", "/n/new/edit", "/n/{id:int}", "/f/img/logo", "/f/{rest:path}")
    assert _matched(r, "/a/b/c") == ("/a/b/c", {})
    assert _matched(r, "/a/b/d") == ("/a/{x}/d", {"x": "b"})
    # Both literals lead nowhere: the params from the dropped branch are not kept.
    assert _matched(r, "/a/b/e") == ("/{y}/b/e", {"y": "a"})
    assert _matched(r, "/n/new") is None
    assert _matched(r, "/n/7") == ("/n/{id:int}", {"id": "7"})
    assert _matched(r, "/f/img/cat") == ("/f/{rest:path}", {"rest": "img/cat"})


def test_param_route_beside_a_literal_prefix_over_http():
    app = Cheema()

    @app.get("/users/me/settings")
    def settings():
        return {"route": "settings"}

    @app.get("/users/{uid}/posts")
    def posts(uid: str):
        return {"uid": uid}

    client = TestClient(app)
    assert client.get("/users/me/posts").json() == {"uid": "me"}
    assert client.get("/users/me/settings").json() == {"route": "settings"}
