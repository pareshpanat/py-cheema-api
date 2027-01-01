"""A NUL in a static path, a number too long to parse, and ``int | str`` in a query."""
import asyncio
from typing import Optional, Union

import pytest

from cheema import Cheema, Query, TestClient


@pytest.mark.parametrize("path", ["/static/\x00", "/static/a.txt\x00"])
def test_a_nul_in_a_static_path_is_not_found(path, tmp_path):
    (tmp_path / "a.txt").write_text("a")
    app, sent = Cheema(), []
    app.mount_static("/static", str(tmp_path))

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        sent.append(message)

    asyncio.run(app({"type": "http", "method": "GET", "path": path, "query_string": b"", "headers": []}, receive, send))
    assert sent[0]["status"] == 404


def test_an_mcp_request_with_a_very_long_number_is_a_parse_error():
    app = Cheema()
    app.add_mcp("/mcp")
    reply = TestClient(app).post("/mcp", content=b"1" * 9000, headers={"content-type": "application/json"})
    assert reply.status_code == 400


def test_a_union_with_str_takes_text():
    app = Cheema()

    @app.get("/u")
    def u(a: Union[int, str] = 1, b: Optional[Union[int, str]] = None, c: list[Union[int, str]] = Query(default=[])):
        return {"a": a, "b": b, "c": c}

    client = TestClient(app)
    assert client.get("/u?a=abc&b=x&c=1&c=y").json() == {"a": "abc", "b": "x", "c": [1, "y"]}
    assert client.get("/u?a=5").json()["a"] == 5
