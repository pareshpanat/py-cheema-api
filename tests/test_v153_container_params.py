"""Query and form parameters typed as a container: documented as they are read."""
from typing import Annotated, Optional, Sequence

import pytest

from cheema import Cheema, Form, Query
from cheema.testing import MCPTestClient, TestClient

TEXT = {"type": "string"}
NUMBERS = {"type": "array", "items": {"type": "integer"}}


@pytest.mark.parametrize("annotation,schema,read", [
    (list, TEXT, "1"),
    (set[int], TEXT, "1"),
    (Optional[tuple[int, ...]], TEXT, "1"),
    (Sequence[int], TEXT, "1"),
    (list[int], NUMBERS, [1, 2]),
    (Optional[list[int]], NUMBERS, [1, 2]),
    (Annotated[list[int], "ids"], NUMBERS, [1, 2]),
])
def test_only_a_typed_list_is_documented_as_one(annotation, schema, read):
    app = Cheema()
    mcp = app.add_mcp("/mcp")

    @mcp.expose()
    @app.get("/search")
    def search(ids: annotation = Query(default=None)):
        """Search."""
        return {"ids": ids}

    @app.post("/form")
    def form(ids: annotation = Form(default=None)):
        return {"ids": ids}

    assert mcp.tools["search"].input_schema["properties"] == {"ids": schema}
    body = app.openapi()["paths"]["/form"]["post"]["requestBody"]["content"]["application/x-www-form-urlencoded"]["schema"]
    assert body["properties"]["ids"]["type"] == schema["type"]
    assert TestClient(app).get("/search?ids=1&ids=2").json() == {"ids": read}
    assert TestClient(app).post("/form", data={"ids": ["1", "2"]}).json() == {"ids": read}


def test_an_agent_can_send_a_plain_list_as_text():
    app = Cheema()
    mcp = app.add_mcp("/mcp")

    @mcp.expose()
    @app.get("/search")
    def search(tags: list = Query(default="")):
        """Search by tags, with commas between them."""
        return {"tags": tags.split(",")}

    client = MCPTestClient(app)
    assert client.list_tools()[0]["inputSchema"]["properties"]["tags"] == TEXT
    assert client.call_tool("search", {"tags": "a,b"})["structuredContent"] == {"tags": ["a", "b"]}


@pytest.mark.parametrize("annotation", [list, set[int], tuple[int, ...], Optional[list]])
def test_with_typed_params_containers_take_several_values_and_say_so(annotation):
    app = Cheema(typed_params=True)
    mcp = app.add_mcp("/mcp")

    @mcp.expose()
    @app.get("/search")
    def search(ids: annotation = Query(default=None)):
        """Search."""
        return {"ids": [int(i) for i in ids]}

    assert mcp.tools["search"].input_schema["properties"]["ids"]["type"] == "array"
    assert sorted(MCPTestClient(app).call_tool("search", {"ids": [1, 2]})["structuredContent"]["ids"]) == [1, 2]
