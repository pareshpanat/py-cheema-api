"""MCP tools for two routes that the OpenAPI document shows as one path."""
import json

import pytest

from cheema import Cheema
from cheema.testing import MCPTestClient


@pytest.mark.parametrize("number_first", [True, False])
def test_each_tool_takes_the_arguments_of_its_own_route(number_first):
    app = Cheema()
    mcp = app.add_mcp("/mcp")

    def by_number(ref: int, page: int = 1):
        """By number."""
        return {"number": ref, "page": page}

    def by_name(ref: str, lang: str = "en"):
        """By name."""
        return {"name": ref, "lang": lang}

    routes = [("/users/{ref:int}", by_number), ("/users/{ref}", by_name)]
    for path, handler in routes if number_first else routes[::-1]:
        mcp.expose()(app.get(path)(handler))

    client = MCPTestClient(app)
    schemas = {t["name"]: t["inputSchema"]["properties"] for t in client.list_tools()}
    assert schemas == {
        "by_number": {"ref": {"type": "integer"}, "page": {"type": "integer"}},
        "by_name": {"ref": {"type": "string"}, "lang": {"type": "string"}},
    }
    assert client.call_tool("by_name", {"ref": "ann", "lang": "fr"})["structuredContent"] == {"name": "ann", "lang": "fr"}
    assert client.call_tool("by_number", {"ref": 7, "page": 2})["structuredContent"] == {"number": 7, "page": 2}


def test_structured_content_holds_no_nan():
    app = Cheema()
    mcp = app.add_mcp("/mcp")

    @mcp.expose()
    @app.get("/ratio")
    def ratio():
        """A ratio."""
        return {"ratio": float("nan"), "n": 1}

    result = MCPTestClient(app).call_tool("ratio")
    assert json.loads(json.dumps(result["structuredContent"], allow_nan=False)) == {"ratio": None, "n": 1}
