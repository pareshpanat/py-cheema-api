# py-cheema-api

py-cheema-api is a small, fast ASGI web framework built from scratch (stdlib-only) with a focus on predictable performance.

Documentation: https://pycheemaapi.devconsole.org/

## Features

### Routing
- Trie router with `{param}` path params
- `APIRouter` composition with prefixes/tags via `include_router()`
- Reverse routing with `url_for()` / `url_path_for()` on the app and request, including static mounts and mounted sub-apps
- API versioning with `app.include_version("v1", router, ...)`, serving versions side by side with `Deprecation`/`Sunset` headers
- Sub-app mounting via `app.mount("/prefix", sub_app)` and host routing via `app.mount_host("*.example.com", app)`; mounted NiceGUI and other Starlette-based apps get their lifespan and the paths they expect

### Request parameters and validation
- Parameter source markers: `Query`, `Path`, `Header`, `Cookie`, `Form`, `File`, with `gt`/`ge`/`lt`/`le`/`min_length`/`max_length`/`pattern` constraints shown in OpenAPI
- `default=` on `Query`/`Header`/`Cookie`/`Form`/`File`/`Host`/`Body` for optional params (e.g. `Query(default=10)`)
- `Annotated` style for every marker and `Depends`, including reusable aliases such as `CurrentUser = Annotated[User, Depends(get_user)]`
- Built-in validation with `Model` + `field()` (supports `Annotated`, `Literal`, `Enum`, `datetime`, `UUID`, `Decimal`)
- Native `Model`/`field()` validated data supports both `item["field"]` and `item.field` access; a field named like a dict method (`items`, `keys`, `get`, ...) is read as `item["items"]`
- Optional Pydantic v2 compatibility (request/response models + OpenAPI schema integration when installed)

### Dependency injection
- Dependency injection with `Depends()` including nested and yield-based dependencies
- App-state dependency helpers (`app.state_dependency(...)`, `app_state_dependency(...)`, `get_app_state(...)`)

### Responses
- `response_class=` on route decorators (`@app.get(..., response_class=HTMLResponse)`), wrapping plain return values in that response class
- `response: Response` parameters for headers, cookies and status, and a `status` module of named codes
- `StreamingResponse`, `FileResponse` and `BackgroundTask`
- Response primitives: `RedirectResponse`, `NegotiatedResponse` and cache header helpers

### OpenAPI and interactive docs
- OpenAPI at `/openapi.json`
- Swagger UI at `/docs` and ReDoc at `/redoc`

### Security and auth
- Security primitives: `api_key_auth()`, `bearer_auth()`, `jwt_auth()`, OAuth2 password/auth-code/client-credentials helpers with OpenAPI security schemas
- Session + CSRF protection primitives (`SessionMiddleware`, `CSRFMiddleware`, CSRF helpers)
- Sign-in helpers: scrypt password hashing (`hash_password`, `verify_password`), a new session id on sign-in (`request.rotate_session()`) and `LoginGuard`, which locks out repeated failed sign-ins and can record them in the audit log
- Role and scope checks on routes: `require_roles("admin", user=auth)`, `require_scopes("orders:write")`, any-of or all-of, nested claims and role hierarchies, with scopes shown in OpenAPI
- Audit events: `app.audit("order.refunded", target=42)` and `@app.audit.audited(...)`, kept in memory, logs, a JSON-lines file or SQLite, searchable at `/actuator/auditevents`
- A security check in production (`CHEEMA_ENV=production` or a `prod` profile) that warns at startup about weak secrets, open CORS, public docs, MCP without auth and debug settings with the fix for each; opt in to refusing to start, auth on every route unless `@public` and security headers with `SecurityPolicy.strict()`; `cheema security main:app` runs the check in CI
- Security helpers you call or switch on: safe outbound requests that refuse private and cloud metadata addresses (`cheema.outbound.fetch`), webhook signature checks with replay protection for Stripe, GitHub, Slack and Standard Webhooks (`cheema.webhooks.verify_webhook`), upload checks with real file type detection, zip bomb limits and safe file names (`cheema.uploads`), secrets hidden in logs and error replies (`Cheema(redact_secrets=True)`) and a tamper-evident audit log (`AuditLog(chain=True)`)
- Guards for apps that call a language model (`cheema.llm`): mark user and fetched text as untrusted, and check model output before it reaches SQL (`check_sql`), a command (`safe_argv`), a URL (`check_url`) or a page (`safe_html`), with `redact_secrets` for logs

### Errors
- `HTTPException` (alias for `HTTPError`)
- Custom exception handlers with `@app.exception_handler(...)`
- Opt-in RFC 9457 problem-details errors (`Cheema(problem_details=True)`, `application/problem+json`)
- `HTTPError(..., headers={"Retry-After": "30"})` adds headers to the error response

### WebSockets and Server-Sent Events
- WebSocket route support via `@app.websocket(...)`
- WebSocket auth helpers (`websocket_token_auth`, `websocket_jwt_auth`) and OpenAPI WS extension docs (`x-cheema-websockets`)
- `EventSourceResponse` for SSE

### Testing
- Testing utilities: sync `TestClient` and async `AsyncTestClient` with WebSocket test sessions
- `TestClient`/`AsyncTestClient` accept `json=` and query strings embedded in the path

### File uploads and static files
- Multipart/form-data parsing with `UploadFile`
- Multipart hardening: per-file/part/field limits + upload spooling to disk
- Static file mounting
- File hardening: `ETag`/`If-None-Match` + byte range (`206`/`416`) and `If-Range` support
- SPA fallback routing on `mount_static(..., spa_fallback=True)`, serving `index.html` for extensionless client-side routes while still 404ing missing real assets

### App lifecycle and state
- Lifespan startup/shutdown handlers, and a `Cheema(lifespan=...)` async context manager
- Lifespan state resources with cleanup guarantees (`app.add_state_resource(...)`)
- `@app.after_startup` hooks that run once everything has started, waited for or in the background
- A startup banner from `cheema run` / `cheema dev` with the app's version, profiles and startup time; your own text with `Cheema(banner=...)`

### Databases
- `app.add_database(...)` opens a pool at startup and closes it at shutdown; `use_database()` gives each request a connection, with `transaction=True` to commit or roll back with the handler
- Built-in `SQLiteDatabase` on the standard library (worker threads, WAL, savepoints), with nothing to install
- `PostgresDatabase` (asyncpg), `RedisDatabase` and `MongoDatabase` (PyMongo async) as the `[postgres]`, `[redis]` and `[mongodb]` extras
- `MySQLDatabase`, `SQLServerDatabase` and `OracleDatabase` as the `[mysql]`, `[mssql]` and `[oracle]` extras
- Warehouses for reporting routes: `DatabricksSQLDatabase`, `SnowflakeDatabase`, `BigQueryDatabase` and `DuckDBDatabase` as the `[databricks]`, `[snowflake]`, `[bigquery]` and `[duckdb]` extras
- Cloud NoSQL: `DynamoDBDatabase`, `CosmosDatabase` and `FirestoreDatabase` as the `[dynamodb]`, `[cosmos]` and `[firestore]` extras, plus `DBAPIDatabase` for any other DB-API driver
- Readiness route (`app.add_readiness_route("/ready")`) that pings every database, plus query counts, timings and a slow-query log
- Async SQLAlchemy: `register_sqlalchemy()` takes `postgresql+asyncpg://` and other async URLs and hands out `AsyncSession`s
- Versioned SQL migrations: `V001__create_users.sql` files run once in order with checksums, undo files, Python steps, `cheema migrate up|down|status|validate|repair` and an optional run at startup

### Production and operations
- Reliability defaults: request timeout, max body size, max concurrency
- Retry, timeout, circuit breaker and concurrency limits: `@retry(attempts=3)`, `@timeout(2.0)`, `CircuitBreaker("payments")`, `@bulkhead(10)`, for sync and async functions, with 503/504 answers and `/actuator/circuitbreakers`
- Feature flags (`app.features`, `require_feature("new-checkout")`) from config, `FEATURE_*` variables or a change at runtime, with stable percentage rollouts by user or tenant
- Runtime settings model (`CheemaSettings`) + `Cheema.from_env()` for env-driven deploy config
- Config files and profiles: `app.toml` + `app-<profile>.toml`, `.env` files, `APP_*` overrides, `${...}` placeholders and typed settings checked at startup (`Cheema.from_config()`, `app.add_settings()`, `use_settings()`)
- Graceful shutdown request draining (`shutdown_drain_timeout`)
- Built-in ops status endpoint via `app.add_status_route()` (route table, middleware stack, uptime, inflight requests, optional auth gate and custom `extra` payload)
- A built-in admin dashboard at `/actuator/admin` (`include=[..., "admin"]`): one small page with no extra packages that costs nothing while closed and about 0.3 ms of CPU per refresh while open
- Ops endpoints with `app.add_actuator()`: health with liveness and readiness, info, metrics, Prometheus, log levels changed at runtime, env with secrets masked, thread dump, route list and startup timing, behind one `auth` gate and optionally on a separate admin port
- Pluggable `MemoryCache` primitive, shareable between `ResponseCacheMiddleware` and your own route handlers, with tags and `invalidate(tag=...)`
- JSON logs with one switch (`Cheema(log_format="json")`): request and trace IDs on every line, W3C `traceparent` continuation and a default access log
- Log presets for Datadog, New Relic, Graylog (GELF), CloudWatch, Google Cloud and Azure Monitor, plus OpenTelemetry field names
- Named application events (`app.log_event("order.created", ...)`), with built-in events for startup, rate limits, CSRF rejections and failed jobs
- Per-route response caching (`@app.get(..., cache=60)`) with `ETag`/`304`, `Cache-Control`, `Vary` and tag invalidation
- `@cached` decorator for any async function, with single-flight calls and clearing by tag

### Background jobs
- Background job primitives: `InMemoryJobQueue` with retries, delay/schedule, and idempotency keys
- Durable `JobQueue` with `SQLiteJobStore` or `RedisJobStore`: leases, retries, a dead-letter list with replay, and `cheema worker` to run workers in their own process
- Queue adapters: `CeleryQueueAdapter`, `RQQueueAdapter`, `RedisQueueAdapter`
- Scheduled jobs: `@app.every(minutes=5)` and `@app.cron("0 2 * * *", timezone=...)`, run once across workers with a SQLite or Redis lock

### Events and messaging
- App events: `@app.on("user.*")` listeners and `await app.emit(...)`
- `Broadcast` pub/sub channels across workers on Redis or Postgres, with WebSocket relay and SSE streams
- Message brokers with one small API: `RabbitMQBroker`, `SQSBroker`, `SNSBroker` and `AzureServiceBusBroker` as the `[rabbitmq]`, `[sqs]`, `[sns]` and `[servicebus]` extras
- CloudEvents 1.0 (`CloudEvent`, `read_cloud_event`, `CloudEventResponse`) in structured and binary modes

### Data and dashboards
- Streaming `CSVResponse`, `NDJSONResponse` and `JSONArrayResponse` from lists, generators and async generators, with `table_response()` picking the format from `?format=` or `Accept`, with formula escaping on by default so spreadsheets show typed text as text
- Return a pandas or polars DataFrame, a pyarrow Table, a DuckDB relation or a DB-API cursor from a handler and it streams as JSON, CSV or NDJSON, with none of those libraries imported
- Memory stays flat on large exports: 1,000,000 rows streamed at a peak of about 34 MB, against about 810 MB for pandas ([benchmark](BENCHMARKS.md#published-results-streaming-export-vs-pandas)); Cheema streams rows but does not compute on them, so keep pandas, polars or DuckDB for that
- Login gate for mounted apps (`app.mount(..., auth=login_required(login_url="/login"))`) that reuses the session login, WebSockets included
- `mount_streamlit(app, "/dash", "dash.py")` with the `[streamlit]` extra: Streamlit's runtime starts and stops with the app, under the same login

### Agent tools (MCP)
- `app.add_mcp("/mcp")` serves chosen routes as Model Context Protocol tools for Claude and other AI agents, with no extra packages
- Routes join with `@mcp.expose()`, `include=[...]`, `include_tags=[...]` or `include_paths=["/reports/*"]`, and `exclude=[...]` keeps routes out; nothing is exposed by default, and only GET and HEAD routes can be tools unless you allow writes
- Tool names, descriptions and input and output schemas come from the route, its docstring and the same code that builds OpenAPI
- Each call runs through the app with the caller's `Authorization` header, so the route's auth, scopes, roles, validation, middleware and rate limits apply
- Speaks MCP 2026-07-28 and the older `initialize` handshake (2025-03-26 to 2025-11-25), with Origin checks, reply size caps and call timeouts
- Sign-in for the endpoint itself with `auth=jwt_auth(...)`: OAuth protected resource metadata for discovery, 401 and 403 `WWW-Authenticate` challenges, token audience checks, and `fixed_token_auth()` for tests
- Sign-in for agents' users with the app's own accounts, `add_mcp(oauth=OAuthSignIn(...))`: OAuth 2.1 with PKCE and client registration, so a client needs only the endpoint's address and each token carries that user's scopes and roles
- Progress on long calls with `Depends(mcp_progress)`, and questions to the user before an action with `Depends(mcp_elicit)`: `ask.confirm("Cancel order 4?")` or a short form; a client that can't ask doesn't get the action done
- Write routes as tools only with `allow_writes=True` and `@mcp.expose()`; tool calls are recorded as `mcp.tool_call` audit events and `forward_headers` sends chosen headers on to the route
- Tools that aren't routes with `@mcp.tool()`, read-only resources from functions or GET routes with `@mcp.resource("orders://recent")` and `@mcp.expose_resource()` (row caps, CSV), and ready-made prompts with `@mcp.prompt()`
- Ops tools from the actuator with `mcp.add_ops(actuator)` (health, info, metrics, circuit breakers and more, read-only, under the actuator's own auth), scheduled job and job queue tools with `mcp.add_jobs()` (running a job only with `allow_run=True`), and app commands as tools with `mcp.add_commands([...])`
- Tools from other MCP servers with `mcp.add_remote(url)`, and presets for Databricks Genie spaces (`mcp.add_databricks_genie(space_id)`) and Snowflake-managed MCP servers with Cortex Analyst and Cortex Search (`mcp.add_snowflake_cortex(database, schema, server)`), under the app's own sign-in, audit log and limits
- `cheema mcp main:app` serves the endpoint over stdio for agents that start a local command, `cheema mcp main:app --check` lists the tools and warns about likely problems, and `MCPTestClient` tests tools without a running server

### Templates and CLI
- Optional Jinja2 templates (`Jinja2Templates`, `[templates]` extra) with `url_for` in templates
- Translations from JSON or TOML files per language, picked from `?lang=`, a cookie or `Accept-Language`, with plurals and a `t()` helper for templates (`app.add_translations("locales")`, `use_translator()`)
- `cheema dev` / `cheema run` command with stdlib-only file-polling reload (uvicorn via the `[server]` extra)
- Your own commands with `@app.command()`: `cheema cmd seed-users 10 --admin`, with arguments and options read from the function's parameters and the app started for you

### Performance, typing and tooling
- Compiled route plans (signature inspection happens at route registration, not per request)
- Typed package (`py.typed`), with route options typed on every verb helper
- `py_cheema_api` import alias
- Benchmark suite + perf regression gates in CI (`benchmarks/bench_runtime.py`)
- CI release gates: Python matrix tests/lint + package build and `twine check`, with trusted publishing workflow

## What's New

### v2.0.0 (not released yet)

**Added**

- `Cheema(self_healing_errors=True)` adds `retry_guidance` to refused requests: where each problem
  is, what to do and what the value has to be, so a program or an AI agent can correct the request.
  `HTTPError(..., retry_guidance=[...])` sends your own. It is off by default.
  [Retry guidance](docs/api-reference.md#retry-guidance).

### v1.5.3

The last 1.5.x release. The features of all releases were tested again, most of them on running
servers and with options combined, and the bugs that turned up are fixed here, apart from a few whose
fix would change working apps: those wait for 2.0.0. Upgrade: several of the bugs are security holes.
Read [Upgrading from 1.5.2](#upgrading-from-152) first, because some apps
will notice a change.

**Security: sign-in and access**

- Scopes are checked on every use of a sign-in dependency. When a request used the same one twice, as
  with `Depends(user)` on the app and `Security(user, scopes=["admin"])` on a route, only the first
  use's scopes were checked.
- Every `auth=` gate (`mount()`, `mount_host()`, `docs_auth=`, the actuator, the status route, MCP) is
  asked in the same way. Gates with `Depends()` parameters, gates that `yield` or answer with a
  redirect, `require_scopes(claim=...)` and sign-in helpers with `auto_error=False` let callers in.
- `login_required(check=...)` waits for an `async` check. Before, it let every signed-in user pass.
- A second `mount()` at the same prefix without `auth=` no longer removes the gate, and
  `current_principal()` never names the user of an earlier request on the same connection.
- With several MCP endpoints on an app, `expose()` on one no longer offers the tool on the others. A
  tool call always runs the route it was made from, `add_jobs(scheduler=...)` keeps to that scheduler,
  and OAuth codes and refresh tokens work only at the endpoint that gave them out.
- `security=[...]` on a route, which only documents it, no longer counts as an auth check for
  `deny_by_default`, and the production check finds weak secrets in more places.

**Security: data of one user reaching another**

- A response object that a handler returns again and again no longer keeps the cookies, headers and
  background tasks that an earlier request added.
- A parameter default that is a list, dict or set is copied for each request.
- A database connection never goes to another request while a query that a timeout cut off still runs
  on it.
- `@cached` on methods, `cache=` routes with `vary=`, and `ResponseCacheMiddleware` with a custom
  `key_func` no longer mix up callers, agents calling such routes as MCP tools included. Pages that start or change a session, or hold a CSRF token,
  aren't cached.
- Undeclared fields are left out of a reply in more shapes: inside tuples, sets, mappings and generic
  models, in pydantic objects, and in rows and events of streams. `response_model_exclude` and the
  like apply there too.
- Session changes and sign-outs made in a mounted app, or behind `ProxyHeadersMiddleware`, are saved,
  and a slow request can't bring back a session that was signed out.

**Security: input**

- `Annotated[Item, "a note"]` no longer turns off validation of a parameter or body, and declared limits
  are enforced where they were skipped without a word (`Decimal` and number enum parameters; sets,
  unions, `bytes` and dicts in models). Validators written above `@classmethod` run.
- Visitors who open live streams and leave can't stop the server any more. With default settings, 200
  endless streams left open that way took every request slot for good. A stream now gives its slot back
  when its client leaves, and is stopped after 5 minutes if it is still running then
  (`Cheema(abandoned_stream_timeout=...)`). Files are no longer read on for a client that has left.
- An exception handler that never ends no longer keeps its request slot: after 30 seconds, or
  `request_timeout` if that is longer, the client gets a plain 500.
- Requests that could hold up the whole server are answered quickly: long paths on routes with several
  parameters in one part, deeply nested unions, hostile text with `redact_secrets=True`, large form
  headers, ZIP files that lie about their size, long MCP resource addresses.
- `check_sql()` closes more ways around `tables=`, `check_url()` and `fetch()` read addresses as
  browsers do, `fetch()` has a limit on the whole call (`total_timeout=`), `TrustedHostMiddleware`
  refuses odd `Host` values, and a webhook delivery can't be sent again with its headers respelled.
- Templates escape values unless the file is plain text (`.txt`, `.md`, `.csv` and the like). Names such
  as `page.html.j2` and `page.jinja2` were not escaped.
- Secrets stay out of more places: exceptions and named fields in JSON logs, lists and URLs in
  `/actuator/env`, lists in audit events, and errors about wrong settings. A request can't forge a log
  line or a metric.

**New setting**

- `Cheema(validate_annotated=True)` checks `Annotated[...]` values of a JSON body inside a list,
  dict or `Optional`, and on dataclass and `TypedDict` fields, such as the numbers in
  `list[Annotated[int, field(ge=1)]]`. It is off by default, and they are then accepted as sent, as in
  earlier releases. Turning it on refuses wrong values with a `422`, so try your clients first.
  [What it covers](docs/api-reference.md#stricter-options).
- `cheema security` and the production startup check warn about routes that take such values without
  checking them (`annotated_not_validated`). It is a warning only, and the app starts.

**Fixed**

- **Behind a path prefix:** routes, docs, static files, mounts, MCP and WebSockets answer under
  `--root-path` and inside a Starlette-based app. They were all a 404. Redirects keep the prefix.
- **Requests:** declared `Body()` defaults are used; repeated cookies and headers are all read; file
  names with `;` arrive whole; odd text and huge numbers no longer cause a 500, and NaN no longer
  passes a limit; `request.json()` and the like work without `receive`; WebSockets have `app` and
  `state`, so `use_database()` works there.
- **Replies:** DuckDB 2 relations, tables with `columns=`, missing values as `null`, text with half an
  emoji, `headers=` as a dict, repeated headers on files, `If-Range`, and download names in any
  language. Background tasks run after the reply behind compression too. Large downloads leave room
  for other requests.
- **Dependencies:** every `yield` dependency is closed, also after a timeout or when another one fails
  to close, and a refused request rolls back `use_database(transaction=True)`.
- **Errors:** handlers for 500, 408, 401, 403 and 404 run wherever that status arises; a handler that
  fails is logged and answered; WebSocket errors are logged; a failed startup shuts down what it had
  started.
- **Databases:** requests that use two connections no longer block every database route for each other,
  and neither do slow plain handlers; DuckDB transactions commit and roll back; a slow or silent server no longer freezes
  other routes; streamed replies and background tasks keep a working connection; TLS options in a
  MySQL URL are used; migrations of several processes no longer block each other.
- **Jobs, brokers, schedules:** a killed Redis worker loses no job; workers take only jobs they have a
  handler for; Postgres broadcasts reconnect; broker handlers may finish when the app stops; RabbitMQ
  queues exist before the first message; `timezone="local"` follows clock changes.
- **Ops:** health checks run side by side and off the event loop; totals over several workers are right;
  feature flags and settings read hyphens, comments and odd values as documented; `cheema run
  --no-access-log`; bulkheads and circuit breakers cover functions with `yield`.
- **OpenAPI:** the document is valid 3.0.3, describes containers, nullable fields, several bodies and
  pydantic models as they are, and has the same order on every start.
- **MCP and test clients:** tools read and answer more kinds of routes, errors are told as tool errors
  with their reason, `def` resources no longer block the server, `cheema mcp` survives any input, and
  `AsyncTestClient` takes `files=`.

#### Upgrading from 1.5.2

No names or settings were removed. These cases behave differently, most of them because what the docs
say now happens:

| Case | 1.5.2 | 1.5.3 | What you may need to change |
|---|---|---|---|
| The same sign-in dependency used twice in a request, with scopes on the second use | the second use's scopes were ignored | 403 without them | Give those users the scope, or take it off the route |
| `auth=jwt_auth(auto_error=False)`, or another optional sign-in, as a gate | let everyone in | 401 without a user | To let everyone in, wrap it: `auth=lambda request: optional(request)` |
| `SecurityPolicy.strict()` in production, and a route with `security=[...]` but no sign-in that the check knows, or a weak secret in `oauth2_*` or `secret_key_fallbacks` | started | stops at startup | Mark your own sign-in dependency `@auth_check` or the route `@public`, and change the secret; `CHEEMA_SECURITY_CHECK=warn` only warns |
| A parameter default that is a list, dict, set, dataclass or model, used to keep data between requests | shared by all requests | a copy for each request | Keep the data in a module-level name and use that in the function. Names that start with `_` are not copied |
| A parameter with a note in `Annotated`, such as `n: Annotated[int, "page"]` | text, unchecked | an `int`, or a 422 | Annotate it `str` to keep the text |
| Limits on `Decimal` and number enum parameters and on set, union, `bytes` and dict fields, and validators that never ran | ignored | enforced, 422 | Correct the limit or validator if it refuses good data |
| `Body(default=...)` that isn't sent | `None`, or a 422 without a body | the default | Write `default=None` to get `None` |
| Templates named `.html.j2`, `.jinja2`, `.svg` and other names that aren't plain text | values not escaped | escaped | `{{ value\|safe }}` for ready-made HTML, or `Jinja2Templates(dir, autoescape=...)` |
| Text events that end in a line break, such as `yield "[DONE]\n"` | the break was dropped | it arrives | Leave it off where the client compares the text |
| An app under `--root-path` | 404 for its own routes | answers, `/docs` and the actuator included | Set `docs_auth=` and `auth=` if those pages were only hidden by the bug. Take out an `app.use_asgi()` middleware of yours that cuts the prefix off without checking that it is there |
| `@mcp.expose()` with several endpoints | the tool was on all | only on that endpoint | Mark the route with each endpoint |
| `def` MCP resources and prompts, and plain health checks | ran on the event loop | run in a thread, with the timeout | Use `async def` for objects tied to the server's thread, such as a module-level `sqlite3` connection |
| A request refused after a dependency wrote rows with `transaction=True` | rows kept | rolled back | Write such rows (a log of failed tries) without `transaction=True` |
| DuckDB `transaction()` | did nothing | real, so two writers can conflict | Retry on a conflict |
| `conn.raw` writes on MySQL, SQL Server and Oracle without a commit | sometimes saved by a later request | rolled back | Call `conn.raw.commit()` |
| `@bulkhead` and `CircuitBreaker` on a function with `yield` | had no effect | limit it; a `@bulkhead` stream stops when its client leaves | Take the decorator off if you don't want the limit |
| A stream still running after its client left | ran on for good, in its request slot | runs on without the slot, and is stopped after 5 minutes (10 seconds if it keeps a database connection), or when more than `max_concurrency` of them run | `Cheema(abandoned_stream_timeout=...)` for more time; `response.stop_on_disconnect = False` for one that has to finish. Your own ASGI middleware must answer `http.disconnect` only once the client has left |
| A request that holds connections while every other one also waits for a second one (MySQL, PostgreSQL and the like) | all of them waited 10 seconds, then got a 408 | one gets a 408 at once, and the others go on | Share one `use_database()` alias, or a larger pool |
| A quiet event stream on a request whose body the app never read | ended after `ping_interval` | stays open while its client is there | Nothing |
| A job without a handler | failed at once | waits, with a warning, and fails after 7 days | Nothing |
| Stopping with a broker handler running | cut off at once | waits up to 30 seconds | `stop_timeout=0` on the broker |
| `CORSMiddleware` | `Vary: Origin`, or `Access-Control-Allow-Origin: *`, on some replies | on every reply | Nothing |
| `RateLimitMiddleware` | `/items` and `/items/` counted apart | counted together | `key_func=` to count your own way |
| POST, PUT and DELETE on a page of a single-page app | the page | 404 | Nothing |
| The OpenAPI 3.0.3 document | `webhooks`, numeric `exclusiveMinimum`, `oneOf` for unions | `x-webhooks`, `minimum` with `exclusiveMinimum: true`, `anyOf` | Generate clients again; `openapi_version="3.1.0"` keeps the first two |
| `redact_secrets=True` | left some secrets | hides more text, and log fields named `password`, `api_key` and the like | Nothing |
| A `FEATURE_*` variable or `[features]` entry that can't be read, such as `enabled` | ignored | turns the flag off | Write `true` or a number for a percentage |
| `client.get(..., follow_redirects=True)` in tests and a redirect to another host, your public one included | followed inside the app | returned | Send that host in the `Host` header |
| Undeclared fields of a model inside a tuple, set, mapping or generic model, and in streamed rows | sent | left out | Declare them, or `Cheema(filter_response_containers=False)` |
| `?max_size=` and `?default_size=` with `parse_pagination` | read from the query | ignored | Set them in the app: `Depends(functools.partial(parse_pagination, max_size=500))` |
| Workers of 1.5.2 and 1.5.3 side by side during a deploy | | a schedule with a name of its own can run twice, and a killed 1.5.2 worker can still lose a Redis job | Stop the old workers first where that matters |

Smaller changes:

- **Replies:** missing values of a DataFrame or Arrow table are `null` in JSON and empty in CSV. CSV
  column names that look like formulas are escaped, numbers aren't. `columns=` on a table picks
  columns by name. App encoders and `strict_json` apply to responses you build yourself (`encoders={}`
  turns that off). `RedirectResponse` encodes spaces and letters outside ASCII. A `Content-Type` in
  `headers=` replaces the default one. HEAD on a file sends no body.
- **Errors:** more errors reach your exception handlers and the `cheema.error` log.
  `build_bearer_guard` answers 401, not 422 or 500. `require_scopes(user=...)` adds `mode` to its 403,
  uses `status=`, and `any_of=True` needs one of the scopes, not all.
- **Sign-in:** an expired JWT key set stays in use while a new one is fetched, for at most a day.
  `check_sql()`, `check_url()` and `TrustedHostMiddleware` refuse more.
- **Outbound calls:** `fetch()` and `afetch()` stop after 30 seconds in all, or later with a longer
  `timeout` or a larger `max_bytes`; set `total_timeout=` to choose. A reply shorter than its
  `Content-Length` raises `OutboundBlocked`.
- **Webhooks:** a delivery with a signature already seen within the window gets a 409, also with
  another `X-GitHub-Delivery`, so give each hook its own `verify_webhook()`. With `id_header=` and no
  signed time the id alone counts, as before.
- **Audit log:** a call that a timeout cuts off is recorded as a `failure`. With a `chain_key`, call
  `prune()` on the sink you gave to `AuditLog`, or `verify()` reports it.
- **Uploads:** text that starts with an HTML tag is `text/html`, Markdown included. Archives inside
  archives are found by their contents. Names are cut at 255 bytes.
- **WebSockets:** a broadcast goes to all clients at once, and one that takes no message for 10
  seconds is closed (`manager.send_timeout`).
- **Databases:** a wrong `ssl_ca` path in a MySQL URL stops the connection, and other unknown options
  give a warning. Postgres waits at most 5 seconds for open connections when the app stops.
- **Jobs:** `InMemoryJobQueue` keeps the newest 100,000 finished jobs (`keep_finished=`). Two queues,
  brokers or databases with one name give a warning.
- **Settings:** `add_settings(PydanticModel, strict=True)` stops at startup for keys the model doesn't
  have.
- **Health, logs, metrics:** a plain check slower than `health_timeout` is down. Static files are one
  route, `/static/{path}`, and mounted apps show their own route with the prefix. In metrics, made-up
  methods count as `OTHER`, and with `multiprocess_dir=` there is no `process` label.
- **MCP:** a value with `/` for a one-part path parameter is a tool error; use `{name:path}`. Replies
  cut at `max_result` from tools with an output schema, and redirects, are tool errors.
- **Tests:** the clients decode `%20` and the like in paths and drop cookies that the server ends. An
  entry in `dependency_overrides` applies once: with `{a: b, b: c}`, `a` gives `b`.

Requests take 1 to 4 microseconds longer, static files and streams about 8, which hardly shows behind
a server; large CSV exports are about 10 % slower, and routes with `async` `yield` dependencies over a
third faster.

### v1.5.2

JWT sign-in fixes. Upgrade if you use `jwt_auth`, `websocket_jwt_auth` or an `oauth2_*` helper
with `jwks_url=` or `public_key=`.

**Fixed**

- With `jwks_url=`, only RSA keys were read, so every ES256, ES384, ES512, ES256K and EdDSA token
  got a 401. EC and EdDSA keys now work.
- With `jwks_url=` or `public_key=` and no `algorithms=`, every token got a 401, including the MCP
  example in the docs. The algorithms now come from the key (its `alg`, if the key set names one),
  never an HMAC one.
- A key the provider had just rotated in was refused for up to 5 minutes. An unknown `kid` now
  downloads the key set again, at most once every 30 seconds for each key set cache, which is one
  per `jwt_auth` unless you share it (`JWKSCache(min_refresh_seconds=30)`). These downloads run in
  their own two threads. At most 8 requests wait for them, for up to 5 seconds, and the rest get a
  401.
- With `secret=` and `public_key=` both given and `algorithms=` naming both kinds, RS and ES tokens
  were checked against the secret. Each is now checked with its own key.

**Security**

- A public key could be used as an HMAC secret, so anyone holding it could sign their own tokens.
  This happened with `secret=` set to a public key, and with `public_key=` given as bare base64 (no
  `BEGIN` line), a JSON key or, on older PyJWT, other layouts. HS tokens are now refused when the
  key is recognisably public: PEM or certificate, SSH, a JWK or key set in JSON, DER, and base64 or
  hex of these. This is a safety net and can't know every format (a raw Ed25519 key looks like any
  random secret), so pass public keys as `public_key=` in PEM. A PEM public key passed as `secret=`
  still verifies RS, PS, ES and EdDSA signatures.
- An empty `secret=` or `public_key=` accepted tokens signed with an empty key in some setups
  (`websocket_jwt_auth` on older PyJWT). Empty keys now count as not given.

**Upgrading from 1.5.1**

- Routes that refused every token because of the bugs above now let correctly signed tokens in.
- If your own token issuer signs HS256 using a public key's text as the secret, those tokens are now
  refused. Sign with the private key, or use a random secret.

Tokens that carry `aud` are still refused unless you pass `audience=` (except with `secret=` and
plain HS256).

### v1.5.1

Fixes for two serious bugs in 1.5.0 and an older caching leak. Upgrade if you use
`EventSourceResponse` or `ResponseCacheMiddleware`.

**Fixed**

- A quiet event stream whose client had left stayed open for good, holding one of the
  `max_concurrency` slots. With default settings, 200 of them stopped the server from answering.
  Such a stream is now stopped once no event has come for `ping_interval` (15 seconds by default),
  as 1.4.0 did, while a quiet stream with its client still there stays open. The exception is a
  request whose body the app never reads: the client can't be watched, so the stream ends after that
  quiet time, as in 1.4.0.
- A quiet event stream with its client still there kept the server from stopping, so a restart or
  deploy hung until the process was killed. On SIGINT or SIGTERM such a stream now ends once it has
  been quiet for `ping_interval`, as in 1.4.0, and the client can reconnect. The server's own signal
  handler still runs.
- A client that left before a watched stream started no longer logs an error or skips the reply's
  background task.
- `ResponseCacheMiddleware` ignored a reply's `Vary`, so a reply that varied on a header, such as
  one naming the user, could be served to someone else. This is older than 1.5.0. It now keeps a
  copy per value of the named headers, and no longer stores a reply with `Vary: *` or
  `Cache-Control: no-cache`.

There are no breaking changes. On 1.5.0 and unable to upgrade yet?
`Cheema(stop_streams_on_disconnect=True)` covers the first bug for event streams requested without a
body, and `uvicorn --timeout-graceful-shutdown 5` the second.

### v1.5.0

Faster requests, classes that can be named before they are defined, an option to stop streams, and bug
and security fixes. Some behaviour changes, so read "Breaking changes" below before you upgrade.

**Faster**

- Requests spend less time in the framework, most of all on JSON replies with many rows and on
  `Model` request bodies. Nothing to turn on, and replies are the same.

**Added**

- `Cheema(stop_streams_on_disconnect=True)` stops a streaming reply when its client leaves, so an
  endless stream doesn't run on and hold a request slot. It is off unless you turn it on, because
  code after the last chunk doesn't run for a stream that is stopped. Background tasks and
  dependency cleanup still run. One reply can choose with `response.stop_on_disconnect`.

**Fixed**

- A server-sent event stream that stayed quiet for longer than `ping_interval` (15 seconds by
  default) ended after the ping. It now stays open while its client does, and ends once the client
  has left. A `TimeoutError` raised by the generator is now an error, not a ping.
- A stream whose content never waits no longer holds up other requests once its client has left.
- A client that left while sending its body froze the whole server, and a cut-off upload reached the
  handler as a shorter file. Both are now a `400`.
- The response caches could give one caller another's reply: requests with an API key header were
  cached for everyone, `ResponseCacheMiddleware` ignored the host and `Accept-Encoding`, and
  `Cache-Control`, `Set-Cookie` and `Vary` set through `response: Response` on a `cache=` route
  were not looked at.
- `check_sql(tables=...)` could be passed by naming a table another way, such as `"users"`,
  `(users)` or `TABLE users`.
- `app.use(GZipMiddleware())` and the app's other ASGI middleware made every request a `500`.
- `GZipMiddleware`, `CompressionMiddleware` and `ResponseCacheMiddleware` held a stream back until
  it ended. The compression ones also compressed `206` range replies.
- Two models with the same name shared one schema in OpenAPI and MCP.
- A client could set a `ClassVar` of a `Model`, and one without a value was a required field.
- A route's `max_file_size=` didn't let a file over `max_body_bytes` (1 MB) in.
- `int | str` parameters refused text, a NUL in a static file path was a `500`, and so was an MCP
  request holding a number with thousands of digits.
- A `Model` that names something never defined is no longer rebuilt for every nested value.
- A request body class defined after its route is read and validated. It was taken for a query
  parameter, so every request got a `422`.
- `response_model="User"`, `list["User"]` and models that name a class defined later now filter and
  validate replies. They sent every key, or left that field unchecked.
- Built-in MCP sign-in: a failed `load_user` call no longer ends the user's sign-in, a full memory
  store keeps its revocations, very deeply nested JSON is a `400` instead of a `500`, and a
  client's name can't reorder the text on the sign-in page. These came from an internal review.

**Breaking changes, upgrading from 1.4.0**

Check these before you upgrade. Where there is a way back to the 1.4.0 behaviour, it is named.

- **Reply models named as text.** A `response_model` given as a name, or naming a class defined
  later, now filters and validates replies. Keys the model doesn't declare are no longer sent, and
  a reply that doesn't fit is a `422`, as with the class itself. Return annotations under
  `response_model_from_annotation=True` too. `Cheema(resolve_later_response_models=False)` leaves
  replies as they were.
- **Classes defined later.** Parameters, request bodies and `Model` fields that name one are now
  validated and converted. Values that don't fit are a `422`. No switch.
- **`ClassVar`.** A request can't set a `ClassVar` of a `Model`, and one without a value is no
  longer required. `model_config = {"class_var_fields": True}` makes it a field again.
- **`int | str` parameters** accept text that isn't a number, so the handler can get a `str`.
  No switch.
- **API keys and caches.** Requests with `x-api-key`, or a header given to `api_key_auth()`, are no
  longer cached. `RouteCache(vary=["x-api-key"])` caches one copy per key. Where the reply is the
  same for everyone, use `ResponseCacheMiddleware(private_headers=())` or
  `RouteCache(skip_authorized=False)`. The second also caches requests that send `Authorization`
  or a cookie.
- **`ResponseCacheMiddleware`** keeps one entry per host and `Accept-Encoding`. No switch;
  `key_func=` sets a key of your own.
- **`cache=` routes and `response: Response`.** Headers the handler sets there are now stored and
  sent on cache hits too, so don't put per-request values there. A `Vary` set that way varies the
  cache. A reply marked `private` or `no-store`, or setting a cookie, by the handler or a
  dependency, is not stored. No switch.
- **`check_sql()`** refuses more, with or without `tables=`: dollar quoting, functions such as
  `nextval` and `crosstab`, `q'...'` and `U&'...'` text, and tables named in other ways.
  `check_sql(..., strict=False)` checks as 1.4.0 did.
- **Upload limits.** A route with `max_file_size=` takes uploads of that size, even over
  `max_body_bytes`. Set `max_body_bytes=` on the route to keep a lower cap.
- **Cut-off bodies.** A client that leaves while sending its body raises a `400` error, also from
  `request.stream()`, which used to hang or end early. No switch.
- **OpenAPI and MCP names.** Classes that share a name get separate schemas, all but one with the
  module added. Regenerate clients built from them. No switch.
- **Event streams** that stay quiet past `ping_interval` stay open while the client is there, and a
  `TimeoutError` raised by the generator is an error, not a ping. No switch.
- **Streams behind compression or response cache middleware** are sent as they are made. One that
  fails part way reaches the client as a cut-off `200`, not a `500`. No switch.
- **Smaller ones:** `206` range replies are not compressed, and the "cannot resolve" warning comes
  when the app is first used, not at the decorator, with new wording. No switch.

### v1.4.0

Agent tools: your API's permissions apply to agents automatically, and long or risky calls no
longer run in silence. See [Agent tools (MCP)](docs/mcp.md).

**Added**

- **Progress:** `Depends(mcp_progress)` streams how far a tool has got to the agent. Progress from other MCP servers (`add_remote()`, Genie, Cortex) is passed on.
- **Questions:** `Depends(mcp_elicit)` asks the agent's user to confirm an action or fill in a short form (MCP elicitation), on both current and older protocol versions, over HTTP and stdio.
- **Sign-in:** `add_mcp(oauth=OAuthSignIn(...))` lets an app with its own users be the OAuth server for its MCP endpoint.
- `MCPTestClient.call_tool()` takes `progress=` and `answer=`.

**Fixed**

- `GZipMiddleware` and `CompressionMiddleware` held server-sent events back until the stream ended.
- A tool call stopped by its timeout stayed counted as in flight, so shutdown waited for it.

Nothing changes for a tool that doesn't report, ask or use the new sign-in. No API was removed.

### v1.3.0

Fixes for things that went wrong without an error, and the features behind many of them.

**Data**

- `response_model=list[User]`, `User | None` and other shapes around a model now send only the declared fields, as do pydantic subclass instances and server-sent events. DataFrames and database cursors lose the other columns.
- A model that inherits from another keeps the parent's fields in replies.

**Fixed**

- Static files no longer hide routes, and `/users/me/posts` is found beside `/users/{user_id}/posts`.
- Server-sent event `id` and `event` values can't add fields to the stream.
- `cheema.outbound.fetch()` no longer sends `Authorization` or cookies on when a redirect changes the port, or goes from `https` to `http`.
- `204` and `304` replies never send a body, `bytes` are sent as bytes, and generators are streamed as JSON Lines, each item as it is made.
- The docs pages escape their title and work behind a proxy path.
- A WebSocket dependency that refuses closes with 1008 instead of failing with a 500 ([#26](https://github.com/pareshpanat/py-cheema-api/issues/26)), and a client closing a WebSocket is no longer recorded as 1011 ([#27](https://github.com/pareshpanat/py-cheema-api/issues/27)).
- A badly formed JSON body is a `422` that says where, and a body nested too deeply to parse is a `422` instead of a `500`.
- Production warnings show even when logging isn't set up, and `cheema run --production` help says what it does.

**Added**

- `HEAD` for `GET` routes, `exception_handler(404)`, router WebSockets and nested routers.
- Parameters that share a path position, and `/files/{name}.{ext}`.
- Models for query, header, cookie and form parameters, and every validation error at once.
- `BackgroundTasks`, per-route upload limits, `response_model_exclude_unset` and friends, `default_response_class`.
- `basic_auth()`, `api_key_query()`, `api_key_cookie()`, `OAuth2PasswordRequestForm`.
- Test client `files=` and `follow_redirects=`.

**Off until you switch them on**

`typed_params`, `dependency_cleanup`, `validate_dependency_bodies`, `reject_unknown_results`, `strict_json`, `method_not_allowed`, `require_content_type`, `response_model_from_annotation`, `utf8_filenames` (non-English upload file names) and `openapi_version="3.1.0"`. See [the API reference](docs/api-reference.md#stricter-options).

#### Upgrading from 1.2.2

No API was removed. These replies differ from before:

- Fields that a wrapped `response_model` doesn't declare are gone. Keys must match field names, including case. `Cheema(filter_response_containers=False)` turns this off.
- A child model sends its parent's fields, so check any that relied on leaving them out; `model_config = {"inherit_fields": False}` does that.
- `HEAD` runs the `GET` handler instead of answering `404`. A check of your own that looks only for `GET` should include `HEAD`.
- A route now answers before the SPA fallback page or a static `404`.
- A `422` may list more than one error, and a JSON syntax error has a `detail` with the line and column.
- A required `dict`, list of models or union of models on `POST`, `PUT`, `PATCH` or `DELETE` is read from the body, in handlers and dependencies. A request that sends it in the query string still has it read from there.
- A wrapped `response_model`, such as `list[User]`, takes longer than before, because every item is now filtered.
- Server-sent events send pydantic and dataclass data as JSON.

### v1.2.2

Helpers for your sign-in route, and faster routing for apps with many routes. See [Sign-in security](https://pycheemaapi.devconsole.org/docs/login-security/).

- **Password hashing:** `hash_password()`, `verify_password()` and `needs_rehash()` use scrypt from the standard library, with `ahash_password()` and `averify_password()` for async handlers. `verify_password(password, None)` does the same work for an unknown user, so a missing account isn't faster to refuse.
- **New session on sign-in:** `request.rotate_session()` gives a new session id and keeps the data, so a session id planted before sign-in stops working when you use a server-side session backend (session fixation).
- **Login guard:** `LoginGuard` answers 429 with `Retry-After` after repeated failed sign-ins, counted per username and address, per address and per username, and records `auth.login.*` and `auth.lockout` audit events. With `features=app.features`, both parts are off until you turn on `auth.lockout` and `auth.login_audit`.
- **How tries are counted:** call `guard.check()` once before you check the password, then `guard.success()` or `guard.failure()`. `check()` counts the try right away, so requests sent in parallel can't get past the limit. A try that reports neither, for example because your handler raised in between, still counts toward the limit until the window ends (15 minutes by default).
- **Faster routing:** the trailing-slash check no longer reads the whole route list on every request, so request time no longer grows with the number of routes. Responses and redirects are unchanged.

#### Upgrading from 1.2.1

There are no breaking changes. The sign-in helpers do nothing until your code calls them.

### v1.2.1

A security check for production, new security helpers, guards for apps that call a language model, tools from other MCP servers with presets for Databricks Genie and Snowflake Cortex, and fixes to the MCP endpoint from 1.2.0. See [Production mode](https://pycheemaapi.devconsole.org/docs/production/) and [Agent tools (MCP)](https://pycheemaapi.devconsole.org/docs/mcp/).

Production mode is on when `CHEEMA_ENV` is `production` or `prod`, an active profile is `prod` or `production`, or you pass `Cheema(production=True)`. Attackers now use AI tools to find weak settings within hours of an app going live, and the check shows you those settings first. By default it only logs warnings, so nothing about how your app answers changes:

- **Startup check:** warns, with the fix, about a session or JWT secret that is short or well known, CORS open to every website, `/docs` and `/openapi.json` without `docs_auth`, an MCP endpoint without `auth` or with `fixed_token_auth`, `CHEEMA_DEBUG` and `cheema dev`, a missing host list, no rate limit, a session cookie without `https_only`, debug logging and public actuator details.
- **Opt-in protections:** `SecurityPolicy(startup_check="refuse")` stops the app instead of warning; `deny_by_default=True` reports every route without an auth check, and with `startup_check="refuse"` stops the app for it (`jwt_auth`, `api_key_auth`, `require_roles`, app or router dependencies, or your own marked `@auth_check`) unless you mark it `@public`; `headers=True` adds the new `SecurityHeadersMiddleware` (nosniff, frame and referrer policies, a strict CSP on JSON, HSTS on HTTPS, `no-store` on signed-in replies); `allowed_hosts=[...]` or `CHEEMA_ALLOWED_HOSTS` adds `TrustedHostMiddleware`. `SecurityPolicy.strict()` turns on the first three together.
- **Checks you can run:** `cheema security main:app` (with `--strict` for routes without auth) and `app.security_report()` show the findings in any environment, and `cheema run --production` turns the mode on. `rate_limit_key` gives `RateLimitMiddleware` one bucket per signed-in user or per address.
- **Safe outbound requests:** `cheema.outbound.fetch()` and `afetch()` fetch a URL a user or agent gave you while refusing private, loopback and cloud metadata addresses, checked after DNS (and connected to the checked address) and on every redirect, so they stop server-side request forgery.
- **Secrets kept out of logs:** `Cheema(redact_secrets=True)` hides tokens, keys, passwords and card numbers in log lines and `HTTPError` replies, through `cheema.logs.RedactingFilter`.
- **Webhooks:** `cheema.webhooks.verify_webhook(secret, scheme=...)` checks Stripe, GitHub, Slack, Standard Webhooks and plain HMAC signatures in constant time, refuses old timestamps and replayed deliveries (409), and takes several secrets while you rotate.
- **Uploads:** `cheema.uploads.check_upload()` finds a file's real type from its bytes (a script named `photo.jpg` is caught), enforces size limits, and refuses zip bombs and archive paths that leave their folder; `safe_filename()` cleans names.
- **Tamper-evident audit log:** `AuditLog(chain=True)` (or `chain_key=` for HMAC) chains each event to the one before it, and `audit.verify()` or `verify_audit_chain()` shows an edited, removed or reordered event.
- **Language model guards:** `cheema.llm` wraps user and fetched text with `untrusted()` (with `UNTRUSTED_NOTICE` for the system prompt) and checks model output with `check_sql()` (one read-only SELECT on tables you allow), `safe_argv()` (a command without shell syntax, from programs you allow), `check_url()` (no private addresses or other hosts), `safe_html()` and `redact_secrets()`.

And for MCP:

- **Pinned remote tools:** each tool from `add_remote()`, `add_databricks_genie()` and `add_snowflake_cortex()` is fingerprinted when first listed, and a tool whose name, description or schema changes is refused until you `approve()` it, so a server can't slip new instructions to the agent later (tool poisoning). `pins=` takes approved fingerprints from a file you commit, and `include=` and `exclude=` are the allow list. Pinning is on by default because these methods are new in 1.2.1; `pin=False` turns it off.
- **Databricks Genie:** `mcp.add_databricks_genie(space_id, host=..., token=...)` offers a Genie space's tools from Databricks' managed MCP server, as read-only `genie_*` tools. `connection=` reuses a `DatabricksSQLDatabase`'s host and token.
- **Snowflake Cortex:** `mcp.add_snowflake_cortex(database, schema, server, account=..., token=...)` offers the tools of a Snowflake-managed MCP server, such as Cortex Analyst and Cortex Search, as `cortex_*` tools. `connection=` reuses a `SnowflakeDatabase`'s account, and `token_type="PROGRAMMATIC_ACCESS_TOKEN"` sends Snowflake's header for those tokens.
- **Any MCP server:** `mcp.add_remote(url, prefix=..., token=...)` does the same for any server over Streamable HTTP. Tools are listed when an agent first asks, offered under a prefix, and called through the app's own sign-in, audit log, timeouts and reply cap. A tool that isn't marked read-only needs `read_only=[...]` from you or `allow_writes=True`. `token=` can be a function of the request, for per-user tokens, and each token gets its own session.
- **Fix:** when the actuator refused an ops tool for lack of its own header, agents were told their MCP token was invalid. They now get a tool error that names `forward_headers`.
- **Fix:** `CSRFMiddleware` blocked `@mcp.tool()` functions unless their internal paths were listed. The endpoint's own tool calls now pass the CSRF check; `/mcp` itself still goes in `exempt_paths`.
- **Fix:** the app's `request_timeout` (10 seconds by default) cut the MCP endpoint short even though `add_mcp(timeout=30)` allows 30 seconds per call. The endpoint now gets its slowest tool's timeout plus 5 seconds; other routes keep `request_timeout`.

#### Upgrading from 1.2.0

There are no breaking changes. An app that runs with `CHEEMA_ENV=production` or a `prod` profile now logs warnings at startup for the settings above (on the `cheema.events` logger, quiet until you set up logging); its routes, responses and startup are otherwise the same. Refusing to start, auth on every route, security headers and the host check happen only when you opt in with `SecurityPolicy(...)`, `SecurityPolicy.strict()` or `CHEEMA_ALLOWED_HOSTS`. Log redaction, audit chaining, outbound checks, webhook checks and upload checks run only where you turn them on or call them.

For MCP: an ops tool that the actuator refuses now returns a tool error instead of a 401 challenge from the MCP endpoint, and `/mcp` requests may now run past `request_timeout`, up to the MCP `timeout` plus 5 seconds.

### v1.2.0

Agent tools: an app can now serve chosen routes, functions, data and ops info to Claude and other AI agents over the Model Context Protocol (MCP). It is off until you call `app.add_mcp()`, needs no extra packages, and every tool call runs through your app as an ordinary request, so your auth, scopes, roles, validation, middleware, rate limits and audit log all apply. See [Agent tools (MCP)](https://pycheemaapi.devconsole.org/docs/mcp/).

- **Routes as tools:** `app.add_mcp("/mcp")` plus `@mcp.expose()` on a route, or `include=[...]`, `include_tags=[...]` and `include_paths=["/reports/*"]`, with `exclude=[...]` to keep routes out. Names, descriptions and input and output schemas come from the route and its docstring. Only GET and HEAD routes can be tools unless you pass `allow_writes=True` and mark the write route with `@mcp.expose()`.
- **Signing in:** `auth=` makes the endpoint itself need a token. It serves OAuth protected resource metadata, answers 401 and 403 with `WWW-Authenticate` challenges and checks a JWT's audience. Routes still run their own auth. `fixed_token_auth()` is there for tests and local work.
- **Tools, resources and prompts:** `@mcp.tool()` for functions that aren't routes, `@mcp.resource("orders://recent")` and `@mcp.expose_resource()` for read-only data (with row caps and CSV), and `@mcp.prompt()` for ready-made prompts.
- **Ops, jobs and commands:** `mcp.add_ops(actuator)` offers health, info, metrics, circuit breakers and more as read-only tools under the actuator's own auth. `mcp.add_jobs()` lists scheduled jobs and job queues, with `allow_run=True` to run a job now. `mcp.add_commands([...])` offers `@app.command()` functions.
- **Local agents and checks:** `cheema mcp main:app` serves the endpoint over stdio for agents that start a local command, and `cheema mcp main:app --check` lists the tools and warns about likely problems, such as more than 40 tools or write tools with no `auth=`.
- **Testing:** `cheema.testing.MCPTestClient` calls tools, resources and prompts in tests the way an agent does.
- **Safety defaults:** nothing is exposed until you choose it, replies are capped at 256 KB, calls stop after 30 seconds, requests from browser origins you haven't listed are refused, and each tool call is recorded as an `mcp.tool_call` audit event when an audit log is on.

The endpoint speaks MCP 2026-07-28 and the older `initialize` handshake (2025-03-26 to 2025-11-25).

#### Upgrading from 1.1.1

Nothing changes unless you call `app.add_mcp()`. There are no breaking changes, and the two known WebSocket issues below are still open.

### v1.1.1

A security release. A review of 1.1.0 found 13 problems, three of them serious, and all are fixed. Upgrade if you serve static files, use `ResponseCacheMiddleware`, or use `CORSMiddleware` with credentials.

Serious:

- **Static files:** a path like `/../web.env` could read a file or folder next to the static folder whose name starts the same way, such as a `.env` file. Only files inside the folder are served now.
- **Response cache:** a page for a signed-in user could be cached and shown to the next visitor. Requests that carry a cookie or an `Authorization` header, and responses marked `Cache-Control: private`, are no longer cached.
- **CORS:** with `allow_credentials=True`, any website could read a signed-in user's data, and `allow_origin_regex` was ignored when `allow_origins=[]`. Credentials with `"*"` now stop the app at startup, and the regex works with an empty list.

Medium:

- **Sessions:** a copied session cookie stayed valid forever, even after `max_age`. Cookies now carry the time they were made and stop working after `max_age`.
- **Client IP behind a proxy:** `ProxyHeadersMiddleware` took the first `X-Forwarded-For` address, which a client can fake to get around rate limits. It now takes the nearest address that isn't a trusted proxy.
- **JWT key sets:** `jwt_auth(jwks_url=...)` downloaded the key set on every request and blocked the server while it did. The keys are now cached per dependency and fetched off the event loop, and only `http(s)` URLs are accepted.
- **Rate limiter memory:** `RateLimitMiddleware` kept every client it had ever seen. It now drops old windows and keeps at most `max_keys` (100,000 by default).

Low:

- **Non-ASCII tokens:** a session cookie or CSRF token with non-ASCII characters caused a 500. The cookie is now ignored, and the CSRF token gets a 403.
- **HTTPS redirect:** `HTTPSRedirectMiddleware` redirected to whatever `Host` header it got. A malformed `Host` now gets a 400, and `allowed_hosts=[...]` limits where it redirects.
- **JWTs with no expiry:** tokens without an `exp` claim were accepted forever. They now get a 401.
- **CSV exports:** text cells that start with `=`, `+`, `-` or `@` could run as formulas when opened in a spreadsheet. They are now escaped by default.
- **Actuator env page:** values for names like `GITHUB_PAT` or `STRIPE_SK`, and values in well-known token formats, showed in plain text. They are now masked.
- **Docs pages:** `/docs` and `/redoc` loaded the newest Swagger UI 5.x and ReDoc 2.x from the CDN with no integrity check. They now load Swagger UI 5.36.0 and ReDoc 2.5.4 with integrity hashes.

#### Upgrading from 1.1.0

| Case | 1.1.0 | 1.1.1 | What you may need to change |
|---|---|---|---|
| `CORSMiddleware(allow_credentials=True)` with `allow_origins` left out or `["*"]` | any origin could read responses | the app stops at startup with a `ValueError` | List your origins, or use `allow_origin_regex` |
| `SessionMiddleware` cookies made by 1.1.0 | valid forever | not accepted | Nothing; users sign in again once |
| A JWT with no `exp` claim | accepted | 401 | Add an expiry when you issue tokens, or pass `require_exp=False` to `jwt_auth`, `websocket_jwt_auth` or the OAuth2 helpers |
| `CSVResponse` and `table_response()` with text cells starting with `=`, `+`, `-` or `@` | written as they are | written with a `'` in front | Pass `escape_formulas=False` where the file must keep cells exactly as they are |
| `HTTPSRedirectMiddleware` with a malformed `Host` header | redirected | 400 | Nothing; pass `allowed_hosts=[...]` to limit redirects to your own hosts |
| `ResponseCacheMiddleware` with requests that carry a cookie | cached | not cached | Nothing |
| The docs pages | newest Swagger UI 5.x and ReDoc 2.x | Swagger UI 5.36.0 and ReDoc 2.5.4 | Nothing; use `enable_docs_self_host()` to serve your own copies |

### v1.1.0

New features, all optional and all on the standard library unless an extra is named:

- **Logs and caching:** JSON logs with `Cheema(log_format="json")`, request and trace IDs on every line, an access log, presets for Datadog, New Relic, Graylog, CloudWatch, Google Cloud and Azure Monitor, per-route caching with `@app.get(..., cache=60)`, and `@cached` for any async function. See [Logging and caching](https://pycheemaapi.devconsole.org/docs/logging-and-caching/).
- **Databases:** `app.add_database(...)` and `use_database()`, with a built-in `SQLiteDatabase` and extras for Postgres, MySQL, SQL Server, Oracle, Redis, MongoDB, DuckDB, Databricks SQL, Snowflake, BigQuery, DynamoDB, Cosmos DB and Firestore. Async SQLAlchemy URLs work with `register_sqlalchemy()`. See [Databases](https://pycheemaapi.devconsole.org/docs/databases/).
- **Versioned SQL migrations:** numbered `V001__name.sql` files, undo files and Python steps, run with `cheema migrate up|down|status|validate|repair` or at startup. See [Migrations](https://pycheemaapi.devconsole.org/docs/migrations/).
- **Events across workers:** `@app.on(...)` and `app.emit(...)`, `Broadcast` channels on Redis or Postgres, durable job queues with `cheema worker`, CloudEvents, and brokers for RabbitMQ, SQS, SNS and Azure Service Bus. See [Events](https://pycheemaapi.devconsole.org/docs/events/).
- **Data and dashboards:** streaming CSV, NDJSON and JSON arrays, DataFrames and query results returned straight from handlers, a login gate for mounted apps and `mount_streamlit()`. See [Data and dashboards](https://pycheemaapi.devconsole.org/docs/data-and-dashboards/).
- **Ops endpoints:** `app.add_actuator()` with health, info, metrics, Prometheus, log levels, env, thread dump, routes, startup timing, scheduled tasks, circuit breakers, feature flags, audit events and migrations, plus a small admin dashboard. See [Actuator](https://pycheemaapi.devconsole.org/docs/actuator/).
- **Config files and profiles:** `app.toml` and `app-<profile>.toml`, `.env` files, `APP_*` overrides and typed settings checked at startup. See [Configuration](https://pycheemaapi.devconsole.org/docs/configuration/).
- **Scheduled jobs:** `@app.every(minutes=5)` and `@app.cron("0 2 * * *")`, run once across workers with a SQLite or Redis lock. See [Scheduled jobs](https://pycheemaapi.devconsole.org/docs/scheduling/).
- **Retry, timeout, circuit breaker and concurrency limits:** `@retry`, `@timeout`, `CircuitBreaker` and `@bulkhead`, and `HTTPError(..., headers=...)`. See [Resilience](https://pycheemaapi.devconsole.org/docs/resilience/).
- **Startup and commands:** a startup banner, `@app.after_startup` hooks and your own `cheema cmd` commands. See [Startup and commands](https://pycheemaapi.devconsole.org/docs/startup-and-commands/).
- **Feature flags:** `app.features` and `require_feature()`, with stable percentage rollouts. See [Feature flags](https://pycheemaapi.devconsole.org/docs/feature-flags/).
- **Role checks, audit events and translations:** `require_roles()`, `require_scopes()`, `app.audit(...)` and `app.add_translations("locales")`. See [Access control](https://pycheemaapi.devconsole.org/docs/access-control/), [Audit events](https://pycheemaapi.devconsole.org/docs/audit/) and [Translations](https://pycheemaapi.devconsole.org/docs/translations/).

Fixes:

- Job handlers that take `payload` with `job` or `queue` were called with arguments they didn't accept and then a second time, and a `TypeError` raised inside a handler also made it run twice. Each handler now runs once with the arguments it asks for.
- `SessionMiddleware` now loads the session for WebSocket connections (read-only), as `WebSocket.session`.
- A pandas or polars DataFrame, pyarrow table, DuckDB relation or DB-API cursor returned from a handler now streams as a JSON array, instead of coming back as `{"ok": true, "result": "<DataFrame ...>"}`.
- `TestClient` includes the app's startup error in `RuntimeError("lifespan startup failed: ...")`.
- `RequestIDMiddleware` reuses the request ID that `LoggingMiddleware` set, so both report the same ID.

#### Upgrading from 1.0.6

Apps that use none of the new features behave as before, apart from the cases below:

| Case | Before | 1.1.0 | What you may need to change |
|---|---|---|---|
| A job handler that takes `payload` with `job` or `queue`, or raises `TypeError` | could be called twice | is called once | Nothing, unless you relied on the second call |
| A WebSocket route behind `SessionMiddleware` | no session | `websocket.session` is there, read-only | Nothing |
| A handler returns a DataFrame, pyarrow table, DuckDB relation or DB-API cursor | `{"ok": true, "result": "<...>"}` | the rows, streamed as a JSON array (CSV or NDJSON when `Accept` asks) | Update clients that parsed the old shape |
| An unhandled exception | logged by the server only | also logged on the `cheema.error` logger with its traceback | Nothing; filter `cheema.error` if you log errors yourself |
| `Cheema(log_format=...)` under uvicorn or `cheema run` | uvicorn wrote the only access line | Cheema writes one too | Start uvicorn or `cheema run` with `--no-access-log`, or set the `uvicorn.access` logger to `WARNING`, to keep one line per request |
| `RequestIDMiddleware` together with `LoggingMiddleware` | two different IDs | one shared ID | Nothing |
| Async SQLAlchemy URLs in `register_sqlalchemy()` | failed | `AsyncSession`s with `expire_on_commit=False` | Nothing |
| Readiness probe while the app shuts down | ready until the server stopped | refuses traffic as soon as shutdown begins | Nothing; load balancers stop sending sooner |
| `HTTPError` subclasses with their own `headers` attribute | ignored | sent with the error response | Rename the attribute if it wasn't meant for clients |

### v1.0.6

Fixes:

- A `response_model` with `datetime`, `date`, `time` or `UUID` fields now accepts those objects, so a handler can return `datetime.now()` instead of an ISO string. A `datetime` at exactly midnight is accepted for a `date` field, as in Pydantic; any other time is a validation error. Strings are parsed as before.
- The OpenAPI document lists the query, path, header, cookie and form parameters of dependencies: functions, classes used with `Depends()`, nested dependencies and `dependencies=[...]` on the app, routers and routes. A parameter used by more than one dependency is listed once.
- OpenAPI paths no longer include path converters: `/items/{item_id:int}` is documented as `/items/{item_id}`. Routing still applies the converter, and an unannotated path parameter takes its type from it (`int`, `float`, `uuid`).
- OpenAPI no longer lists `response: Response` as a query parameter, or a body model parameter as a query parameter as well as the request body.
- `Query()`, `Header()`, `Cookie()`, `Form()` and `Body()` parameters without a default are documented as required, matching what the app enforces.
- The PyPI page links to the documentation site as its Homepage.

#### Upgrading from 1.0.5

Nothing changes at runtime except that response models accept date, time and UUID objects. Generated clients and tests that compare the OpenAPI document may notice the changes:

| Case | Before | 1.0.6 | What you may need to change |
|---|---|---|---|
| Path with a converter, such as `/items/{item_id:int}` | OpenAPI path key `/items/{item_id:int}` | `/items/{item_id}` | Update snapshots or clients that used the old key |
| Route with dependencies that read query, header, cookie or form values | those parameters were missing | they are listed | Regenerate clients to get the new parameters |
| `Query()`/`Header()`/`Body()`... without a default | documented as optional | documented as required | Nothing; requests without them already returned `422` |

### v1.0.5

Annotated parameters and a routing fix:

- `Annotated` parameters and dependencies: `item_id: Annotated[int, Path(ge=1)]`, `q: Annotated[str | None, Query(max_length=50)] = None`, and reusable aliases such as `CurrentUser = Annotated[User, Depends(get_user)]` (also accepted in `dependencies=[...]`). `Annotated[Pager, Depends()]` uses the class itself.
- `Cheema(lifespan=...)`: an `@asynccontextmanager` (or a generator) run at startup and shutdown. It may yield a dict that becomes `app.state` values. `on_event()` and `add_state_resource()` keep working; the order is state resources, lifespan, startup handlers, mounted apps.
- `Path()` marker, and `gt`/`ge`/`lt`/`le`/`min_length`/`max_length`/`pattern` on `Query`, `Path`, `Header`, `Cookie`, `Form` and `Host`. They return `422` when broken and show in the OpenAPI schema. Routes without constraints are as fast as before.
- `response: Response` parameters (in handlers and dependencies) to set headers, cookies (`set_cookie`, `delete_cookie`) and the status code. `Response.status_code` is an alias of `status`.
- `from cheema import status`: `status.HTTP_201_CREATED`, `status.WS_1008_POLICY_VIOLATION` and the rest.
- `py.typed` ships with the package, and `get`/`post`/`patch`/`head`/`options`/... list their route options for type checkers and editors.
- App metadata in `Cheema(...)`: `description`, `summary`, `terms_of_service`, `contact`, `license_info`, `openapi_tags`, `servers`. `app.openapi()` is public, and `app.openapi_schema` overrides the served document.
- `cheema openapi main:app > openapi.json` and `cheema --version`.

Fixes:

- Mounted apps: Cheema apps and Starlette-based apps (such as NiceGUI) mounted with `app.mount()` now get startup and shutdown, and Starlette-based apps get the full path plus `root_path`, so their links, assets and `url_for` work. Options: `mount(..., lifespan=None, full_path=None)`.
- `OpenTelemetryTracingHook` continues the caller's trace from the incoming `traceparent` header (server span), instead of starting a new trace for every request.
- `MemoryCache` evicts the least recently used entry, removes expired entries without scanning the whole cache, runs a `get_or_set` factory only once per key under concurrent requests, and has `sweep()`, `sweep_interval=` and `stats()`.
- The SQLAlchemy session dependency commits, rolls back and closes in a worker thread instead of blocking the event loop, rolls back (and no longer commits) when the handler raises, and always closes the session even if the commit fails.
- `list[str] | None` (`Optional[list[...]]`) query, header and form parameters now collect every value instead of only the first.
- After a failed startup the app returns from the lifespan scope, as the ASGI spec asks.

#### Upgrading from 1.0.4 or earlier

Nothing changes for apps that don't use the features below.

| Case | Before | 1.0.5 | What you may need to change |
|---|---|---|---|
| A Cheema or Starlette-based app mounted with `app.mount()` / `mount_host()` | its startup and shutdown never ran | they run with the parent's | Remove any code that started the mounted app by hand, or pass `lifespan=False` |
| A Starlette-based app mounted with `app.mount()` | `scope["path"]` had the prefix removed | `scope["path"]` keeps the prefix and `root_path` names it, as Starlette expects | Pass `full_path=False` to keep the old paths |
| `MemoryCache` (or `ResponseCacheMiddleware`) is full | evicted the entry closest to expiring | evicts expired entries, then the least recently used | Nothing, unless you relied on the old order |
| SQLAlchemy session dependency with `commit_on_exit=True`, handler raises | committed, then closed | rolls back, then closes | Nothing; commit explicitly if you meant to keep the writes |
| `q: list[str] \| None = Query(default=None)` | got only the first value, as a string | gets a list of every value | Remove code that worked around it |

### v1.0.4
- Fix: `from __future__ import annotations` (and quoted annotations) now works in modules that define routes, dependencies or request models. Before, body models returned `422`, and `int`/`bool`/`float` query and dependency parameters arrived as strings.
- Fix: self-referencing models (`children: list["Node"]`) are validated and appear in OpenAPI as a `$ref`.
- A route parameter whose annotation cannot be resolved (for example imported only under `TYPE_CHECKING`) now emits a `UserWarning`.
- Fix: `websocket_jwt_auth` returned `500` for some malformed tokens; it now returns `401`, like `jwt_auth`.
- Python 3.15 is supported and tested in CI.

#### Upgrading from 1.0.3 or earlier

If none of your annotations are strings, you don't need to change anything.

Check your code if a module uses `from __future__ import annotations`, or has quoted annotations such as `list["Line"]`. Earlier releases silently skipped conversion and validation for these; 1.0.4 applies them.

| Case | Before | 1.0.4 | What you may need to change |
|---|---|---|---|
| `n: int` query or dependency parameter (future import) | `str` | `int` | Remove string handling such as `n.isdigit()` |
| `date`, `datetime` or `UUID` field in a model used with `Body()` (future import) | `str` | parsed object | Remove manual parsing |
| Invalid data sent to a `Body()` model (future import) | accepted | `422` | Fix the client, or relax the model |
| Invalid data returned for a `response_model` defined with string annotations | accepted | `422` | Fix what the handler returns |
| Invalid data in a quoted forward reference such as `list["Line"]` (with or without the future import) | accepted | `422` | Fix the client, or relax the model |

For example, manual parsing of a date field now fails because the value is already a `date`:

```python
from __future__ import annotations

from datetime import date

from cheema import Body, Cheema, Model

app = Cheema()


class Booking(Model):
    day: date


@app.post("/bookings")
def book(body: Booking = Body()):
    # Before 1.0.4: body["day"] was a str, so this was needed:
    #     day = date.fromisoformat(body["day"])
    # 1.0.4: the value is already a date (and body.day works too).
    day = body["day"]
    return {"year": day.year}
```

If you removed `from __future__ import annotations` to work around this bug, you can add it back once you are on 1.0.4.

### v1.0.3
- `cheema dev main:app` / `cheema run main:app` (also `python -m cheema`): serve with uvicorn, with a stdlib-only reloader that polls for file changes and restarts the server. Install uvicorn with `pip install "py-cheema-api[server]"`.
- `url_for()`: `app.url_path_for(name, **params)`, `request.url_for(...)` (absolute URL) and `request.url_path_for(...)`, plus `mount_static(..., name=)`, `mount(..., name=)` (`"mount:route"`) and `include_router(..., name_prefix=)`. Raises `NoMatchFound`.
- `Jinja2Templates` (optional `[templates]` extra): `templates.TemplateResponse(request, "page.html", {...})`, with `url_for` available inside templates.
- Problem details: `Cheema(problem_details=True)` (or `CHEEMA_PROBLEM_DETAILS=true` with `Cheema.from_env()`) returns RFC 9457 `application/problem+json` errors; off by default. `ProblemDetailsResponse` and `HTTPError(..., problem_type=...)` for custom problems.
- API versioning: `app.include_version("v1", router, deprecated=date(...), sunset=date(...), link="...")` serves `/v1` and `/v2` side by side, namespaces route names and operation ids per version, and adds `Deprecation`, `Sunset` and `Link` headers to deprecated versions.
- Fix: a handler function registered on two paths (for example shared by `/v1` and `/v2`) now serves both instead of 404ing on the first one.

### v1.0.1
Parameter and testing fixes:
- `HTTPException` alias for `HTTPError`
- `default=` support on all parameter markers (`Query`, `Header`, `Cookie`, `Form`, `File`, `Host`, `Body`)
- Pydantic `BaseModel` responses now serialize cleanly instead of being wrapped in an envelope
- Native `Model` validated data supports attribute access (`item.name`) alongside existing dict access (`item["name"]`)
- `TestClient`/`AsyncTestClient` accept `json=` and parse query strings embedded directly in the path
- `py_cheema_api` import alias, matching the PyPI distribution name

New primitives:
- `MemoryCache`: a pluggable in-process cache with per-entry TTL, usable directly by app code and shareable with `ResponseCacheMiddleware(cache=...)` so both can read/write the same store
- `app.add_status_route()`: a built-in ops status endpoint reporting the route table, middleware stack, app title/version, uptime, and inflight-request count, with an optional `auth` gate and an `extra` hook for custom stats (e.g. queue depth, connection counts)
- `response_class=` on `route()`/`get()`/`post()`/etc. (both `Cheema` and `APIRouter`): wraps a plain return value in the given `Response` subclass, e.g. `@app.get("/page", response_class=HTMLResponse)` returning a bare string. An explicit `Response` return still takes precedence.
- `mount_static(prefix, directory, spa_fallback=True, index_file="index.html")`: serves the mount's `index.html` for any unmatched path with no file extension (client-side routes), so a React/Vue/Angular build's own router can take over on refresh/direct navigation, while a genuinely missing asset (has a file extension, e.g. `/assets/app.js`) still 404s correctly. Off by default; existing `mount_static()` calls are unaffected.

### v1.0.0
Initial stable release under the `py-cheema-api` name (renamed from TurboAPI/`py-turbo-api`).

## Stability
- Compatibility policy: `API_COMPATIBILITY.md`
- Current status: v1.5.3

## Install

### From PyPI
```bash
pip install py-cheema-api
```

### Optional extras
```bash
pip install "py-cheema-api[server]"     # uvicorn, for `cheema dev` / `cheema run`
pip install "py-cheema-api[templates]"  # Jinja2, for Jinja2Templates
pip install "py-cheema-api[postgres]"   # asyncpg, for PostgresDatabase
pip install "py-cheema-api[redis]"      # redis-py, for RedisDatabase
pip install "py-cheema-api[mongodb]"    # PyMongo, for MongoDatabase
pip install "py-cheema-api[mysql]"      # PyMySQL, for MySQLDatabase (MySQL and MariaDB)
pip install "py-cheema-api[mssql]"      # pyodbc, for SQLServerDatabase
pip install "py-cheema-api[oracle]"     # python-oracledb, for OracleDatabase
pip install "py-cheema-api[duckdb]"     # DuckDB, for DuckDBDatabase
pip install "py-cheema-api[databricks]" # databricks-sql-connector, for DatabricksSQLDatabase
pip install "py-cheema-api[snowflake]"  # snowflake-connector-python, for SnowflakeDatabase
pip install "py-cheema-api[bigquery]"   # google-cloud-bigquery, for BigQueryDatabase
pip install "py-cheema-api[dynamodb]"   # aioboto3, for DynamoDBDatabase
pip install "py-cheema-api[cosmos]"     # azure-cosmos, for CosmosDatabase
pip install "py-cheema-api[firestore]"  # google-cloud-firestore, for FirestoreDatabase
pip install "py-cheema-api[rabbitmq]"   # aio-pika, for RabbitMQBroker
pip install "py-cheema-api[sqs]"        # aioboto3, for SQSBroker
pip install "py-cheema-api[sns]"        # aioboto3, for SNSBroker
pip install "py-cheema-api[servicebus]" # azure-servicebus, for AzureServiceBusBroker
pip install "py-cheema-api[streamlit]"  # Streamlit, for mount_streamlit()
```

### Optional: Pydantic v2 compatibility
```bash
pip install "py-cheema-api[pydantic]"
```

PyPI: https://pypi.org/project/py-cheema-api/

## Run example
```bash
pip install "py-cheema-api[server]"
cheema dev app:app
```

`cheema run app:app` uses production defaults (0.0.0.0, no reload); `uvicorn app:app --reload` still works too.

Open:
- http://127.0.0.1:8000/docs
- http://127.0.0.1:8000/openapi.json

Complete sample apps, with tests, are in the [py-cheema-api-sample](https://github.com/pareshpanat/py-cheema-api-sample) repository.

## Documentation

Full documentation: https://pycheemaapi.devconsole.org/

- [Complete API reference](https://pycheemaapi.devconsole.org/docs/api-reference/)
- [Tutorial](https://pycheemaapi.devconsole.org/docs/tutorial/)
- [Advanced](https://pycheemaapi.devconsole.org/docs/advanced/)
- [Deployment](https://pycheemaapi.devconsole.org/docs/deployment/)
- [Logging and caching](https://pycheemaapi.devconsole.org/docs/logging-and-caching/)
- [Databases](https://pycheemaapi.devconsole.org/docs/databases/)
- [Events across workers](https://pycheemaapi.devconsole.org/docs/events/)
- [Actuator ops endpoints](https://pycheemaapi.devconsole.org/docs/actuator/)
- [Profiles and config files](https://pycheemaapi.devconsole.org/docs/configuration/)
- [Scheduled jobs](https://pycheemaapi.devconsole.org/docs/scheduling/)
- [Retry, timeout and circuit breaker](https://pycheemaapi.devconsole.org/docs/resilience/)
- [Feature flags](https://pycheemaapi.devconsole.org/docs/feature-flags/)
- [Startup banner, hooks and commands](https://pycheemaapi.devconsole.org/docs/startup-and-commands/)
- [Role and scope checks](https://pycheemaapi.devconsole.org/docs/access-control/)
- [Audit events](https://pycheemaapi.devconsole.org/docs/audit/)
- [Translations](https://pycheemaapi.devconsole.org/docs/translations/)
- [Versioned SQL migrations](https://pycheemaapi.devconsole.org/docs/migrations/)
- [Data and dashboards](https://pycheemaapi.devconsole.org/docs/data-and-dashboards/)
- [Agent tools (MCP)](https://pycheemaapi.devconsole.org/docs/mcp/)
- [Production mode and security helpers](https://pycheemaapi.devconsole.org/docs/production/)
- [Security recipes](https://pycheemaapi.devconsole.org/docs/security-recipes/)
- [Sign-in security](https://pycheemaapi.devconsole.org/docs/login-security/)
- [Why py-cheema-api + benchmark method](https://pycheemaapi.devconsole.org/docs/why-py-cheema-api/)
- Benchmark methodology: `BENCHMARKS.md`

## Benchmarks
The method and the published results are in `BENCHMARKS.md`. To run the regression gate:

```bash
python benchmarks/bench_runtime.py --baseline benchmarks/baseline.json --tolerance 1.20 --gate
```

## License
Apache-2.0 (see LICENSE).
