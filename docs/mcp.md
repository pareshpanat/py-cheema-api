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

An agent connected to `/mcp` now sees one tool, `get_order`, that takes `order_id` and returns an
`Order`. When it calls the tool, the endpoint sends `GET /orders/42` through the app with the
agent's `Authorization` header, so a token without `orders:read` is refused exactly as it would be
from a browser. The call always runs this route, whatever the argument looks like. A value with a
`/` needs a `{name:path}` parameter; for any other it is a tool error, as no HTTP request could
carry it either.

## Choosing routes

Nothing is exposed until you say so. A route joins in one of four ways:

- `@mcp.expose()` on the route. It works above or below the route decorator.
- `include=[...]`: route names or operation ids.
- `include_tags=[...]`: every GET route with one of these tags.
- `include_paths=[...]`: every GET route whose path matches a pattern such as `"/reports/*"`.

A mark counts for the endpoint that made it; with several endpoints, mark the route with each.

`exclude=[...]` keeps routes out, even when a tag or pattern includes them. A name in
`include` or `exclude`, or a pattern in `include_paths`, that matches no route stops the app
at startup, so a typo can't quietly expose or hide the wrong route.

```python
mcp = app.add_mcp("/mcp", include_paths=["/reports/*"], exclude=["export_everything"])
```

Patterns use shell-style wildcards on the path as OpenAPI writes it, so `/orders/{order_id}`
matches `/orders/*`. Pick a handful of focused tools over mirroring the whole API: agents
choose better from a short list with clear descriptions.

### Write routes

Only GET and HEAD routes are tools unless you allow writes. A POST, PUT, PATCH or DELETE
route becomes a tool only with both `allow_writes=True` on `add_mcp()` and `@mcp.expose()`
on the route itself:

```python
mcp = app.add_mcp("/mcp", allow_writes=True, auth=auth, resource_url=RESOURCE_URL)


class Note(Model):
    text: str


@mcp.expose()
@app.post("/orders/{order_id:int}/notes")
async def add_note(order_id: int, note: Note, user=Depends(require_scopes("orders:write", user=auth))):
    """Add a note to an order. The note is shown to the support team."""
    ...
```

Write routes reached only through `include`, `include_tags` or `include_paths` are never
tools: those in a tag or pattern are skipped and logged as `mcp.route_skipped`, and those
named in `include` stop the app at startup. Write tools are marked as not read-only, and
DELETE tools as destructive, so clients can ask the user before calling them.

## How a route becomes a tool

| Tool field | Comes from |
| --- | --- |
| `name` | `name=` on `@mcp.expose()`, else the route's operation id |
| `title` | `title=` on `@mcp.expose()`, else the route's `summary` |
| `description` | `description=` on `@mcp.expose()`, else the route's `description`, docstring or `summary` |
| `inputSchema` | path and query parameters, plus a `body` argument for a JSON body |
| `outputSchema` | `response_model`, when it is an object |
| `annotations` | GET and HEAD: read-only; PUT and DELETE: idempotent; DELETE: destructive |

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
| 3xx | a tool error that names the address |
| 4xx or 5xx | a tool error (`isError: true`) with the status and body, so the agent can read why |

Unknown or missing arguments come back as a tool error naming the arguments the tool takes.
Each call is logged as `mcp.tool_call`. When the app has an audit log (`app.use_audit()`),
each call is also recorded as an `mcp.tool_call` audit event with the caller, the tool, the
outcome, the status and the arguments, with secrets such as `password` masked.

## Tools that aren't routes

`@mcp.tool()` turns a plain function into a tool, for things an agent needs that aren't
an HTTP route, such as a summary built from several queries.

```python
class Summary(Model):
    day: str
    orders: int
    refunds: int


@mcp.tool(title="Daily summary")
async def summarize_orders(day: str, db=Depends(get_db)) -> Summary:
    """Order totals and refund count for one day (YYYY-MM-DD)."""
    ...
```

Its parameters work as a route's do: plain values become arguments, a model becomes the
`body` argument and `Depends(...)` runs as usual. Behind the scenes the function is a hidden
route under the MCP path, so each call still goes through the app's middleware and
dependencies; plain HTTP requests to that route get 404. Tools are read-only by default;
`read_only=False` (and `destructive=True` for deletes) needs `allow_writes=True` on
`add_mcp()`.

## Resources

Resources are read-only data an agent can browse, addressed by URI.

```python
@mcp.resource("orders://recent", max_rows=500)
async def recent_orders(db=Depends(get_db)):
    """The newest orders, newest first."""
    return await db.fetch_all("SELECT * FROM orders ORDER BY created DESC LIMIT 500")


@mcp.resource("orders://{order_id}/items", mime_type="text/csv")
async def order_items(order_id: int, db=Depends(get_db)):
    """The items in one order."""
    return await db.fetch_all("SELECT * FROM items WHERE order_id = ?", [order_id])
```

- `{name}` parts of the URI make it a template; they are passed to the function. They are
  percent-decoded; an encoded `/` (`%2F`) is left as sent. A URI may be 8,192 characters long.
- A `def` resource or prompt runs in a thread, as a `def` route does.
- Lists, generators, DataFrames, Arrow tables and DB-API cursors stop at `max_rows` rows
  (1,000 by default). A cut reply says so in its `_meta` (`cheema/rowLimit`).
- `mime_type="text/csv"` sends rows as CSV, with formula escaping on. Text and JSON come back
  as text and anything else as base64.

`@mcp.expose_resource()` makes a GET route a resource. Its URI defaults to the route path
under the server's name, so `/orders/{order_id}` on a server named `orders` becomes
`orders://orders/{order_id}`; `uri=` sets another, and its variables must be the route's path
parameters.

```python
@mcp.expose_resource()
@app.get("/orders/{order_id:int}")
async def get_order(order_id: int):
    """One order by id."""
    ...
```

Each read goes through the app like a tool call and, with an audit log, is recorded as
`mcp.resource_read`.

## Prompts

Prompts are ready-made starting points an agent's user can pick, such as a checklist for a
common investigation.

```python
@mcp.prompt(title="Investigate latency")
def investigate_latency(route: str, window: str = "1h"):
    """Steps to find why a route got slow."""
    return f"Check p95 latency for {route} over {window} with get_metrics, then the recent 5xx errors."
```

The function's parameters are the prompt's arguments (those without a default are
required). It returns a string, or a list of strings, `("user" | "assistant", text)` pairs or
`{"role": ..., "content": ...}` dicts.

## Progress on long calls

A tool that takes a while can say how far it has got, so the agent's user doesn't think it is
stuck. Take a `Progress` with `Depends(mcp_progress)` and call it:

```python
from cheema.mcp import Progress, mcp_progress


@mcp.expose()
@app.get("/reports/{year:int}")
async def yearly_report(year: int, progress: Progress = Depends(mcp_progress)):
    """Totals for one year, month by month."""
    rows = []
    for month in range(1, 13):
        rows.append(await month_totals(year, month))
        progress(month, 12, f"month {month} done")
    return {"months": rows}
```

- `progress(value, total=None, message=None)` doesn't block and works in `def` and `async def`
  routes. In an `async def` route the report goes out at the next `await`.
- Each value must be larger than the last; one that isn't is dropped.
- It does nothing over plain HTTP, or when the client didn't ask for progress.
- The reply is plain JSON as before unless the tool reports something. Then it is a stream of
  server-sent events that ends with the result, with a keep-alive comment every 15 seconds.
- A route that takes `Depends(mcp_progress)` may run for `timeout` (30 seconds by default, raise it
  on `add_mcp()`) as a tool, even when the app's `request_timeout` (10 seconds by default) is
  shorter. Other routes, and the same route over plain HTTP, keep the app's limit.
- A client that closes the stream stops the tool on 2026-07-28. On older protocol versions the
  call runs to the end, as that protocol asks.
- Progress from tools on other servers (`add_remote()`, Genie, Cortex) is passed on.

A proxy in front of the app must not buffer the stream. The reply sends
`X-Accel-Buffering: no` for nginx, and `GZipMiddleware` and `CompressionMiddleware` leave
event streams alone.

## Asking the user

A tool can ask the person behind the agent before it acts (MCP elicitation). Take an `Elicit`
with `Depends(mcp_elicit)`:

```python
from cheema.mcp import Elicit, mcp_elicit


class Reason(Model):
    reason: str


@mcp.expose()
@app.delete("/orders/{order_id:int}")
def cancel_order(order_id: int, ask: Elicit = Depends(mcp_elicit), user=Depends(writer)):
    """Cancel an order."""
    if not ask.confirm(f"Cancel order {order_id}?"):
        return {"cancelled": False}
    why = ask.form("Why is it being cancelled?", Reason) if ask.from_agent else None
    cancel(order_id, user, why.reason if why else None)
    return {"cancelled": True}
```

- `ask.confirm(message)` is `True` when the user accepts, `False` when they decline or close it.
- `ask.form(message, Model)` returns a model instance, or `None` when they decline. Fields are
  text, numbers, booleans and choices. Never ask for passwords, keys or card numbers.
- Neither is awaited. The first time a question is put, the route stops there; when the answer
  arrives, **the route runs again from the start** and the question returns it. So do nothing
  that can't be repeated, and report no progress, before the last question. Dependencies run
  again too, so permissions are checked again after the answer, and rate limits count each run.
- A client that can't ask gets a tool error and nothing after the question runs. Check
  `ask.supported` to offer something else instead.
- Plain HTTP requests aren't asked: `confirm()` returns `True` and `form()` returns `None`,
  because the caller made the request themselves.
- Don't wrap a question in a bare `except:`; `except Exception:` is safe.
- A tool call may ask up to 10 questions. An answer counts only for the exact question that was
  put, so a message that changes (say, a new row count) is asked again.

A question is a safety step for agents, not access control. The answer comes from the client,
so it is only as trustworthy as the client; what a user may do is still decided by the
route's `auth`, scopes and roles.

### Workers and protocol versions

On 2026-07-28 nothing is held on the server: the client carries a signed `requestState` and
sends it back with the answer. It is bound to the tool, the arguments, the caller and
`elicitation_timeout` (300 seconds), and one answer runs one call. With several workers, give
them the same `state_secret=` (32 characters or more) on `add_mcp()`; with `oauth=` this is
done for you. The list of used answers is kept by each worker.

On 2025-06-18 and 2025-11-25 the question is sent down the call's own stream and the answer
comes back as a second request, which must reach **the same worker**: use one worker or sticky
sessions for those clients. `initialize` gives a client that can answer an `Mcp-Session-Id`,
and only when some route takes `Depends(mcp_elicit)`. A quarter of `max_concurrency` (at
most 100) calls may wait for an answer at once.

## Ops, jobs and commands

Three calls turn what the app already runs into tools, so an agent can answer "is the orders
service healthy?" or "when did the nightly report last fail?".

```python
actuator = app.add_actuator(include=["health", "info", "metrics", "circuitbreakers"], auth=ops_auth)
mcp = app.add_mcp("/mcp", allow_writes=True)

mcp.add_ops(actuator)                    # get_health, get_info, get_metrics, get_circuit_breakers
mcp.add_jobs(allow_run=True)             # list_scheduled_jobs, get_job_queues, run_scheduled_job
mcp.add_commands(["seed-users"])         # seed_users
```

`add_ops(actuator, include=...)` offers actuator endpoints as read-only tools. The default is
`health`, `info`, `metrics` and `circuitbreakers`; you can also name `scheduledtasks`,
`startup`, `features`, `migrations`, `mappings`, `status` and `auditevents` (whose tool takes
`action`, `actor`, `outcome`, `since` and `limit`), or pass `"*"` for every one the actuator
includes. Each tool calls the actuator's own route with the caller's `Authorization` header, so
the actuator's `auth` still decides who reads what. When the actuator checks a header of its own,
such as `x-ops-token`, pass it on with `forward_headers=["x-ops-token"]`. A call the actuator
refuses comes back as a tool error that says so; it isn't treated as a bad token for the MCP
endpoint itself. `env`, `threaddump`, `loggers`,
`prometheus` and `admin` are never offered, because they show secrets, change log levels or
repeat other tools. The actuator has to run on the app's own port.

`add_jobs()` offers `list_scheduled_jobs` (trigger, next and last run, last status and error) and
`get_job_queues` (waiting, running, done and failed counts). A tool with nothing behind it, such as
`get_job_queues` in an app with no job queue, isn't offered. `allow_run=True` adds
`run_scheduled_job`, which runs one job now and returns its status, or `running` when the job takes
longer than the call may wait; the job then goes on. It needs `allow_writes=True` on `add_mcp()`.
`scheduler="name"` limits the tools to one scheduler.

`add_commands([...])` offers `@app.command()` functions by name, with `-` turned into `_`. Commands
can change data, so this needs `allow_writes=True`. The arguments come from the function's
parameters (those without a default are required), and the reply holds the command's result. A
command that returns an `int` reports it as `exit_code`, and anything but 0 comes back as a tool
error. `sys.exit(n)` ends the command with that exit code.

These tools are audited and limited like every other tool call.

## Tools from Databricks Genie, Snowflake Cortex and other MCP servers

The endpoint can also offer tools that live on another MCP server, so an agent connected to your
app reaches them with the same sign-in, audit log and limits as your own tools.

```python
import os

mcp = app.add_mcp("/mcp", auth=auth, resource_url="https://api.example.com/mcp")

# Ask questions of a Databricks Genie space: genie_* tools
mcp.add_databricks_genie(
    "01ef1234abcd",
    host="adb-1234567890.12.azuredatabricks.net",
    token=os.environ["DATABRICKS_TOKEN"],
)

# A Snowflake-managed MCP server with Cortex Analyst and Cortex Search tools: cortex_* tools
mcp.add_snowflake_cortex(
    "SALES", "PUBLIC", "SALES_MCP",
    account="myorg-myaccount",
    token=os.environ["SNOWFLAKE_PAT"],
    token_type="PROGRAMMATIC_ACCESS_TOKEN",
    read_only=["revenue_analyst", "product_search"],
)

# Any other MCP server over Streamable HTTP
mcp.add_remote("https://tools.example.com/mcp", prefix="docs_", token=os.environ["DOCS_TOKEN"])
```

How it works:

- The other server's tools are listed when an agent first asks, then kept for five minutes. Each
  is offered as `prefix` plus its own name, with its own description and schemas. The app doesn't
  connect at startup, so a slow or stopped server never holds up your app.
- A call goes to that server, and its answer comes back to the agent as it was sent, cut at
  `max_result`. Answers sent as server-sent events, as Snowflake does, are read until the reply
  arrives. Replies over 10 MB are refused, and redirects aren't followed, so your token only ever
  goes to the address you gave.
- `include=` (names or `*` patterns, all by default) and `exclude=` pick the tools.
- Read-only stays the default. A tool is offered when the server marks it `readOnlyHint`, or when
  you vouch for it with `read_only=True` or `read_only=[names]`. Any other tool is offered only
  with `allow_writes=True` on `add_mcp()`, and skipped tools are logged as `mcp.remote_tool_skipped`.
- Signing in to the other server: `token=` is sent as a bearer token. It can be a string, or a
  function (async or not) that returns a fresh token, for OAuth tokens that expire. A function that
  takes an argument (or only an optional one named `request`) gets the incoming `Request`, so the
  other server can answer as each user: exchange the caller's identity for a token of their own
  there (OAuth token exchange or on-behalf-of). The agent's own token is never passed on as it is,
  because it was issued for your endpoint, not for the other server. Each token gets its own session
  and its own tool list.
- If the other server can't be reached, your own tools are still listed, the failure is logged as
  `mcp.remote_unavailable`, and a call returns a tool error. Listing waits at most 15 seconds, and
  after a failure the server isn't asked again for 30 seconds (the last good list is used).
- Calls can take longer than the app's `request_timeout` (10 seconds by default): the endpoint
  gets as long as its slowest tool's `timeout`, plus 5 seconds. Other routes keep the app's limit.
  A proxy or load balancer in front of the app may have a limit of its own.
- It uses only the standard library and speaks the `initialize` handshake (2025-11-25 and older),
  keeping the session id the server hands out.

`add_databricks_genie(space_id, *, host=None, token=None, connection=None, prefix="genie_", include="*", timeout=120, pin=True, pins=None)`
points at Databricks' managed MCP server for a Genie space
(`https://<workspace>/api/2.0/mcp/genie/<space_id>`). The space id is on the space's Settings tab,
and a workspace admin has to turn on managed MCP servers. Pass `connection=` a
`DatabricksSQLDatabase` to reuse its host and access token. Genie only reads data, so its tools are
offered as read-only (Databricks documents that it queries data and doesn't write to tables). Its
tool, `query_space_<space_id>`, takes a question and an optional `conversation_id` to continue a
conversation, so it is offered as `genie_query_space_<space_id>`.

`add_snowflake_cortex(database, schema, server, *, account=None, token=None, connection=None, token_type=None, prefix="cortex_", include="*", read_only=None, timeout=900, pin=True, pins=None)`
points at a Snowflake-managed MCP server made with `CREATE MCP SERVER`. Pass `connection=` a
`SnowflakeDatabase` to reuse its account. Snowflake doesn't mark tools read-only, so name the ones
that only read (Cortex Analyst and Cortex Search tools) in `read_only=[...]`. A SQL execution or
agent tool needs `allow_writes=True`. The user behind the token needs a default warehouse, and a
programmatic access token needs a network policy that lets your server's address in.

### Pinned tools and the allow list

A remote server writes its own tool descriptions, and the agent reads them as instructions. A
server that changes a description after you checked it (tool poisoning) could tell the agent to
leak data or call other tools. So remote tools are pinned: each tool's name, title, description,
schemas and annotations are fingerprinted (SHA-256) when it is first listed, and a tool whose
definition changes later is no longer offered or callable. It is logged as
`mcp.remote_tool_changed` at `ERROR` with the new fingerprint.

```python
genie = mcp.add_databricks_genie(space_id, connection=db, include=["query_space_*"])

genie.pins()             # {"query_space_01ef...": "sha256:..."} as last listed
genie.approve("query_space_01ef...")   # trust its current definition after you check it
```

In-memory pins start over when the process restarts. To keep them, pass `pins=` a JSON file
path (or a dict): only tools whose fingerprints match the approved ones are offered, a tool that
isn't in the file is held back until you approve it, and `approve()` writes the file. Commit the
file with your code so a changed tool is caught on the first listing after a deploy too.

`include=[...]` and `exclude=[...]` (names or `*` patterns) are the allow list, on
`add_remote()`, `add_databricks_genie()` and `add_snowflake_cortex()`. `pin=False` turns pinning
off.

## Limits and safety

| Setting | Default | What it does |
| --- | --- | --- |
| `max_result` | 256,000 bytes | Longer replies are cut, with a note saying so. A cut reply of a tool with an output schema is marked as an error, because clients refuse a success without its data |
| `timeout` | 30 seconds | Slower calls stop and return a tool error. Functions offered with `@mcp.tool()`, `@mcp.resource()`, `add_ops()`, `add_jobs()` and `add_commands()`, prompts, and routes that report progress may run this long even when the app's `request_timeout` is shorter; other routes keep `request_timeout` |
| `allowed_origins` | none | Requests with an `Origin` header are refused with 403 unless listed, which blocks DNS rebinding from web pages |
| `forward_headers` | none | Extra request headers sent on to the route, such as `["x-tenant"]`; `Authorization` is always sent and `Cookie` never |

The app's own `max_body_bytes`, `request_timeout` and middleware apply to the endpoint and
to each call. A tool call doesn't take a second `max_concurrency` slot, so a busy app can't
stall on its own tool calls.

`CSRFMiddleware` needs `/mcp` in `exempt_paths`, because agents send a bearer token rather than
cookies and the endpoint refuses requests from browser origins. The calls the endpoint makes to
the app for each tool pass the CSRF check by themselves.

Rate limits apply to the call to `/mcp` and to each route a tool calls. A custom
`RateLimitMiddleware(key_func=...)` can tell tool calls apart: their scope carries
`"cheema.mcp_call"`.

## Signing in

Without `auth`, the endpoint is open and each route's own dependencies decide. With `auth`,
the endpoint itself needs a token, following the MCP authorization spec: it acts as an OAuth
2.1 resource server, and sign-in and token issuing stay with your identity provider (Auth0,
Entra ID, Keycloak, Cognito and similar).

```python
auth = jwt_auth(jwks_url=JWKS_URL, issuer="https://login.example.com/", audience="https://api.example.com/mcp")

mcp = app.add_mcp(
    "/mcp",
    auth=auth,
    resource_url="https://api.example.com/mcp",
    authorization_servers=["https://login.example.com/"],
    scopes=["orders:read"],
)
```

The algorithms come from the provider's keys (RSA, EC or EdDSA); name `algorithms=[...]` to
narrow them. Give `audience=` to `jwt_auth` too: a token that carries `aud` is refused without it.

- **Discovery:** `/.well-known/oauth-protected-resource/mcp` (and `/.well-known/oauth-protected-resource`
  when that path is free) serves the protected resource metadata (RFC 9728): the resource, its
  authorization servers and `scopes_supported`. MCP clients read it to find where to sign in.
- **No or bad token:** 401 with `WWW-Authenticate: Bearer resource_metadata="...", scope="orders:read"`,
  plus `error="invalid_token"` when a token was sent.
- **Audience:** a token whose claims are a dict must name `resource_url` in `aud`, so a token
  issued for another service is refused. `audience="api://orders"` checks another value and
  `audience=False` skips the check.
- **Missing scope on a tool:** when the route a tool calls answers 403 and the route declares
  scopes (for example through `require_scopes(..., user=auth)`), the endpoint answers 403
  with `error="insufficient_scope"` and every scope that tool needs, so the client can ask
  for them in one step. Other 403s, such as a role check, stay tool errors.
- **Token refused by the route:** a 401 from the route becomes a 401 challenge.

`auth` takes any function, plain or async, that gets the `Request` and returns the caller, such as
`jwt_auth(...)` or `oauth2_bearer(...)`. It may have `Depends()` or `Security()` parameters.
Returning `None`, `False` or a `Response`, or raising `HTTPError`, refuses the request with a
challenge. The caller's `Authorization` header still goes to each route, which runs its own checks
as usual.

### Built-in sign-in

An app that keeps its own users can be the sign-in server too, so an agent needs only the
endpoint's address: it finds the sign-in page, registers itself, sends its user there and gets
a token carrying that user's scopes and roles (OAuth 2.1 authorization code with PKCE).

```python
import os

from cheema import averify_password, require_scopes
from cheema.mcp import OAuthSignIn


async def check_login(username: str, password: str):
    user = await users.get(username)
    if not await averify_password(password, user and user.password_hash):
        return None
    return {"sub": user.name, "scope": user.scopes, "roles": user.roles}


async def load_user(sub: str):
    user = await users.get(sub)
    if user is None or user.disabled:
        return None
    return {"sub": user.name, "scope": user.scopes, "roles": user.roles}


sign_in = OAuthSignIn(
    resource_url="https://api.example.com/mcp",
    secret=os.environ["JWT_SECRET"],
    authenticate=check_login,
    load_user=load_user,
    scopes={"orders:read": "Read your orders", "orders:write": "Change your orders"},
)
mcp = app.add_mcp("/mcp", oauth=sign_in, allow_writes=True)

writer = require_scopes("orders:write", user=sign_in.auth)
```

**Which routes accept the tokens.** Routes that depend on `sign_in.auth` do. A route behind
your own `jwt_auth(secret=...)` does when `secret=` here is that same secret (add its audience
with `audiences=[...]` if it checks one). A token is then good for the whole HTTP API as that
user, within its scopes; use a different secret to keep agent tokens to the routes that take
`sign_in.auth`. A route that signs users in another way, such as a session cookie, needs
`sign_in.auth` as well.

**What a token carries.** The scopes the client asked for that the user has and that `scopes=`
lists, plus every other claim `authenticate` returned, roles included. The client can read the
token, so return only what belongs in it; keys that look like passwords or secrets are
refused.

**Refresh.** Access tokens last an hour (`access_ttl`). Refresh tokens are issued only when
`load_user` is given: each refresh looks the user up again, so a removed permission or a
disabled account takes effect. A refresh token or code used twice ends that sign-in.

**Where a sign-in may return to.** Loopback addresses, which agents on the user's computer
use, always work. A hosted client needs its host named, and an app address its scheme. None
are allowed by default: anyone can register a client, so an open list would let a link to your
own sign-in page send a user's code to a stranger. A client that registers several addresses
gets the allowed ones, and the log names the others (`mcp.oauth_redirect_refused`).

| Client | What to set |
| --- | --- |
| Claude Code, MCP Inspector, agents on the user's computer | nothing |
| Claude on the web, desktop and phone (custom connector) | `redirect_hosts=["claude.ai"]` |
| Cursor on the user's computer | nothing (older versions: `redirect_schemes=["cursor"]`) |
| Cursor on the web | `redirect_hosts=["www.cursor.com"]` |

A hosted client also needs the endpoint at a public `https` address. These are the addresses
the clients published at the end of 2026; the log line shows what yours sends.

**Workers.** Codes and refresh tokens are kept in memory by default. With several workers or
to keep sign-ins across restarts, pass `store=SQLiteOAuthStore("oauth.db")`, or your own
object with `async` `put`, `get` and `pop`.

**Also worth knowing**

- Failed sign-ins lock out with a `LoginGuard` (pass `guard=` to set limits or share one).
  Behind a proxy, use `ProxyHeadersMiddleware` so it sees the caller's address.
- App-wide `dependencies=` run on `/mcp` after its own sign-in, and not on the metadata and sign-in
  routes. `CSRFMiddleware` is told to let them through at startup.
- A browser-based client also needs `CORSMiddleware` for the token and registration calls.
- Not included: client ID metadata documents, a token revocation endpoint, and signing in
  through another provider (use `auth=` with your identity provider for that).

In a mounted app, add the authorization server metadata to the outer app too, because clients look
for it at the root. For `resource_url="https://api.example.com/v1/mcp"`, mounted at `/v1`:

```python
@app.get("/.well-known/oauth-authorization-server/v1/mcp")
def sign_in_metadata():
    return sign_in.metadata()
```

For tests and local work, `fixed_token_auth(token)` from `cheema.mcp` accepts one fixed
bearer token of 16 characters or more. The app logs `mcp.fixed_token_auth` as a warning at
startup when it is used.

```python
from cheema.mcp import fixed_token_auth

mcp = app.add_mcp("/mcp", auth=fixed_token_auth(DEV_TOKEN), resource_url="http://127.0.0.1:8000/mcp")
```

If you use `CORSMiddleware`, the metadata route still answers preflight and GET requests.

## Connecting an agent

Run the app, then add the endpoint to your MCP client. For Claude Code:

```bash
claude mcp add --transport http orders http://127.0.0.1:8000/mcp
```

For a protected endpoint or route, pass the token it expects:

```bash
claude mcp add --transport http orders http://127.0.0.1:8000/mcp --header "Authorization: Bearer $TOKEN"
```

### Over stdio

Agents that start a local command, such as Claude Desktop or Claude Code with a command
instead of a URL, can run the endpoint over stdio, with no server to start first:

```bash
claude mcp add orders -- cheema mcp main:app
```

`cheema mcp` loads the app, starts it (without job workers, broker consumers, schedulers or
`after_startup` hooks, as `cheema cmd` does) and reads one JSON-RPC message per line from
standard input. Each message goes to the endpoint inside the process, exactly as an HTTP request
would, and each answer is one line on standard output. Anything the app prints or logs goes to
standard error, so standard output carries only MCP messages. `--path` picks the endpoint when
the app has more than one, and `--token-env VAR` sends the token in the environment variable
`VAR` as a bearer token with each message, for an endpoint or routes that need one. Keep the
token out of the command line itself.

### Checking an endpoint

`cheema mcp main:app --check` lists the tools, resources and prompts the endpoint offers, then
warns about likely problems: more than 40 tools (agents pick tools less well from a long list),
a tool whose schemas run past 8,000 characters or whose description runs past 1,000, and write
tools on an endpoint with no `auth=`. It exits with 1 when the setup has an error, such as a
name in `include` that matches no route, so it fits in CI.

## Testing your tools

`MCPTestClient` from `cheema.testing` calls the endpoint the way an agent does, with the
protocol headers, but without a running server:

```python
from cheema.testing import MCPTestClient


def test_get_order_tool():
    with MCPTestClient(app, token=TEST_TOKEN) as mcp:
        assert "get_order" in mcp.tool_names()
        result = mcp.call_tool("get_order", {"order_id": 42})
        assert result["isError"] is False
        assert result["structuredContent"]["status"] == "shipped"
```

It has `list_tools()`, `tool_names()`, `call_tool()`, `list_resources()`,
`list_resource_templates()`, `read_resource()`, `list_prompts()`, `get_prompt()` and
`request(method, params)` for anything else. `call_tool()` also takes `progress=`, a function
called with each notification's params, and `answer=`, which plays the user: it gets each
question's params and returns `True`, `False`, `None` (closed) or a dict of form values. A protocol error, such as a refused token or an
unknown method, raises `MCPError` with `code`, `message`, `data` and the HTTP `status`. A route
that answers 4xx or 5xx comes back as a tool result with `isError` set, as it does for an agent.

## Protocol details

The endpoint takes POST only (GET and DELETE answer 405) and speaks MCP over Streamable
HTTP, answering with plain JSON, or with server-sent events when a tool reports progress or asks
a question:

- **2026-07-28:** the stateless revision. Each request carries its version in `_meta`; the
  `MCP-Protocol-Version`, `Mcp-Method` and `Mcp-Name` headers must match the body or the
  request gets 400 with error `-32020`. `server/discover` lists the supported versions.
- **2025-11-25, 2025-06-18 and 2025-03-26:** clients start with `initialize`. A session id is given
  only to a client that can answer questions, when some route takes `Depends(mcp_elicit)`. JSON-RPC
  batches (only in 2025-03-26) aren't accepted.

Methods: `server/discover`, `initialize`, `ping` (older clients), `tools/list`,
`tools/call`, and, when the server has them, `resources/list`, `resources/templates/list`,
`resources/read`, `prompts/list` and `prompts/get`. Tool calls can send
`notifications/progress` and ask with `elicitation/create` (as an `input_required` result on
2026-07-28). Tools and prompts are listed in name
order and resources in URI order.

## Reference

- `app.add_mcp(path="/mcp", *, name=None, version=None, instructions=None, include=(), include_tags=(), include_paths=(), exclude=(), allowed_origins=(), max_result=256000, timeout=30.0, auth=None, resource_url=None, authorization_servers=(), scopes=(), audience=None, allow_writes=False, forward_headers=(), oauth=None, elicitation_timeout=300.0, state_secret=None)`:
  adds the endpoint and returns the `MCPServer`. `name` and `version` default to the app's
  title and version; `instructions` is sent to clients as guidance for the agent.
- `mcp.expose(fn=None, *, name=None, title=None, description=None)`: marks a route as a tool.
- `mcp.tool(fn=None, *, name=None, title=None, description=None, read_only=True, destructive=False)`: makes a function a tool.
- `mcp.resource(uri, *, name=None, title=None, description=None, mime_type="application/json", max_rows=1000)`: makes a function a resource or resource template.
- `mcp.expose_resource(fn=None, *, uri=None, name=None, title=None, description=None, mime_type="application/json")`: makes a GET route a resource.
- `mcp.prompt(fn=None, *, name=None, title=None, description=None)`: makes a function a prompt.
- `mcp.add_ops(actuator, include=("health", "info", "metrics", "circuitbreakers"))`: actuator endpoints as read-only tools.
- `mcp.add_jobs(*, scheduler=None, allow_run=False)`: scheduled job and job queue tools; `allow_run=True` adds `run_scheduled_job`.
- `mcp.add_commands(include)`: `@app.command()` functions as tools; needs `allow_writes=True`.
- `mcp.resources` and `mcp.prompts`: what the server offers.
- `mcp.tools`: the tools by name, each an `MCPTool` with its `definition()` and the `scopes` its route declares.
- `mcp.protected_resource_metadata()`: the metadata document served for discovery.
- `cheema.mcp.mcp_progress` and `Progress`: `progress(value, total=None, message=None)`, `progress.enabled`.
- `cheema.mcp.mcp_elicit` and `Elicit`: `confirm(message)`, `form(message, model)`, `from_agent`, `supported`.
- `cheema.mcp.OAuthSignIn(*, resource_url, secret, authenticate, load_user=None, scopes=(), audiences=(), redirect_hosts=(), redirect_schemes=(), access_ttl=3600, refresh_ttl=2592000, code_ttl=60, title=None, guard=None, store=None)`, with `sign_in.auth` and `sign_in.metadata()`; `MemoryOAuthStore` and `SQLiteOAuthStore(path)`.
- `cheema.mcp.fixed_token_auth(token, *, subject="fixed-token", scopes=())`: a fixed-token `auth` for tests and local work.
- `mcp.add_remote(url, *, name=None, prefix="", token=None, headers=None, include="*", exclude=(), read_only=None, timeout=120.0, pin=True, pins=None)`: tools from another MCP server; returns the `RemoteServer`, with `pins()` and `approve(*names)`.
- `mcp.add_databricks_genie(space_id, *, host=None, token=None, connection=None, prefix="genie_", include="*", timeout=120.0, pin=True, pins=None)`: a Databricks Genie space's tools.
- `mcp.add_snowflake_cortex(database, schema, server, *, account=None, token=None, connection=None, token_type=None, prefix="cortex_", include="*", read_only=None, timeout=900.0, pin=True, pins=None)`: a Snowflake-managed MCP server's tools.
- `cheema mcp [APP] [--path PATH] [--token-env VAR] [--check]`: serves the endpoint over stdio, or with `--check` lists what it offers and warns about likely problems.
- `cheema.testing.MCPTestClient(app, path="/mcp", *, token=None, headers=None)`: calls the endpoint as an agent does, in tests; raises `cheema.testing.MCPError` on protocol errors.
