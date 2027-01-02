"""parse_pagination() limits belong to the app, and sorting never fails on what a client asks for."""
import functools

import pytest

from cheema import Cheema, Depends, HTTPException, TestClient
from cheema.integrations import PageParams, apply_sorting, parse_pagination


def make_app():
    app = Cheema()

    @app.get("/plain")
    async def plain(page: PageParams = Depends(parse_pagination)):
        return [page.offset, page.limit]

    @app.get("/wide")
    async def wide(page: PageParams = Depends(functools.partial(parse_pagination, max_size=500, default_size=50))):
        return [page.offset, page.limit]

    return app


def test_the_client_can_not_raise_the_limit():
    with TestClient(make_app()) as client:
        assert client.get("/plain").json() == [0, 20]
        assert client.get("/plain?page=3&size=10").json() == [20, 10]
        assert client.get("/plain?size=101").status_code == 422
        assert client.get("/plain?size=101&max_size=1000").status_code == 422
        assert client.get("/plain?limit=101&max_size=1000").status_code == 422
        assert client.get("/plain?default_size=90").json() == [0, 20]
        assert client.get("/wide").json() == [0, 50]
        assert client.get("/wide?size=500").json() == [0, 500]
        assert client.get("/wide?size=501&max_size=1000").status_code == 422


def test_the_limits_are_not_in_the_schema():
    app = make_app()
    for path in ("/plain", "/wide"):
        names = [p["name"] for p in app.openapi()["paths"][path]["get"]["parameters"]]
        assert sorted(names) == ["limit", "offset", "order", "page", "size", "sort"]


def test_direct_calls_keep_both_arguments():
    assert parse_pagination(size=150, max_size=200) == PageParams(page=1, size=150, offset=0, limit=150)
    assert parse_pagination(default_size=7).limit == 7
    with pytest.raises(HTTPException):
        parse_pagination(size=150)


@pytest.mark.parametrize("query, source", [("page=99999999999999999999", "page"), ("page=9223372036854775807", "page"), ("offset=9223372036854775808", "offset")])
def test_a_number_no_database_takes_is_a_422(query, source):
    with TestClient(make_app()) as client:
        res = client.get(f"/plain?{query}")
        assert res.status_code == 422 and res.json()["detail"]["errors"][0]["loc"] == ["query", source]
        assert client.get("/plain?offset=9223372036854775807").status_code == 200


def test_sorting_with_missing_and_mixed_values():
    rows = [{"id": 2, "v": "b"}, {"id": 1, "v": None}, {"id": 3, "v": "a"}, {"id": 4}]

    def ids(**kw):
        return [r["id"] for r in apply_sorting(rows, **kw)]

    assert ids(sort="id") == [1, 2, 3, 4] and ids(sort="id", order="desc") == [4, 3, 2, 1]
    assert ids(sort="v") == [3, 2, 1, 4]
    assert ids(sort="v", order="desc") == [1, 4, 2, 3]
    assert ids(sort="nosuch") == ids(sort="nosuch", order="desc") == [2, 1, 3, 4]
    assert [r["v"] for r in apply_sorting([{"v": 2}, {"v": "1"}, {"v": None}], sort="v")] == ["1", 2, None]
    assert len(apply_sorting([object(), object()], sort="__class__")) == 2
