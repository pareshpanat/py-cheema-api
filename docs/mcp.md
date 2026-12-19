# Agent tools (MCP)

`app.add_mcp()` serves an MCP (Model Context Protocol) endpoint, so Claude and other AI
agents can call the routes you choose as tools. It needs nothing beyond the standard
library, and each tool call runs through your app as an ordinary request: the route's own
auth, scopes, roles, validation, middleware and rate limits all apply.

```python
from cheema import Cheema, Depends, Model, jwt_auth, require_scopes

app = Cheema(title="orders", version="1.2.0")
auth = jwt_auth(secret=SECRET)

mcp = app.add_mcp("/mcp")


class Order(Model):
    id: int
    item: str
    status: str


@mcp.expose()
@app.get("/orders/{order_id:int}", response_model=Order)
async def get_order(order_id: int, user=Depends(require_scopes("orders:read", user=auth))):
    """Look up one order by id, with its item and shipping status."""
    return await load_order(order_id)
```

An agent connected to `/mcp` now sees one tool, `get_order`, that takes `order_id` and
returns an `Order`. When it calls the tool, the endpoint sends `GET /orders/42` through the
app with the agent's `Authorization` header, so a token without `orders:read` is refused
exactly as it would be from a browser.

## Choosing routes

Nothing is exposed until you say so. A route joins in one of three ways:

- `@mcp.expose()` on the route. It works above or below the route decorator.
- `include=[...]`: route names or operation ids.
- `include_tags=[...]`: every GET route with one of these tags.
- `include_paths=[...]`: every GET route whose path matches a pattern such as `"/reports/*"`.

`exclude=[...]` keeps routes out, even when a tag or pattern includes them. A name in
`include` or `exclude`, or a pattern in `include_paths`, that matches no route stops the app
at startup, so a typo can't quietly expose or hide the wrong route.

```python
mcp = app.add_mcp("/mcp", include_paths=["/reports/*"], exclude=["export_everything"])
```

Patterns use shell-style wildcards on the path as OpenAPI writes it, so `/orders/{order_id}`
matches `/orders/*`. Pick a handful of focused tools over mirroring the whole API: agents
choose better from a short list with clear descriptions.

Only GET and HEAD routes can be tools. `@mcp.expose()` on a POST, PUT, PATCH or DELETE
route stops the app at startup; such routes inside an included tag are skipped and logged
as `mcp.route_skipped`.

## How a route becomes a tool

| Tool field | Comes from |
| --- | --- |
| `name` | `name=` on `@mcp.expose()`, else the route's operation id |
| `title` | `title=` on `@mcp.expose()`, else the route's `summary` |
| `description` | `description=` on `@mcp.expose()`, else the route's `description`, docstring or `summary` |
| `inputSchema` | path and query parameters, plus a `body` argument for a JSON body |
| `outputSchema` | `response_model`, when it is an object |
| `annotations` | marked read-only and idempotent |

Agents choose tools by their description, so a route with no description stops the app at
startup. Write it for someone who has never seen your code: what the tool returns and when
to use it.

The schemas come from the same code that builds `/openapi.json`, so constraints such as
`Query(ge=1)` and parameter descriptions carry over. A route that needs a header or cookie
parameter, or takes a form or file body, can't be a tool.

## What a call returns

| Route answer | Tool result |
| --- | --- |
| 2xx with a JSON object | `structuredContent` with the object, plus the JSON as text |
| 2xx with other JSON or text | the body as text |
| 2xx with binary content | a short note with its size and type |
| 4xx or 5xx | a tool error (`isError: true`) with the status and body, so the agent can read why |

Unknown or missing arguments come back as a tool error naming the arguments the tool takes.
Each call is logged as `mcp.tool_call`.

## Limits and safety

| Setting | Default | What it does |
| --- | --- | --- |
| `max_result` | 256,000 bytes | Longer replies are cut, with a note saying so |
| `timeout` | 30 seconds | Slower calls stop and return a tool error |
| `allowed_origins` | none | Requests with an `Origin` header are refused with 403 unless listed, which blocks DNS rebinding from web pages |

The app's own `max_body_bytes`, `request_timeout` and middleware apply to the endpoint and
to each call. A tool call doesn't take a second `max_concurrency` slot, so a busy app can't
stall on its own tool calls.

The endpoint itself has no gate of its own yet: protect the routes you expose with their
usual dependencies (`jwt_auth`, `require_scopes`, `require_roles`). Run it on localhost or
behind your usual network controls while you try it.

## Connecting an agent

Run the app, then add the endpoint to your MCP client. For Claude Code:

```bash
claude mcp add --transport http orders http://127.0.0.1:8000/mcp
```

For a protected route, pass the token the route expects:

```bash
claude mcp add --transport http orders http://127.0.0.1:8000/mcp --header "Authorization: Bearer $TOKEN"
```

## Protocol details

The endpoint takes POST only (GET and DELETE answer 405) and speaks MCP over Streamable
HTTP, answering with plain JSON:

- **2026-07-28:** the stateless revision. Each request carries its version in `_meta`; the
  `MCP-Protocol-Version`, `Mcp-Method` and `Mcp-Name` headers must match the body or the
  request gets 400 with error `-32020`. `server/discover` lists the supported versions.
- **2025-11-25, 2025-06-18 and 2025-03-26:** clients start with `initialize`. No session ids
  are issued.

Methods: `server/discover`, `initialize`, `ping` (older clients), `tools/list` and
`tools/call`. Tools are listed in name order.

## Reference

- `app.add_mcp(path="/mcp", *, name=None, version=None, instructions=None, include=(), include_tags=(), include_paths=(), exclude=(), allowed_origins=(), max_result=256000, timeout=30.0)`:
  adds the endpoint and returns the `MCPServer`. `name` and `version` default to the app's
  title and version; `instructions` is sent to clients as guidance for the agent.
- `mcp.expose(fn=None, *, name=None, title=None, description=None)`: marks a route as a tool.
- `mcp.tools`: the tools by name, each an `MCPTool` with its `definition()`.
