# py-cheema-api API Reference

This document covers the full public API exported by `from cheema import *` in `py-cheema-api`.

In a signature, arguments after `*` are passed by name.

## Package Exports

The package exports these symbols:

- App and router: `Cheema`, `APIRouter`, `CheemaSettings`
- Request and WebSocket: `Request`, `WebSocket`, `UploadFile`, `ConnectionManager`, `normalize_ws_close_code`, `ws_close_reason`
- Responses: `Response`, `JSONResponse`, `TextResponse`, `HTMLResponse`, `RedirectResponse`, `StreamingResponse`, `EventSourceResponse`, `SSEEvent`, `encode_sse_event`, `negotiate_content_type`, `NegotiatedResponse`, `build_cache_control`, `with_cache_headers`, `FileResponse`, `BackgroundTask`, `BackgroundTasks`, `register_json_encoder`
- Rows and tables: `CSVResponse`, `NDJSONResponse`, `JSONArrayResponse`, `table_response`, `is_table`, `iter_rows`
- Errors: `HTTPError`, `HTTPException`, `NoMatchFound`, `ProblemDetailsResponse`
- Templates (optional extra): `Jinja2Templates`
- Dependencies and params: `Depends`, `Security`, `ClassDepends`, `DependencyGroup`, `dependency_group`, `Query`, `Path`, `Header`, `Cookie`, `Form`, `File`, `Host`, `Body`
- HTTP and WebSocket status codes: the `status` module (`status.HTTP_201_CREATED`, `status.WS_1008_POLICY_VIOLATION`, ...)
- Lifespan helpers: `app_state_dependency`, `get_app_state`
- Validation models: `Model`, `field`, `field_validator`, `model_validator`, `type_validator`
- Security helpers: `api_key_auth`, `api_key_query`, `api_key_cookie`, `basic_auth`, `HTTPBasicCredentials`, `OAuth2PasswordRequestForm`, `bearer_auth`, `jwt_auth`, `oauth2_bearer`, `oauth2_authorization_code`, `oauth2_client_credentials`, `csrf_token`, `csrf_protect`, `JWKSCache`, `websocket_token_auth`, `websocket_jwt_auth`
- Sign-in helpers: `hash_password`, `verify_password`, `needs_rehash`, `ahash_password`, `averify_password`, `LoginGuard`, `MemoryAttemptStore`
- Production mode: `SecurityPolicy`, `SecurityFinding`, `InsecureSettingsError`, `public`, `auth_check`, `rate_limit_key`
- Mounted apps: `login_required`, `mount_streamlit`
- Middleware: `CORSMiddleware`, `GZipMiddleware`, `CompressionMiddleware`, `RateLimitMiddleware`, `ResponseCacheMiddleware`, `TrustedHostMiddleware`, `SecurityHeadersMiddleware`, `SessionMiddleware`, `CSRFMiddleware`, `HTTPSRedirectMiddleware`, `ProxyHeadersMiddleware`, `MemorySessionBackend`
- Logging: `configure_logging`, `JSONFormatter`, `LoggingMiddleware`, `TraceContext`, `get_trace_context`, `log_event`
- Databases: `Database`, `SQLiteDatabase`, `SQLiteConnection`, `PostgresDatabase`, `RedisDatabase`, `MongoDatabase`, `DBAPIDatabase`, `MySQLDatabase`, `SQLServerDatabase`, `OracleDatabase`, `DuckDBDatabase`, `DatabricksSQLDatabase`, `SnowflakeDatabase`, `BigQueryDatabase`, `DynamoDBDatabase`, `CosmosDatabase`, `FirestoreDatabase`, `use_database`
- Caching: `MemoryCache`, `CacheBackend`, `RouteCache`, `cached`, `make_etag`
- Observability: `RequestIDMiddleware`, `StructuredLoggingMiddleware`, `MetricsMiddleware`, `PrometheusMiddleware`, `TracingMiddleware`, `OpenTelemetryTracingHook`, `LogEvent`, `MetricEvent`, `get_request_id`, `set_request_id`
- Testing: `TestClient`, `AsyncTestClient`, `WebSocketTestSession`, `TestResponse`
- Jobs: `InMemoryJobQueue`, `RetryPolicy`, `JobRecord`, `CeleryQueueAdapter`, `RQQueueAdapter`, `RedisQueueAdapter`, `JobQueue`, `JobStore`, `MemoryJobStore`, `SQLiteJobStore`, `RedisJobStore`
- Events and broadcast: `EventBus`, `Event`, `Broadcast`, `BroadcastBackend`, `BroadcastMessage`, `MemoryBroadcast`, `RedisBroadcast`, `PostgresBroadcast`, `Subscriber`
- Message brokers: `Broker`, `BrokerMessage`, `RabbitMQBroker`, `SQSBroker`, `SNSBroker`, `AzureServiceBusBroker`
- CloudEvents: `CloudEvent`, `CloudEventResponse`, `read_cloud_event`
- Config files and profiles: `load_config`, `Config`, `ConfigError`, `load_dotenv`, `use_settings`
- Scheduled jobs: `Scheduler`, `ScheduledJob`, `Every`, `Cron`, `CronExpression`, `SchedulerLock`, `MemoryLock`, `SQLiteLock`, `RedisLock`
- Retry and circuit breaker: `retry`, `timeout`, `TimeLimitError`, `CircuitBreaker`, `CircuitOpenError`, `Bulkhead`, `BulkheadFullError`, `bulkhead`, `circuit_breakers`, `bulkheads`
- Feature flags: `FeatureFlags`, `Feature`, `require_feature`
- Commands: `CLICommand`
- Role and scope checks: `require_roles`, `require_scopes`, `roles_of`, `RoleHierarchy`, `current_principal`
- Audit events: `AuditLog`, `AuditEvent`, `MemoryAuditSink`, `LoggingAuditSink`, `JSONLinesAuditSink`, `SQLiteAuditSink`
- Translations: `Translations`, `Translator`, `use_translator`
- Migrations: `Migrations`, `Migration`, `MigrationError`
- Extensions: `CheemaExtension`, `ExtensionRegistry`, `register_extension_hook`, `run_extension_hooks`

## Usage Quickstart

```python
from cheema import Cheema, Model, field, Query, Depends, HTTPError

app = Cheema(title="Todo API", version="1.0.0")

class TodoIn(Model):
    title: str = field(min_len=1, max_len=200)

class TodoOut(Model):
    id: int
    title: str

def require_tenant(x_tenant: str = Query(alias="tenant")):
    if not x_tenant:
        raise HTTPError(400, "tenant is required")
    return x_tenant

@app.post("/todos", response_model=TodoOut, status_code=201)
async def create_todo(body: TodoIn, tenant=Depends(require_tenant)):
    return {"id": 1, "title": body.title}
```

## 1. App and Routing

### `Cheema`

Create the ASGI app and register routes, middleware, docs, and lifecycle handlers.

Constructor:

```python
Cheema(
    *,
    request_timeout=10.0,
    max_body_bytes=1_000_000,
    max_concurrency=200,
    title="py-cheema-api",
    version="0.1.0",
    multipart_max_fields=1000,
    multipart_max_file_size=10_000_000,
    multipart_spool_threshold=1_000_000,
    multipart_max_part_size=10_000_000,
    redirect_slashes=True,
    redirect_status_code=307,
    openapi_url="/openapi.json",
    docs_url="/docs",
    redoc_url="/redoc",
    swagger_js_url="https://unpkg.com/swagger-ui-dist@5.36.0/swagger-ui-bundle.js",
    swagger_css_url="https://unpkg.com/swagger-ui-dist@5.36.0/swagger-ui.css",
    redoc_js_url="https://unpkg.com/redoc@2.5.4/bundles/redoc.standalone.js",
    docs_auth=None,
    operation_id_strategy="function",
    operation_id_generator=None,
    shutdown_drain_timeout=10.0,
    dependencies=None,
    problem_details=False,
    lifespan=None,
    description=None,
    summary=None,
    terms_of_service=None,
    contact=None,
    license_info=None,
    openapi_tags=None,
    servers=None,
    log_format=None,
    log_level="INFO",
    access_log=None,
    cache=None,
    banner=None,
    production=None,
    security=None,
    redact_secrets=False,
    filter_response_containers=True,
    response_model_from_annotation=False,
    typed_params=False,
    dependency_cleanup=False,
    stop_streams_on_disconnect=None,
    abandoned_stream_timeout=300.0,
    resolve_later_response_models=True,
    validate_dependency_bodies=False,
    validate_annotated=False,
    self_healing_errors=False,
    reject_unknown_results=False,
    strict_json=False,
    method_not_allowed=False,
    require_content_type=False,
    openapi_version="3.0.3",
    default_response_class=None,
    utf8_filenames=False,
)
```

`production=True` turns production mode on (`False` turns it off; `None` reads `CHEEMA_ENV` and the active profiles). Production mode logs a warning at startup for each unsafe setting and changes nothing else unless `security=SecurityPolicy(...)` opts in to more. `app.production` says whether it is on and `app.security_report()` lists the findings. See [Production mode](production.md).

`lifespan` takes a function that receives the app and returns an async context manager (`@asynccontextmanager`), a sync context manager, or is an async or sync generator that yields once. Code before the `yield` runs at startup and code after it at shutdown. It may yield a dict; each key is set on `app.state` until shutdown:

```python
from contextlib import asynccontextmanager

@asynccontextmanager
async def lifespan(app):
    pool = await create_pool()
    yield {"pool": pool}      # request.app.state.pool
    await pool.close()

app = Cheema(lifespan=lifespan)
```

Startup order: `add_state_resource()` factories, then `lifespan`, then `on_event("startup")` handlers, then mounted apps. Shutdown runs in reverse. If a startup step fails, the steps already started are shut down and the server is told that startup failed. `on_event("shutdown")` handlers run too once the startup handlers have finished.

`description`, `summary`, `terms_of_service`, `contact`, `license_info`, `openapi_tags` and `servers` fill the OpenAPI document's `info`, `tags` and `servers`. OpenAPI 3.0.3 has no `info.summary`, so `summary` is published as `info.x-summary`.

`app.openapi()` returns the OpenAPI document (built once and cached). Set `app.openapi_schema` to serve a document of your own at `/openapi.json`.

`problem_details=True` switches error responses to RFC 9457 `application/problem+json` (see [Problem details](#problem-details)).

Main methods:

- Routing: `route`, `get`, `post`, `put`, `delete`, `patch`, `head`, `options`, `add_api_route`, `websocket`
- Router composition: `include_router`, `include_version`, `api_versions`
- Reverse routing: `url_path_for`, `url_for`
- Middleware: `use` (request/response middleware), `use_asgi` (ASGI middleware)
- Mounting: `mount_static(prefix, directory, *, spa_fallback=False, index_file="index.html", name=None)`, `mount(prefix, app, *, name=None, lifespan=None, full_path=None, auth=None)`, `mount_host(host_pattern, app, *, lifespan=None, auth=None)`
- Lifespan resources: `add_state_resource`, `remove_state_resource`, `state_dependency`
- OpenAPI customization: `set_openapi_transform`, `openapi_transform`, `set_openapi_extension`, `remove_openapi_extension`, `set_operation_id_generator`, `set_openapi_servers`, `add_openapi_server`, `clear_openapi_servers`, `set_openapi_security`, `add_openapi_security_requirement`, `clear_openapi_security`, `set_openapi_reuse_parameters`, `enable_docs_self_host(assets_dir, *, prefix="/_cheema_docs_assets")` (a folder with `swagger-ui-bundle.js`, `swagger-ui.css` and `redoc.standalone.js`)
- Docs protection: `set_docs_auth`, `docs_auth`
- Lifecycle: `on_event`, `startup`, `shutdown`
- Error handling: `exception_handler`
- Dependency override helpers: `override_dependency`, `override_dependencies`, `override_scope`, `clear_dependency_overrides`
- Dependency graph helpers: `dependency_graph`, `dependency_graph_for_route`, `format_dependency_graph`
- Extensions and registries: `use_extension`, `get_extension`, `register_auth_provider`, `get_auth_provider`, `register_telemetry_exporter`, `get_telemetry_exporter`, `register_cache_backend`, `get_cache_backend`
- JSON encoder registration on app: `json_encoder`
- Settings constructors: `Cheema.from_settings(...)`, `Cheema.from_env(*, prefix="CHEEMA_")`

Route decorator extras are available on HTTP methods and `route(...)`:

- `name`, `operation_id`
- `response_model`, `status_code`, `response_class`
- `cache` (see [Caching](#caching))
- `include_in_schema`, `internal`
- `tags`, `summary`, `description`
- `responses`, `security`, `deprecated`
- `callbacks`, `webhooks`, `examples`
- `response_description`, `openapi_extra`
- `dependencies` (list of `Depends(...)`, `Annotated[..., Depends(...)]` aliases or callables, executed before handler)

### Mounting other ASGI apps

`app.mount("/ui", other_app)` serves another ASGI app under a prefix.

- **Lifespan:** the app's startup and shutdown are passed on to mounted Cheema apps and apps built on Starlette (such as NiceGUI), so their own startup code and `lifespan` run. A mounted app's lifespan state (a Starlette `lifespan` that yields a dict) reaches its requests as `request.state`. Pass `lifespan=True` to forward it to another ASGI app, or `lifespan=False` to turn it off. A mounted app whose startup fails makes the whole app's startup fail.
- **Paths:** Starlette-based apps expect the mount prefix to stay in `scope["path"]`, with `scope["root_path"]` naming it; that is how they build asset, redirect and `url_for` URLs. Cheema apps expect the prefix removed from `path`. `full_path=None` picks the Starlette style for Starlette-based apps and the Cheema style for everything else; pass `True` or `False` to choose.
- **Login gate:** `auth=` runs before every HTTP request and WebSocket connection reaches the mounted app. Returning `False` or raising `HTTPError` refuses (401 for `False`, WebSockets are closed with 1008), returning a `Response` answers with it, and any other value lets the request through as `scope["cheema.mount_auth"]`. See [Gates](#gates-auth). `login_required(key="user", *, login_url=None, next_param="next", check=None)` builds one from the session; `check` may be async. `mount_host()` takes `auth=` too.
- **Names:** with `name=`, `app.url_path_for(name, path="/page")` builds a path inside the mounted app, and `"<name>:<route>"` reaches a route of a mounted Cheema app.
- **Streamlit:** `mount_streamlit(app, prefix, script, *, name=None, auth=None, **app_kwargs)` mounts a Streamlit script or `st.App` with its runtime tied to the app's lifespan (`[streamlit]` extra). See [Data and dashboards](data-and-dashboards.md#streamlit-dashboards).

#### Gates: `auth=`

`mount()`, `mount_host()`, `add_actuator()`, `add_status_route()`, `add_mcp()` and `docs_auth=` take a gate: a function that says who may pass.

- It may be a plain or an async function. One parameter gets the `Request`; only a gate with `Depends()` and the like can do without it. Parameters with `Depends()`, `Security()`, `Header()` and the like are filled in as on a route. It may also `yield` its answer; the code after the `yield` runs before the app behind the gate does. `Depends(...)` or `Security(..., scopes=[...])` can be passed as the gate itself.
- `False` refuses with 401, a raised `HTTPError` is sent as that error, and a `Response`, such as a redirect, is sent as it is.
- A built-in sign-in helper, such as `jwt_auth(...)`, `bearer_auth(auto_error=False)` or `require_roles(...)`, refuses when it finds nobody. So does a gate that returns `None` after such a helper in its `Depends()` found nobody.
- Any other value lets the request in. That includes the `None` of a function of your own, so return `False` to refuse.
- The gate of an MCP endpoint is stricter: `None` or a `Response` refuses there too, with the 401 challenge that MCP clients expect.

```python
import os, secrets
from cheema import Cheema, Depends, basic_auth

def docs_gate(who=Depends(basic_auth())):
    return who.username == "docs" and secrets.compare_digest(who.password.encode(), os.environ["DOCS_PASSWORD"].encode())

app = Cheema(docs_auth=docs_gate)
```

WebSocket decorator extras on `websocket(...)`:

- `name`, `operation_id`
- `include_in_schema`
- `tags`, `summary`, `description`
- `deprecated`, `examples`, `openapi_extra`
- `subprotocols`
- `dependencies` (list of `Depends(...)` or callables, executed before handler)

### `APIRouter`

Sub-router for route grouping and composition.

```python
APIRouter(*, prefix="", tags=None, dependencies=None)
```

`dependencies` applies shared dependencies to all routes in the router.

Methods:

- `route`, `get`, `post`, `put`, `delete`, `patch`, `head`, `options`
- `add_api_route`

`include_router(router, *, prefix="", tags=None, dependencies=None, name_prefix="")` can add extra dependencies to all included routes. `name_prefix` is put in front of every included route name, for `url_for()`.

Usage:

```python
from cheema import Cheema, APIRouter

app = Cheema()
users = APIRouter(prefix="/users", tags=["users"])

@users.get("/{user_id:int}")
async def get_user(user_id: int):
    return {"id": user_id}

app.include_router(users, prefix="/v1")
```

### Reverse routing: `url_for()`

Build URLs from route names instead of hard-coding paths. A route's name is the `name=` you
pass to the decorator, or the handler's function name.

```python
from cheema import Cheema, Request

app = Cheema()
app.mount_static("/static", "static", name="static")

@app.get("/items/{item_id:int}")
async def read_item(item_id: int):
    return {"id": item_id}

app.url_path_for("read_item", item_id=3)          # "/items/3"
app.url_path_for("static", path="css/site.css")   # "/static/css/site.css"

@app.get("/")
async def index(req: Request):
    return {"item": req.url_for("read_item", item_id=3)}  # "http://host/items/3"
```

- `app.url_path_for(name, **path_params)` and its alias `app.url_for(...)` return the path.
- `request.url_for(name, **path_params)` returns an absolute URL (scheme, `Host` header and root path).
- `request.url_path_for(name, **path_params)` returns the path including the root path (mount prefix).
- `request.base_url` is the scheme, host and root path the app is served at.
- Path params are URL-encoded and checked against the route's converter (`int`, `uuid`, ...). A `path` converter keeps its `/`.
- Static mounts take one param, `path=`, and need `mount_static(..., name=...)`.
- Apps mounted with `app.mount("/admin", admin_app, name="admin")` are reached with `"admin:<route name>"`.
- Missing, extra or invalid params, or an unknown name, raise `NoMatchFound` (a `LookupError`).
- If two routes share a name, the first one registered wins.

### API versioning: `include_version()`

Serve several versions of a router side by side and mark old ones as deprecated:

```python
from datetime import date
from cheema import APIRouter, Cheema

v1 = APIRouter()
v2 = APIRouter()

@v1.get("/items")
async def list_items():
    return [{"name": "a"}]

@v2.get("/items")
async def list_items_v2():
    return {"items": [{"name": "a"}], "next": None}

app = Cheema()
app.include_version(
    "v1",
    v1,
    deprecated=date(2026, 12, 1),
    sunset=date(2027, 6, 30),
    link="https://example.com/docs/migrate-to-v2",
)
app.include_version("v2", v2)
```

```python
include_version(version, router, *, prefix=None, deprecated=False, sunset=None, link=None, tags=None, dependencies=None)
```

- `prefix` defaults to `/<version>`, so the routes above serve at `/v1/items` and `/v2/items`.
- Route names become `"<version>:<name>"` (`app.url_path_for("v1:list_items")`) and operation ids get a `<version>_` prefix, so versions don't collide in OpenAPI.
- `deprecated=True` marks the version's operations as deprecated in OpenAPI. Pass a `date` or `datetime` instead to also send an RFC 9745 `Deprecation: @<unix time>` header.
- `sunset` (a `date`, `datetime` or HTTP-date string) adds an RFC 8594 `Sunset` header.
- `link` adds `Link: <url>; rel="deprecation"` (or `rel="sunset"` when the version is only sunsetting).
- Headers are added to the version's successful responses; error responses keep the app's normal error shape.
- `app.api_versions` returns what was registered, per version.

### `CheemaSettings`

Dataclass for env-driven runtime config.

```python
CheemaSettings(
    request_timeout=10.0,
    max_body_bytes=1_000_000,
    max_concurrency=200,
    multipart_max_fields=1000,
    multipart_max_file_size=10_000_000,
    multipart_spool_threshold=1_000_000,
    multipart_max_part_size=10_000_000,
    redirect_slashes=True,
    redirect_status_code=307,
    openapi_url="/openapi.json",
    docs_url="/docs",
    redoc_url="/redoc",
    shutdown_drain_timeout=10.0,
    title="py-cheema-api",
    version="0.1.0",
    problem_details=False,
    log_format=None,
    log_level="INFO",
    access_log=None,
)
```

`CHEEMA_LOG_FORMAT`, `CHEEMA_LOG_LEVEL` and `CHEEMA_ACCESS_LOG` set the logging options below, and `CHEEMA_PROBLEM_DETAILS=true` turns on problem-details errors. `Cheema.from_env()` reads these variables; `Cheema()` doesn't.

Methods:

- `CheemaSettings.from_env(*, prefix="CHEEMA_")`
- `to_cheema_kwargs()`

### Retry guidance

With `Cheema(self_healing_errors=True)` (or `CHEEMA_SELF_HEALING_ERRORS=true` with
`CheemaSettings`), a refused request also says how to correct it. Requests that succeed are not
affected.

```json
{"error": "Validation Error", "detail": {"errors": [...], "retry_guidance": [
  {"location": ["body", "lines", 0, "qty"], "action": "change_value",
   "constraint": {"type": "integer", "minimum": 1, "maximum": 10},
   "hint": "Set `lines[0].qty` to an integer, at least 1, at most 10."}]}}
```

With `problem_details=True` the list is a member of the problem object itself.

| `action` | When |
|---|---|
| `add_field`, `add_header` | something required is missing |
| `change_type` | the wrong kind of value |
| `change_value`, `change_length` | outside a limit, or refused by a validator of yours |
| `choose_allowed` | an `Enum` or `Literal` value |
| `use_format` | a date, time, UUID or decimal, or a body that isn't JSON |
| `request_scope` | the token lacks a scope |

`constraint` uses JSON Schema words and comes from the route's declared types. It is left out when
there is nothing exact to say. Names in `hint` are the ones your code declares: a key the client
chose, such as a `dict` entry, appears only in `location`. At most 50 entries are sent. A custom
exception handler finds them in `request.scope["cheema.retry_guidance"]`.

The hints tell a caller the limits and allowed values a route declares, also for a request that is
refused before anyone signed in, as the API document would. Leave the setting off if those are
private. A route with `include_in_schema=False` gets hints built from its error alone.

`HTTPError(409, "Too early", retry_guidance=[...])` sends your own list, with or without the
setting.

### Stricter options

Each of these can change how a working app answers, so each is off until you switch it on.

| `Cheema(...)` | What it does |
|---|---|
| `typed_params=True` | Query, path, header, cookie and form values typed `date`, `datetime`, `time`, `UUID`, `Decimal`, an `Enum`, `Literal`, `set` or `tuple` arrive as that type, and bad input gets `422`. `bytes = File()` gets the file's content. |
| `dependency_cleanup=True` | Code after `yield` runs after a successful request, and the dependency sees the handler's error. An error there becomes the reply. A streamed body is sent before cleanup. What `@contextmanager` and `@asynccontextmanager` functions return is entered and exited. With or without it, every `yield` dependency is closed, also after a timeout, and `use_database(transaction=True)` rolls back when a request is refused. |
| `validate_dependency_bodies=True` | A `Body()` parameter of a dependency is validated against its annotation. |
| `validate_annotated=True` | `Annotated[...]` values of a JSON body are checked inside a list, dict or `Optional`, and on dataclass and `TypedDict` fields, the way a `Model` field is. Without it they are accepted as sent. It covers text, numbers, dates, UUIDs, enums, `Literal`, and lists, dicts or `\| None` of these. A checked value still arrives as it was sent: a date stays text. Not covered: models, sets and tuples inside `Annotated`, anything inside a union of several types, lists and dicts more than 8 deep, `NewType`, `type` aliases, `ReadOnly`, `Any`, the keys of a dict, types with a `type_validator()` of your own, a `NotRequired` or `Required` list, dict or model such as `NotRequired[list[...]]`, plain arguments of `@mcp.tool()` functions (models, dataclasses and typed dicts are checked there), replies, and query, header, cookie, form or path values. Only limits written with `field()` count inside `Annotated`, not those of `Body()` or `Query()`. A client can send a form or text instead of JSON, and nested values are then taken as sent: add `require_content_type=True` to refuse that, except for a `Body()` parameter of a dependency, which takes any type. Such a parameter is only checked with `validate_dependency_bodies=True`. |
| `reject_unknown_results=True` | Returning an object that would be sent as `<object at 0x...>` is a `500`. |
| `strict_json=True` | `NaN` and `Infinity` are refused in JSON requests and written as `null` in replies. |
| `method_not_allowed=True` | A wrong method gets `405` with `Allow`, not `404`. |
| `require_content_type=True` | A body without the Content-Type the route reads (JSON by default) gets `415`. This stops a plain HTML form from posting to a JSON route. Routes that read raw bytes (`application/octet-stream`) take any type. |
| `utf8_filenames=True` | Upload file names (and form field names) are read as UTF-8, as browsers send them. Without it, `é` arrives as `Ã©`. |
| `openapi_version="3.1.0"` | The schema is written as OpenAPI 3.1. In 3.0.3, `webhooks` are under `x-webhooks`, because that version has no place for them. |

### Paths

- `GET` routes also answer `HEAD`, with the same dependencies and handler and no body. Register `app.head()` to do something else.
- Routes may share a position with different names or converters: `/u/{user_id}` with `/u/{id}/posts`, or `/n/{n:int}` with `/n/{slug}`. Literal text is tried first, then `int`, `float`, `uuid` and text.
- One segment may hold several parameters with text between them: `/files/{name}.{ext}`.
- With `mount_static()`, a file that exists is served; otherwise a matching route answers before the SPA fallback or the `404`. The SPA page is sent for `GET` and `HEAD` only.
- `app.exception_handler(404)` (or another status code) handles that status: unknown paths and missing static files for 404, unhandled errors for 500, request timeouts for 408. A handler for the exception's class goes first. Unhandled errors are logged either way.

### Routers

`APIRouter` has `websocket()` and `include_router()`.

### Route options

- `max_body_bytes=` and `max_file_size=` raise or lower the limits for one route, such as an upload. A `max_file_size=` above `max_body_bytes` lifts the route's body limit for multipart uploads, unless the route sets its own `max_body_bytes=`.
- `response_model_include=`, `response_model_exclude=` (top-level field names), `response_model_exclude_unset=` and `response_model_exclude_none=`. They take a field's name or its alias, and also apply to the rows of a stream or a table.
- `default_response_class=` on `Cheema(...)` wraps plain return values. It isn't used for bytes, tables, or handlers that `yield` (unless the class streams).

## 2. Request and WebSocket API

### `Request`

HTTP request wrapper.

Key properties:

- `method`, `path`
- `app`
- `state`
- `path_params`
- `headers`, `headers_multi`
- `query_params`, `query_params_multi`
- `cookies`
- `request_id`
- `csrf_token`
- `session`: the visitor's session, a dict to read. A change made in it (`request.session["cart"] = ...`) is **not** saved: use `set_session_value()` or `set_session()`. Such a change is logged as `session.change_lost`, once; only the first 1,000 sessions are checked for it, and large ones hardly.
- `base_url`

Methods:

- `url_for(name, **path_params)` (absolute URL), `url_path_for(name, **path_params)` (path)
- `await body()`, `await json()`, `await form()`, `await form_multi()`, `async for chunk in stream()`, `await parse_payload(media_type=None)`. They read the request the app is answering. Code that runs before the app does, such as an ASGI middleware with a `Request(scope)` of its own, passes the ASGI `receive` function: `body(receive)`. Read `body()` before a multipart form, which isn't kept as raw bytes.
- `set_session(data)`: replace what the session holds, and save it
- `set_session_value(key, value)`: set one value, and save the session. Also for a value you changed in place: `cart = req.session.get("cart", []); cart.append(item); req.set_session_value("cart", cart)`
- `rotate_session()`: give the visitor a new session id, keeping the data, and drop the old id from a server-side `backend`. Call it when someone signs in. See [Sign-in security](login-security.md).
- `clear_session()`

Notes:

- `request.app` references the current `Cheema` application instance.
- `request.state` is request-scoped mutable state.
- `app.state` is process-scoped mutable state shared across requests.

### Lifespan state helpers

- `app.add_state_resource(name, factory, *, cleanup=None)` registers startup bootstrapping + shutdown cleanup for `app.state.<name>`.
- `app.remove_state_resource(name)` removes a registered resource.
- `app.state_dependency(name, *, default=..., required=True)` creates a dependency that reads `app.state`.
- `app_state_dependency(name, *, default=..., required=True, expected_type=None)` helper version that returns `Depends(...)`.
- `get_app_state(req, name, *, default=..., expected_type=None)` typed getter.

### `UploadFile`

Uploaded multipart file object.

- Fields: `filename`, `content_type`, `file`, `size`
- Methods: `await read()`, `seek(offset)`, `await close()`. `read()` always returns the whole file; `seek()` moves `file`, for code that reads `file` itself.
- Property: `spooled_to_disk`

### `WebSocket`

WebSocket connection wrapper with helpers.

Key properties:

- `path`, `path_params`
- `headers`, `headers_multi`
- `query_params`, `query_params_multi`
- `cookies`
- `app`, `state`, `session`
- `requested_subprotocols`
- `accepted`, `closed`
- `close_code`, `close_reason`
- `idle_seconds`

Methods:

- Handshake: `accept(subprotocol=None)`, `accept_subprotocol(allowed, fallback=None)`, `select_subprotocol(allowed)`
- Receive: `receive()`, `receive_text()`, `receive_json()`, `receive_with_idle_timeout(timeout, close_code=1001, reason="Idle timeout")`
- Send: `send_text(text)`, `send_bytes(data)`, `send_json(data)`, `send_ping(payload="cheema:ping")`, `send_pong(payload="cheema:pong")`
- Lifecycle: `touch()`, `start_heartbeat(...)`, `close(code=1000, reason=None)`, `close_with_reason(code=1000, reason=None)`

`start_heartbeat(*, interval=20.0, idle_timeout=60.0, ping_payload="cheema:ping", close_code=1001, close_reason="Idle timeout")` sends `ping_payload` every `interval` seconds. Its pings count as activity, so `idle_timeout` closes a connection only when `interval` is longer than `idle_timeout`. To close clients that send nothing, read with `receive_with_idle_timeout()`.

`BackgroundTasks` of a WebSocket route run after the handler ends, unless it failed.

### `ConnectionManager`

Tracks active sockets and group membership.

Methods:

- Connection lifecycle: `connect`, `add`, `remove`, `disconnect`
- Group ops: `join`, `leave`, `list_groups`
- Messaging: `send_text(ws, message)`, `send_json(ws, payload)`, `broadcast_text(message, *, group=None, exclude=None)`, `broadcast_json(payload, *, group=None, exclude=None)`

A broadcast goes to all clients at the same time. One that hasn't taken a message after `send_timeout` seconds (an attribute of the manager, 10 by default) is removed and its connection closed with code 1013.

Property:

- `active_count`

### Utilities

- `normalize_ws_close_code(code)`
- `ws_close_reason(code)`

### Parameters

- A model, dataclass, pydantic model or typed dict as `Query()`, `Header()`, `Cookie()` or `Form()` reads one value per field:

  ```python
  from typing import Annotated

  class Filters(Model):
      q: str
      limit: int = 10

  @app.get("/search")
  def search(filters: Annotated[Filters, Query()]):
      ...
  ```

- On `POST`, `PUT`, `PATCH` and `DELETE`, a required `dict`, a list of models or a union of models comes from the body, and so does a model in a dependency. `item: Item | None = None` is read from the query string: write `item: Item = None` for a body that may be left out.
- A `422` lists every bad input it found. Dependencies don't run for a request whose parameters before them are already bad.
- `Header(alias="X_Token")` reads `X-Token`, or `X_Token` if only that is sent.
- A default that is a list, dict, set, dataclass or model is copied for each request, except one with over 1,000 values, one whose class is your own kind of dict or list, and that of a parameter whose name starts with `_`.
- `request: MyRequest` works for a subclass of `Request` that only adds methods and properties.
- `tasks: BackgroundTasks` and `tasks.add_task(fn, *args)` run work after the reply is sent. An error there can't change the reply, which has gone, so log it in the task.

## 3. Responses

### Base types

- `Response(status=200, headers=None, body=b"", background=None)`
- `JSONResponse(data, status=200, headers=None, dumps=None, encoders=None, background=None)`
- `TextResponse(text, status=200, headers=None, background=None)`
- `HTMLResponse(html, status=200, headers=None, background=None)`
- `RedirectResponse(url, status=307, headers=None, background=None)`
- `StreamingResponse(content, status=200, headers=None, media_type="application/octet-stream", background=None)`
- `EventSourceResponse(events, *, status=200, headers=None, ping_interval=15.0, ping_message="ping", background=None)`
- `FileResponse(path, status=200, headers=None, filename=None, chunk_size=65536, background=None)`
- `NegotiatedResponse(accept_header, variants, *, status=200, headers=None, default_media_type=None, background=None)`

`headers` is a dict (`{"x-total": "3"}`) or a list of pairs, as text or bytes. Use a list to repeat a header. A `Content-Type` in it replaces the default.

`FileResponse` answers `If-None-Match`, a single byte range and `If-Range`; for several ranges it sends the whole file.

While its client is connected, a streaming reply (`StreamingResponse`, `EventSourceResponse`, the row
responses below and a handler that uses `yield`) holds one of the `max_concurrency` slots. If many
visitors keep a live stream open at once, set `max_concurrency` well above their number, or other
requests have to wait.

What happens once the client has left:

- The stream gives its slot back and may run on, so that it can finish its work, such as saving what it
  sent. After `abandoned_stream_timeout` seconds (300) it is stopped. One that keeps a database
  connection is stopped after 10 seconds at most.
- At most `max_concurrency` such streams run on at once (100 if that is less). The oldest is stopped first.
- An event stream with pings (`ping_interval`) is stopped as soon as no event has come for that long.
- A reply that is the rows of a database query, or that a `@bulkhead` function with `yield` makes,
  is stopped at once, because others wait for what it holds. So is a file.

- Content that never waits for anything, such as a large export, is made more slowly from then on, so
  that it leaves time for other requests. Give a long one that has to finish more time, or run it as a job.

A stream that can stay silent for long should be an `EventSourceResponse` with pings: its next message is
also what shows that a client has gone. And the app goes by what it is told: an ASGI middleware of your
own that replaces `receive` must answer `http.disconnect` only once the client has left.

A stopped stream's generator is cancelled or closed, so put cleanup in `try`/`finally`. Code after the
last chunk doesn't run then; background tasks and dependency cleanup do. The first stream of a route
that is stopped by a limit is logged as `stream.stopped`.

To choose yourself:

- `Cheema(abandoned_stream_timeout=900)` allows more time, and `None` sets no limit.
- `Cheema(stop_streams_on_disconnect=True)` stops every streaming reply as soon as its client leaves.
  `False` lets them run on for as long as they like, each in its slot, as before 1.5.3: endless
  streams then use up the slots.
- `response.stop_on_disconnect`, `True` or `False`, does the same for one reply. `False` also keeps a
  quiet event stream running.

A server waits for open requests before it stops, a stream that runs on without its client included. On SIGINT or SIGTERM, an event stream with pings
that has been quiet for `ping_interval` is ended, client or not, unless the reply sets
`stop_on_disconnect` to `False`. A stream that keeps sending events is left alone, as is any other
streaming reply: give the server its own limit, such as `uvicorn --timeout-graceful-shutdown`.
hypercorn's workers aren't sent the signal, so there its own graceful timeout applies.

### Rows and tables

Guide: [Data and dashboards](data-and-dashboards.md).

- `CSVResponse(rows, *, columns=None, header=True, delimiter=",", filename=None, status=200, headers=None, encoders=None, batch_size=1000, background=None, escape_formulas=True)`: text cells that a spreadsheet would run as a formula get a `'` in front; `escape_formulas=False` turns that off
- `NDJSONResponse(rows, *, columns=None, filename=None, status=200, headers=None, encoders=None, batch_size=1000, background=None)`
- `JSONArrayResponse(rows, *, columns=None, filename=None, status=200, headers=None, encoders=None, batch_size=1000, background=None)`
- `table_response(request, data, *, columns=None, format=None, formats=("json", "csv", "ndjson"), default="json", query_param="format", filename=None, status=200, headers=None, encoders=None, batch_size=1000, background=None, escape_formulas=True)`: picks the format from `format`, then `?format=`, then `Accept`; 400 for an unknown `?format=`, 406 when `Accept` allows none
- `rows` and `data` can be a list, a generator, an async generator or a table: pandas or polars `DataFrame`, pyarrow `Table` or `RecordBatchReader`, DuckDB relation, DB-API or async cursor
- A handler that returns a table gets a streamed JSON array, or CSV or NDJSON when `Accept` asks for it
- `is_table(data)`, `iter_rows(data, *, batch_size=1000)` (async iterator); `cheema.data` also has `table_kind()`, `table_columns()` and `pick_format()`

### Templates: `Jinja2Templates`

Optional, needs `pip install "py-cheema-api[templates]"`. The core package stays dependency-free; Jinja2 is imported only when you create `Jinja2Templates`.

```python
from cheema import Cheema, Jinja2Templates, Request

app = Cheema()
app.mount_static("/static", "static", name="static")
templates = Jinja2Templates(directory="templates")

@app.get("/items/{item_id:int}")
async def item_page(item_id: int, req: Request):
    return templates.TemplateResponse(req, "item.html", {"item_id": item_id})
```

```html
<link href="{{ url_for('static', path='site.css') }}" rel="stylesheet">
<a href="{{ url_for('item_page', item_id=item_id) }}">Permalink</a>
```

- `Jinja2Templates(directory=None, *, env=None, context_processors=None, **env_options)`: pass a directory (or list of directories) or your own `jinja2.Environment`. Values are HTML-escaped in every template except plain text ones (`.txt`, `.md`, `.csv`, `.json`, `.js`, `.css`, `.yaml` and the like, with or without `.j2`); pass `autoescape=` to choose yourself.
- `TemplateResponse(request, name, context=None, *, status_code=200, headers=None, media_type=None, background=None)` renders to an HTML response. The response keeps `.template` and `.context` for tests.
- `await TemplateResponseAsync(...)` does the same for an `enable_async=True` environment.
- `url_for()` (absolute URL) and `url_path_for()` (path) are available in every template; they need `request` in the context, which `TemplateResponse` adds.
- `context_processors` are callables `fn(request) -> dict` merged into every context.
- `render(name, context)` and `get_template(name)` are there for rendering outside a request.

### SSE helpers

- `SSEEvent(data, event=None, id=None, retry=None, comment=None)`
- `encode_sse_event(event, *, encoders=None)`: text that ends in a line break keeps it

### Content negotiation and cache helpers

- `negotiate_content_type(accept_header, available, default=None)`
- `build_cache_control(*, max_age=None, s_maxage=None, public=False, private=False, no_cache=False, no_store=False, must_revalidate=False, immutable=False)`
- `with_cache_headers(headers=None, *, cache_control=None, etag=None, last_modified=None)`

### Background work

- `BackgroundTask(fn, *args, **kwargs)`

### JSON encoders

- Global registration: `register_json_encoder(tp, fn)`
- Per-app registration: `app.json_encoder(tp, fn)`. Responses you build yourself (`JSONResponse(...)`, event streams, `NDJSONResponse`) use them too, unless you pass `encoders=`. CSV cells use only the encoders given to `CSVResponse(encoders=...)`.

### Streams, bytes and empty replies

- A handler that uses `yield` is sent as JSON Lines, one item per line. Annotate it (`-> AsyncIterator[Item]`) or set `response_model=Item` to describe the items in the schema; with `response_model`, each item keeps only the declared fields. `response_class=EventSourceResponse` sends server-sent events instead.
- A plain generator runs in worker threads, one step at a time, so what it uses must allow that (for sqlite, `check_same_thread=False`). Use an async generator otherwise. That is for a handler that uses `yield`. A plain generator that you pass to `StreamingResponse`, `CSVResponse`, `NDJSONResponse` or `EventSourceResponse` runs on the event loop: if it waits (a database, a file, `time.sleep`), use an async generator, or `yield` from the handler instead.
- Headers and cookies can't change once a stream has started: set them before the first item.
- `bytes` are sent as `application/octet-stream`. Returning `None` with status 204 or 304 sends no body.

## 4. Errors and Dependency Injection

### `HTTPError`

```python
HTTPError(status, message="Error", detail=None, *, problem_type=None, headers=None)
```

Raised to return structured error responses (for example `raise HTTPError(404, "Not Found")`). By default the body is `{"error": message, "detail": detail}`. `headers` (a dict or a list of pairs) are added to the response, for example `{"Retry-After": "30"}`; a list may repeat a name, and a subclass may set `headers` on the class. Names or values with line breaks are dropped, and `Content-Type` and `Content-Length` are left to the response.

### Problem details

`Cheema(problem_details=True)` (or `CHEEMA_PROBLEM_DETAILS=true` with `Cheema.from_env()`) sends errors as RFC 9457 `application/problem+json`. It is off by default, so existing clients see no change.

```python
app = Cheema(problem_details=True)

@app.get("/items/{item_id:int}")
async def read_item(item_id: int):
    raise HTTPError(404, "Item not found", {"item_id": item_id}, problem_type="https://example.com/probs/no-item")
```

```json
{"type": "https://example.com/probs/no-item", "title": "Not Found", "status": 404,
 "detail": "Item not found", "instance": "/items/7", "item_id": 7}
```

- `title` is the status code's standard phrase; `HTTPError`'s message becomes `detail`; `instance` is the request path; `type` is `problem_type` or `about:blank`.
- A dict `detail` is merged in as extension members (validation errors keep their `errors` list). A list becomes `errors`; anything else goes under `context`.
- It covers `HTTPError`, validation errors, unmatched routes, static-file 403/404, timeouts (408), unhandled errors (500, with no internals), and the errors sent by `TrustedHostMiddleware`, `RateLimitMiddleware` and `CSRFMiddleware`.
- Your own `@app.exception_handler(...)` handlers still take precedence.
- OpenAPI's default 422/500 responses switch to `application/problem+json` with `ProblemDetails` and `HTTPValidationProblem` schemas.
- `ProblemDetailsResponse(status, *, title=None, detail=None, type="about:blank", instance=None, headers=None, encoders=None, background=None, **extensions)` builds one yourself.

### `NoMatchFound`

Raised by `url_for()`/`url_path_for()` when a name or its params don't match a route. Subclass of `LookupError`.

### Dependency primitives

- `Depends(call, cache=True, scopes=None)`
- `Security(call, *, scopes=None, cache=True)`
- `ClassDepends(cls, *, cache=True)` for class-based dependency constructors.
- `dependency_group(*items)` returns `DependencyGroup(...)` for reusable dependency sets.

### Parameter markers

- `Query(*, alias=None, required=None, default=..., description=None, example=None, examples=None, deprecated=False, schema=None, gt=None, ge=None, lt=None, le=None, min_length=None, max_length=None, pattern=None)`
- `Path(*, alias=None, description=None, example=None, examples=None, deprecated=False, schema=None, gt=None, ge=None, lt=None, le=None, min_length=None, max_length=None, pattern=None)` (always required)
- `Header(...)`, `Cookie(...)`, `Form(...)`, `Host(...)` take the same arguments as `Query`
- `File(*, alias=None, required=None, default=..., description=None, example=None, examples=None, deprecated=False, schema=None)`
- `Body(*, alias=None, required=None, default=..., media_type=None, embed=None, description=None, example=None, examples=None, schema=None, gt=None, ge=None, lt=None, le=None, min_length=None, max_length=None, pattern=None)`. A parameter with a default gets it when it isn't sent, or when there is no body.

Constraints: `gt`, `ge`, `lt`, `le` bound numbers; `min_length` and `max_length` bound the length of a string, or the number of items of a list parameter; `pattern` is a regular expression a string must contain a match for (use `^...$` to match the whole value). For a list parameter the number bounds and the pattern apply to each item. A value that breaks a constraint is a `422` with the error types `value_error.number.not_gt` / `not_ge` / `not_lt` / `not_le`, `value_error.min_length`, `value_error.max_length` or `value_error.string.pattern`. Constraints appear in the OpenAPI parameter schema (`minimum`, `exclusiveMinimum`, `maxLength`, `pattern`, `minItems`, ...). In OpenAPI 3.0.3 `gt=0` is written `minimum: 0, exclusiveMinimum: true`, in 3.1 `exclusiveMinimum: 0`. They are compiled when the route is registered; parameters without constraints add no work per request.

#### `Annotated` style

Every marker and `Depends` can also go in `Annotated[...]`, with the parameter's default as the Python default:

```python
from typing import Annotated
from cheema import Cheema, Depends, Header, Path, Query

app = Cheema()

async def get_user(authorization: Annotated[str, Header()]):
    return await load_user(authorization)

CurrentUser = Annotated[User, Depends(get_user)]   # reusable alias

@app.get("/items/{item_id}")
async def read_item(
    item_id: Annotated[int, Path(ge=1)],
    user: CurrentUser,
    q: Annotated[str | None, Query(max_length=50)] = None,
):
    return {"item_id": item_id, "q": q}
```

`Annotated[Pager, Depends()]` (no callable) uses the annotated class as the dependency. If `Annotated` holds more than one marker, the last one is used.

#### Setting headers, cookies and the status from a handler

Declare a parameter typed `Response` to change the response a handler's return value becomes. It works in dependencies too.

```python
from cheema import Response, status

@app.post("/items")
async def create(response: Response):
    response.status_code = status.HTTP_201_CREATED
    response.headers["location"] = "/items/1"
    response.set_cookie("seen", "1", max_age=3600, httponly=True)
    return {"id": 1}
```

Headers and cookies set this way are added to the response even when the handler returns a `Response` of its own; the status is used only when it returns plain data. If the handler raises, they are dropped. `Response` also has `set_cookie(...)`, `delete_cookie(...)` and a `status_code` alias for `status`.

Example:

```python
from cheema import Cheema, Query, Header, Depends

app = Cheema()

def auth(authorization: str = Header(alias="authorization")):
    return authorization

@app.get("/items/{item_id:int}")
async def read_item(
    item_id: int,
    q: str = Query(required=False),
    token=Depends(auth),
):
    return {"item_id": item_id, "q": q, "token": token}
```

## 5. Validation Models

### `Model`

Typed validation and schema base class.

Optional compatibility:

- If `pydantic>=2` is installed, `pydantic.BaseModel` can also be used for request bodies and `response_model`.

### Models that inherit from models

Replies sent through `response_model` keep the fields of parent models:

```python
class Record(Model):
    id: int

class User(Record):
    name: str

@app.get("/me", response_model=User)
def me():
    return {"id": 1, "name": "Ada", "password": "x"}  # sends id and name
```

Request bodies and the OpenAPI schema use only the model's own fields unless you set `model_config = {"inherit_fields": True}` on the model or a parent. Parent fields are then validated, required when they have no default, and listed in the schema. With `False`, parent fields are ignored in replies too.

A `ClassVar` on a `Model` belongs to the class: a request can't set it, and one with no value isn't a field. `model_config = {"class_var_fields": True}` makes it an ordinary field, as before 1.5.0.

Without `True`, parent fields are copied into a `response_model=User` reply as returned: they are not validated, and field validators don't run on them.

### Classes named before they are defined

With `from __future__ import annotations` or a quoted annotation, a route can name a class that
comes later in the module. The route is finished when the app is first used (startup, a request or
`app.openapi()`), for request bodies, parameters and `response_model`, including
`response_model="User"` and `list["User"]`. The class has to be defined at module level: one that
appears only later inside a function, or only under `TYPE_CHECKING`, can't be looked up, and the app
warns that it isn't validated or filtered. `Cheema(resolve_later_response_models=False)` leaves
replies for such routes as they were before 1.5.0.

### What `response_model` sends

`response_model=Out` validates the reply and sends only the fields of `Out`.

With a model inside another type, such as `list[Out]`, `Out | None`, `dict[str, Out]`, a union, a dataclass or a typed dict, the reply keeps only the declared fields, at every depth:

```python
@app.get("/users", response_model=list[UserOut])
def users():
    return rows  # a "password" key in a row is not sent
```

- Keys are removed and nothing else changes: these replies are not validated, converted or given defaults, and field validators and pydantic serializers don't run. pydantic fields with `exclude=True` are left out and `SecretStr` values are masked.
- Keys must match a field name or alias, including case. A warning is logged when none of an object's keys match.
- A union without a discriminator keeps a key that any of its models declares. `dict` or `Any` as one of the choices allows any content.
- DataFrames, Arrow tables and database cursors returned for `list[Out]` lose the undeclared columns.
- These are sent as they are: a `Response` you build yourself, rows that are plain tuples or lists, objects that are not dicts, models or dataclasses, and a reply whose shape doesn't match the type (a dict where a list is declared).
- `Cheema(filter_response_containers=False)` turns this off.

`Cheema(response_model_from_annotation=True)` also treats a handler's return annotation (`-> Out`, `-> list[Out]`) as its `response_model` when the route gives none. It is off by default. A `Response` returned by such a handler is sent as it is.

### Field and validator decorators

- `field(*, min_len=None, max_len=None, ge=None, le=None, gt=None, lt=None, multiple_of=None, min_items=None, max_items=None, regex=None, discriminator=None, alias=None)`. Limits apply to the type they fit: `ge`, `le`, `gt`, `lt` and `multiple_of` to numbers and `Decimal`, `min_len` and `max_len` to `str` and `bytes`, `regex` to `str`, `min_items` and `max_items` to lists, dicts, sets and tuples. On a union they apply to the member that took the value. NaN is within no limit.
- `field_validator(*field_names, mode="after")`: write it with or without `cls`, and with `@classmethod` above or below it. A child model inherits it; defining the same name again with the decorator replaces it.
- `model_validator(*, mode="after")`
- `type_validator(tp, *, mode="after")` checks every value of a type, wherever it is used in a model: enums, dataclasses, typed dicts and built-in types. It returns the value to use.

A field named like a dict method (`items`, `keys`, `values`, `get`, `copy`, `pop`, `update`, `clear`) is read as `item["items"]`, not `item.items`.

Example:

```python
from cheema import Model, field, field_validator, model_validator

class UserIn(Model):
    email: str = field(min_len=5, max_len=320)
    age: int = field(ge=13)

    @field_validator("email")
    def normalize_email(cls, value: str):
        return value.strip().lower()

    @model_validator()
    def ensure_domain(cls, data):
        if "@example.com" not in data["email"]:
            raise ValueError("email domain must be @example.com")
        return data
```

## 6. Security API

### Sign-in helpers

See [Sign-in security](login-security.md).

- `hash_password(password, *, log_n=16, r=8, p=2)`: a salted scrypt hash as one `$scrypt$...` string. Raises `ValueError` for a password over 1,024 bytes or for unsafe settings.
- `verify_password(password, stored)`: `True` or `False`, in constant time; never raises. `stored` may be `None` (unknown user), which does the same work and returns `False`.
- `needs_rehash(stored, *, log_n=16, r=8, p=2)`: `True` when `stored` was made with weaker settings, or is damaged.
- `ahash_password(...)`, `averify_password(...)`: the same, run in a thread so an `async` handler isn't blocked.
- `LoginGuard(*, max_failures=5, max_failures_per_ip=30, max_failures_per_user=25, window=900, lockout=900, audit=None, features=None, lockout_flag="auth.lockout", audit_flag="auth.login_audit", store=None)`: `check(req, username)` counts the try, or raises `429` with `Retry-After` when it isn't allowed; call it once before checking the password. Then call `success(req, username)`, which clears the username's count, or `failure(req, username, *, reason="bad_credentials")`, which returns the failures counted. `retry_after(req, username)` returns the seconds left on a lock, or `0`. With `features=`, both parts are off until their flag is on.
- `MemoryAttemptStore(max_keys=100_000)`: the default in-process store. Pass your own `store=` with `hit`, `release`, `lock`, `locked_until` and `reset` to share counts between workers.

### HTTP auth builders

- `api_key_auth(header_name="x-api-key", *, scheme_name="ApiKeyAuth", auto_error=True)`
- `bearer_auth(*, scheme_name="BearerAuth", bearer_format=None, auto_error=True)`
- `jwt_auth(secret=None, *, scheme_name="JWTAuth", issuer=None, audience=None, leeway=0, auto_error=True, algorithms=None, public_key=None, jwks_url=None, jwks_cache=None, require_exp=True)`: tokens with no `exp` claim get a 401 unless `require_exp=False`

### OAuth2 builders

- `oauth2_bearer(token_url, *, scheme_name="OAuth2", scopes=None, secret=None, public_key=None, jwks_url=None, algorithms=None, issuer=None, audience=None, leeway=0, auto_error=True, require_exp=True)`
- `oauth2_authorization_code(authorization_url, token_url, *, refresh_url=None, scheme_name="OAuth2AuthorizationCode", scopes=None, secret=None, public_key=None, jwks_url=None, algorithms=None, issuer=None, audience=None, leeway=0, auto_error=True, require_exp=True)`
- `oauth2_client_credentials(token_url, *, refresh_url=None, scheme_name="OAuth2ClientCredentials", scopes=None, secret=None, public_key=None, jwks_url=None, algorithms=None, issuer=None, audience=None, leeway=0, auto_error=True, require_exp=True)`

### CSRF helpers

- `csrf_token(req, *, auto_error=True)`
- `csrf_protect(*, header_name="x-csrf-token", auto_error=True)`

### WebSocket auth

- `websocket_token_auth(query_param="token", *, scheme_name="WebSocketTokenAuth", auto_error=True)`
- `websocket_jwt_auth(secret=None, *, query_param="token", scheme_name="WebSocketJWTAuth", issuer=None, audience=None, leeway=0, auto_error=True, algorithms=None, public_key=None, jwks_url=None, require_exp=True)`

### Production mode

- `public(fn)`: marks a route handler as open to everyone, for `SecurityPolicy(deny_by_default=True)`. Above or below the route decorator.
- `auth_check(obj)`: marks your own auth dependency, or an auth middleware that covers every route, so production mode counts it.
- `SecurityPolicy(deny_by_default=False, public_paths=(), headers=False, allowed_hosts=None, public_docs=False, startup_check="warn", ignore=())`: every stricter option is off until you turn it on. `SecurityPolicy.strict(**overrides)` turns on `startup_check="refuse"`, `deny_by_default` and `headers`.
- `SecurityFinding(code, level, message, fix, items)`: one result of `app.security_report()`; `level` is `"error"` or `"warning"`.
- `InsecureSettingsError`: raised at startup in production with `startup_check="refuse"` when a finding is an error; `findings` lists them.
- `rate_limit_key(scope)`: a `RateLimitMiddleware` key with one bucket per `Authorization` token (hashed) and per IP address for anonymous callers. It doesn't check the token.
- `cheema.llm`: `untrusted()`, `UNTRUSTED_NOTICE`, `check_sql(sql, *, tables=None, max_length=10000, strict=True)`, `safe_argv()`, `check_url()`, `safe_html()`, `redact_secrets()`, `redact_value()` and `LLMOutputError`, for apps that call a language model.
- `cheema.outbound`: `fetch(url, *, method="GET", headers=None, body=None, timeout=10.0, total_timeout=None, max_bytes=5000000, max_redirects=5, allowed_hosts=None, schemes=("https", "http"), allow_private=False, context=None)`, `afetch(...)`, `check_address(ip)`, `OutboundResponse` and `OutboundBlocked`.
- `cheema.webhooks`: `verify_webhook(secret, *, scheme="hmac-sha256", tolerance=300.0, header=None, timestamp_header=None, id_header=None, replay_cache=None, max_seen=100000)` (schemes `hmac-sha256`, `stripe`, `github`, `slack`, `standard`) and `sign_webhook(secret, body, *, scheme=..., timestamp=None, delivery_id="msg_1")`.
- `cheema.uploads`: `detect_type(source)`, `check_upload(upload, *, allowed=None, max_bytes=None, archives=True, max_files=1000, max_total_size=100000000, max_ratio=100.0)`, `check_archive(source, ...)` and `safe_filename(name, *, default="file", max_length=120)`.
- `Cheema(redact_secrets=True)`, `cheema.logs.RedactingFilter()` and `cheema.logs.install_log_redaction(*logger_names)`.
- `AuditLog(..., chain=False, chain_key=None)`, `AuditLog.verify(limit=10000)`, `JSONLinesAuditSink.read()` and `last_event()`, and `cheema.audit.verify_audit_chain(events, *, key=None, from_start=True)`.

See [Production mode](production.md).

### JWKS cache

- `JWKSCache(ttl_seconds=300, fetcher=None, *, min_refresh_seconds=30.0)`
- Methods: `get(url)`, and `refresh(url)`, which `jwt_auth` calls for a `kid` the cached set lacks
  (the provider rotated its keys). Each cache downloads at most once every `min_refresh_seconds`.
  Each `jwt_auth` has its own cache unless you pass the same `jwks_cache=` to several.
- An expired set stays in use while a download runs, and for up to a day if downloads fail. While
  there are no keys at all, a failed download is tried again after a second.

### JWT keys and algorithms

`jwt_auth`, `websocket_jwt_auth` and the `oauth2_*` helpers verify these. All but plain HS256 need
PyJWT (`pip install "py-cheema-api[security]"`).

| You pass | Keys | `algorithms=` left out means |
|---|---|---|
| `secret=` | shared secret: HS256, HS384, HS512 | HS256 |
| `public_key=` (PEM or SSH text) | RSA: RS256/384/512, PS256/384/512. EC: ES256, ES384, ES512, ES256K. Ed25519 and Ed448: EdDSA | the key's algorithms |
| `jwks_url=` | the same RSA, EC and EdDSA keys, picked by the token's `kid` | the key's `alg`, or else the key's algorithms |

- A key that is recognisably public (PEM, certificate, SSH, JWK, DER) never verifies an HS token, and
  shared secrets (`oct` keys) in a key set are ignored. Still, pass public keys only as `public_key=`.
- With `jwks_url=`, a token needs a `kid` header.
- A token that carries `aud` needs `audience=` (except with `secret=` and plain HS256).

### Basic, query, cookie and password-form sign-in

```python
from cheema import Depends, HTTPBasicCredentials, OAuth2PasswordRequestForm, basic_auth

@app.get("/me")
def me(who: HTTPBasicCredentials = Depends(basic_auth())):
    ...  # check who.password with secrets.compare_digest

@app.post("/token")
def token(form: OAuth2PasswordRequestForm = Depends()):
    ...
```

- `basic_auth(*, realm=None, scheme_name="BasicAuth", auto_error=True)`
- `api_key_query(name="api_key", *, scheme_name="ApiKeyQuery", auto_error=True)`
- `api_key_cookie(name="api_key", *, scheme_name="ApiKeyCookie", auto_error=True)`

The last two read an API key from the query string or a cookie. Like `api_key_auth()`, they only check that it is there: compare it yourself.

## 7. Middleware

Add middleware via `app.use(...)` for a `middleware(request, call_next)`, or `app.use_asgi(...)` for the classes below. `app.use()` also takes one of these and adds it the same way.

- `CORSMiddleware(allow_origins=None, allow_methods=None, allow_headers=None, expose_headers=None, allow_credentials=False, max_age=600, allow_origin_regex=None)`: with no `allow_origins`, any origin is allowed unless `allow_origin_regex` is set; then only origins the regex matches are. `allow_credentials=True` needs explicit origins or a regex and raises `ValueError` with `*`, because any website could otherwise read a signed-in user's responses. With listed origins or a regex, every reply says `Vary: Origin`. An empty `allow_methods` or `allow_headers` list means the default, not none.
- `GZipMiddleware(minimum_size=500)`
- `CompressionMiddleware(minimum_size=500, *, prefer=None)`
- `RateLimitMiddleware(max_requests=100, window_seconds=60.0, *, key_func=None, include_headers=True, max_keys=100000)`: the default key is the client address and the path, without extra slashes, so each path has its own count. Pass `key_func=rate_limit_key` for one count per caller. It keeps at most `max_keys` counters, dropping finished windows first and then the oldest keys.
- `ResponseCacheMiddleware(ttl_seconds=10.0, *, methods=None, key_func=None, max_entries=1024, cache_statuses=None, cache=None, private_headers=None)`: requests with an `Authorization` or `Cookie` header are passed through uncached, as are those with `x-api-key` or a header given to `api_key_auth()` (`private_headers=` names other headers, and `()` caches them). Streams, and responses with `Cache-Control: no-store`, `no-cache` or `private`, `Vary: *` or a `Set-Cookie` header, are not stored, and neither is a reply for which the app changed the session or read the CSRF token. A response with `Vary` is kept once for each value of the request headers it names. The default key holds the method, path (with the mount prefix), query, host, `Accept` and `Accept-Encoding`. A request whose `key_func` raises isn't cached. An app that reads its callers' identity from any other header must not use this cache for those routes.
- `MemoryCache(*, max_entries=1024, sweep_interval=None, clock=time.monotonic)`: in-process cache shared by `ResponseCacheMiddleware` and your code. Async `get(key, default=None)`, `set(key, value, *, ttl=None, tags=None)`, `delete`, `clear`, `get_or_set(key, factory, *, ttl=None, tags=None)`, `invalidate(*, tag=None, tags=None, prefix=None)` (returns the number removed) and `sweep()`; sync `stats()`. When full it drops expired entries first, then the least recently used one. `get_or_set` runs the factory once per key while other callers for the same key wait for its result (an error reaches all of them and is not cached). Expired entries are removed when read, when the cache is full, by `sweep()`, and every `sweep_interval` seconds during writes if set. `stats()` returns `hits`, `misses`, `sets`, `evictions`, `expirations`, `size`, `max_entries` and `tags`.
- `TrustedHostMiddleware(allowed_hosts)`: names, `*.example.com`, IPv6 addresses (`::1`) or `*`. A `Host` that isn't a plain name or address with an optional port gets a 400.
- `SecurityHeadersMiddleware(*, hsts_max_age=31536000, hsts_include_subdomains=False, frame_options="DENY", referrer_policy="strict-origin-when-cross-origin", content_type_options="nosniff", cross_origin_opener_policy="same-origin", permissions_policy="camera=(), microphone=(), geolocation=(), payment=()", json_csp="default-src 'none'; frame-ancestors 'none'", no_store_when_authorized=True)`: adds each header the response doesn't set already (`None` leaves one out). HSTS goes on HTTPS requests only, the CSP on JSON responses only, and `Cache-Control: no-store` on replies to requests with an `Authorization` header. `SecurityPolicy(headers=True)` adds it in production mode.
- `SessionMiddleware(secret_key, cookie_name="session", max_age=1209600, same_site="Lax", https_only=False, path="/", domain=None, http_only=True, partitioned=False, signer_salt="cheema.session", signer_digest="sha256", secret_key_fallbacks=None, backend=None, session_id_bytes=24)`: the cookie carries its signed issue time, and a cookie older than `max_age` seconds is ignored even if a client kept a copy. `max_age=0` sets no limit: the cookie lasts until the browser closes.
- `CSRFMiddleware(*, cookie_name="csrftoken", header_name="x-csrf-token", safe_methods=None, exempt_paths=None, use_session=True, session_key="csrf_token", same_site="Lax", https_only=False, path="/", domain=None)`
- `HTTPSRedirectMiddleware(*, redirect_status_code=307, allowed_hosts=None)`: with `allowed_hosts` (same patterns as `TrustedHostMiddleware`) a request for any other host gets a 400 instead of a redirect; a `Host` header that isn't a plain host name or IP address with an optional port always gets a 400
- `ProxyHeadersMiddleware(*, trusted_hosts=None, trusted_cidrs=None, forwarded_proto_header="x-forwarded-proto", forwarded_for_header="x-forwarded-for", forwarded_host_header="x-forwarded-host")`: the client address is the rightmost `X-Forwarded-For` entry that isn't a trusted proxy, since clients can put anything at the left end. Proxies on the same machine (loopback addresses) are trusted unless you give both `trusted_hosts` and `trusted_cidrs`.
- `MemorySessionBackend()` with methods `get`, `set`, `delete`; expired sessions are removed about once a minute

## 8. Observability

- `RequestIDMiddleware(*, header_name="x-request-id", response_header_name="x-request-id", generator=None)`
- `StructuredLoggingMiddleware(hook)`
- `MetricsMiddleware(hooks)`
- `PrometheusMiddleware(*, endpoint="/metrics", duration_buckets=None, include_process_label=True, multiprocess_dir=None, aggregate_workers=True)`: with `multiprocess_dir` and `aggregate_workers`, each worker reports the total of all, without the `process` label. Methods that no route declares count as `OTHER`.
- `TracingMiddleware(hook)`
- `OpenTelemetryTracingHook(tracer=None, *, name="cheema.request", propagator=None)`: opens a server span per request that continues the caller's trace. Incoming `traceparent`/`tracestate` headers (and whatever else the propagator reads, such as `baggage`) are extracted with OpenTelemetry's global propagator, or with `propagator` (an object with `extract(carrier)`, or a callable). `propagator=False` always starts a new trace.

Events:

- `LogEvent(scope_type, method, path, route, status_code, duration_ms, request_id, error=None)`
- `MetricEvent(scope_type, method, path, route, status_code, duration_ms, request_id)`

Helpers:

- `get_request_id()`
- `set_request_id(request_id)`

### Logging

Guide: [Logging and Caching](logging-and-caching.md).

- `Cheema(log_format=None, log_level="INFO", access_log=None)`: `log_format` installs a JSON handler on the root logger and adds `LoggingMiddleware`. `access_log=True` without a format adds only the middleware.
- `configure_logging(format="json", *, level="INFO", stream=None, handler=None, root=True, service=None, version=None, environment=None, project=None, static_fields=None)`: returns the handler. Calling it again replaces the handler it installed.
- `JSONFormatter(preset="json", *, service=None, version=None, environment=None, project=None, host=None, static_fields=None)`: presets `json`, `datadog`, `newrelic`, `gelf`, `cloudwatch`, `gcp`, `azure`, `otel` (`cheema.logs.LOG_FORMATS`).
- `LoggingMiddleware(*, access_log=True, request_id_header="x-request-id", skip_paths=None, id_generator=None, redact_query=None)`: ASGI middleware (`app.use_asgi(...)`) that sets the request and trace context and writes the access line on `cheema.access`. `redact_query` names the query parameters written as `***` (tokens, passwords, codes, keys and signatures by default).
- `TraceContext(trace_id, span_id, parent_span_id=None, sampled=False)` with `traceparent()`; `get_trace_context()` returns the current one or `None`.
- `log_event(name, /, *, level=logging.INFO, message=None, **fields)` and `app.log_event(...)`: a line on `cheema.events` with `event=name`. A field called `name` is written as `name_`.
- Loggers: `cheema` (has a `NullHandler`), `cheema.access`, `cheema.error` (unhandled exceptions), `cheema.events`.

### Caching

- `cache=` on `get`/`route` (GET and HEAD only): seconds, `True` or a `RouteCache`.
- `RouteCache(ttl=60.0, key=None, vary=(), tags=(), cache_control=None, etag=True, statuses={200}, skip_authorized=True, backend=None)`: `key` and `tags` may be functions of the request; `cache_control=True` sends `max-age=<ttl>`.
- `Cheema(cache=None)`: the store for cached routes, available as `app.cache` (default: the shared `cheema.cache.default_cache`).
- `cached(ttl=60.0, *, key=None, tags=(), cache=None, namespace=None)`: decorator for async functions. The wrapper has `invalidate(*args, **kwargs)`, `cache_clear()` and `cache_key(*args, **kwargs)`.
- `CacheBackend`: protocol with async `get`, `set(key, value, *, ttl=None, tags=None)`, `delete` and `invalidate(*, tag=None, tags=None, prefix=None)`.
- `make_etag(data, *, weak=False)`; `cheema.cache.etag_matches(if_none_match, etag)`.

### Databases

Guide: [Databases](databases.md).

- `app.add_database(database, *, name=None, readiness=True)`: connects at startup, closes at shutdown, returns the database. `app.databases` is a dict by name.
- `use_database(name="main", *, transaction=False)`: dependency that yields a connection for the request.
- `await app.check_databases(*, timeout=2.0)`: `{name: {"ok", "latency_ms", "error"?}}` for databases added with `readiness=True`.
- `app.add_readiness_route(path="/ready", *, name="readiness", include_in_schema=False, timeout=2.0, extra_checks=None)`: 200 when all checks pass, 503 otherwise.
- `app.add_status_route()` includes `databases` with each backend's `info()`.
- `SQLiteDatabase(path=":memory:", *, name="main", pool_size=5, acquire_timeout=10.0, pragmas=None, begin="BEGIN", timeout=5.0, slow_query_ms=None, on_connect=None)`
- `PostgresDatabase(url, *, name="main", min_size=1, max_size=10, slow_query_ms=None, **pool_kwargs)` (`[postgres]` extra)
- `RedisDatabase(url="redis://localhost:6379/0", *, name="redis", max_connections=None, decode_responses=True, **client_kwargs)` (`[redis]` extra)
- `MongoDatabase(url="mongodb://localhost:27017", *, database=None, name="mongodb", **client_kwargs)` (`[mongodb]` extra)
- `DBAPIDatabase(connect=None, *, name="main", pool_size=5, min_size=1, acquire_timeout=10.0, ping_sql="SELECT 1", autocommits=False, transactions=True, savepoints=False, begin="BEGIN", slow_query_ms=None)`: any PEP 249 driver; `connect` opens one connection. The named backends below are subclasses and take `name`, `pool_size`, `min_size` (not `DuckDBDatabase`), `acquire_timeout` and `slow_query_ms` too.
- `MySQLDatabase(url=None, **connect_kwargs)` (`[mysql]` extra, PyMySQL; savepoints for nested transactions)
- `SQLServerDatabase(connection_string=None, *, server=None, database=None, user=None, password=None, driver="ODBC Driver 18 for SQL Server", encrypt=True, trust_server_certificate=False, **connect_kwargs)` (`[mssql]` extra, pyodbc)
- `OracleDatabase(user=None, password=None, dsn=None, **connect_kwargs)` (`[oracle]` extra, python-oracledb thin mode)
- `DuckDBDatabase(path=":memory:", *, read_only=False, config=None, pool_size=4)` (`[duckdb]` extra)
- `DatabricksSQLDatabase(server_hostname, http_path, access_token=None, *, catalog=None, schema=None, pool_size=4, min_size=0, acquire_timeout=30.0, **connect_kwargs)` (`[databricks]` extra; no transactions)
- `SnowflakeDatabase(*, account, pool_size=4, min_size=0, acquire_timeout=30.0, **connect_kwargs)` (`[snowflake]` extra)
- `BigQueryDatabase(project=None, *, location=None, credentials=None, pool_size=4, min_size=0, acquire_timeout=30.0, **client_kwargs)` (`[bigquery]` extra; no transactions; `client` is the shared `bigquery.Client`)
- `DynamoDBDatabase(region_name=None, *, endpoint_url=None, resource=False, name="dynamodb", session_kwargs=None, **client_kwargs)` (`[dynamodb]` extra, aioboto3): hands out the async client
- `CosmosDatabase(url, credential, database, *, name="cosmos", **client_kwargs)` (`[cosmos]` extra): hands out the database client
- `FirestoreDatabase(project=None, *, database=None, credentials=None, name="firestore", **client_kwargs)` (`[firestore]` extra): hands out the `AsyncClient`
- Every built-in backend: `connect()`, `close()`, `acquire()` (async context manager), `ping()`, `info()`, `on_query(hook)`, `stats`, `connected`.
- `SQLiteConnection` / `PostgresConnection` / `DBAPIConnection`: `fetch_all`, `fetch_one`, `fetch_val`, `execute`, `executemany`, `iterate`, `transaction()`, `raw`; SQLite and DB-API add `execute_returning_id` and `in_transaction`; SQLite adds `executescript`.
- `Database`: protocol for your own backends. `cheema.databases` also has `BaseDatabase`, `DatabaseStats` and `check_database(db, *, timeout=2.0)`.
- Loggers: `cheema.db` (slow queries with `event="db.slow_query"`, failed pings); `cheema.events` gets `db.connected` at startup.

### Actuator
- `app.add_actuator(path="/actuator", *, include=("health",), auth=None, public=("health", "info"), show_details="when_authorized", info=None, health_checks=None, health_timeout=2.0, disk_space_path=".", disk_space_threshold=10485760, env_mask=(), port=None, host="127.0.0.1", name="actuator", admin_refresh=5.0, admin_health_ttl=10.0)`: ops endpoints; returns the `Actuator` (`actuator.port` is the bound admin port). `include` takes `health`, `info`, `metrics`, `prometheus`, `loggers`, `env`, `threaddump`, `mappings`, `startup`, `scheduledtasks`, `circuitbreakers`, `features`, `auditevents`, `migrations`, `status`, `admin` or `"*"`. Endpoints outside `public` need `auth`; `loggers`, `env`, `threaddump`, `features`, `auditevents`, `migrations` and `admin` are never public. `admin` serves a dashboard page at `path/admin` that polls `path/admin/data` every `admin_refresh` seconds while open; the summary is shared for a second and health checks are cached for `admin_health_ttl` seconds. See [Actuator](actuator.md).
- `app.availability` -> `{"liveness": "CORRECT" | "BROKEN", "readiness": "ACCEPTING_TRAFFIC" | "REFUSING_TRAFFIC"}`; `app.set_availability(*, liveness=None, readiness=None)`. Readiness turns to `REFUSING_TRAFFIC` when shutdown begins.
- `app.startup_info` -> `{"started_at", "ready_at", "startup_seconds", "steps": [{"step", "seconds"}]}`.
- `cheema.actuator.mask_value(key, value, *, extra=())`, `process_metrics()`, `thread_dump()`: the helpers behind `env`, `metrics` and `threaddump`.

### Agent tools (MCP)
- `app.add_mcp(path="/mcp", *, name=None, version=None, instructions=None, include=(), include_tags=(), include_paths=(), exclude=(), allowed_origins=(), max_result=256000, timeout=30.0, auth=None, resource_url=None, authorization_servers=(), scopes=(), audience=None, allow_writes=False, forward_headers=(), oauth=None, elicitation_timeout=300.0, state_secret=None)`: serves chosen routes as MCP tools; returns the `MCPServer`. GET and HEAD routes only, unless `allow_writes=True` and the route has `@mcp.expose()`. With `auth`, the endpoint needs a token, serves protected resource metadata for `resource_url` at `/.well-known/oauth-protected-resource<path>`, answers 401/403 with `WWW-Authenticate` challenges and checks a JWT's `aud` against `resource_url` (or `audience`; `False` skips it). `forward_headers` names extra headers sent on to routes. `include_paths` takes shell-style patterns (`"/reports/*"`). Each call runs through the app with the caller's `Authorization` header. A name in `include` or `exclude`, or a pattern in `include_paths`, that matches no route stops startup. See [Agent tools (MCP)](mcp.md).
- `mcp.expose(fn=None, *, name=None, title=None, description=None)`: marks a route as a tool, above or below the route decorator.
- `mcp.tool(fn=None, *, name=None, title=None, description=None, read_only=True, destructive=False)`: a function as a tool; parameters and `Depends` work as on a route. `read_only=False` needs `allow_writes=True`.
- `mcp.resource(uri, *, name=None, title=None, description=None, mime_type="application/json", max_rows=1000)`: a function as a resource; `{var}` parts of `uri` make a template. Lists and tables stop at `max_rows`; `mime_type="text/csv"` sends CSV.
- `mcp.expose_resource(fn=None, *, uri=None, name=None, title=None, description=None, mime_type="application/json")`: a GET route as a resource; the URI defaults to `<server name>://<route path>`.
- `mcp.prompt(fn=None, *, name=None, title=None, description=None)`: a function as a prompt; returns a string or a list of messages.
- `Depends(mcp_progress)` gives a route a `Progress` (`progress(value, total=None, message=None)`), and `Depends(mcp_elicit)` an `Elicit` (`confirm(message)`, `form(message, model)`, `from_agent`, `supported`), from `cheema.mcp`. See [progress and questions](mcp.md#progress-on-long-calls).
- `cheema.mcp.OAuthSignIn(*, resource_url, secret, authenticate, ...)`, passed as `add_mcp(oauth=...)`: the app's own sign-in server for its MCP endpoint, with `sign_in.auth` for routes. See [built-in sign-in](mcp.md#built-in-sign-in).
- `mcp.add_ops(actuator, include=("health", "info", "metrics", "circuitbreakers"))`: actuator endpoints as read-only tools (`get_health`, `get_metrics`, ...); also `scheduledtasks`, `startup`, `features`, `migrations`, `mappings`, `status`, `auditevents`, or `"*"`. Calls go through the actuator's routes and its `auth`; `env`, `threaddump`, `loggers`, `prometheus` and `admin` are never offered. The actuator must be on the app's port.
- `mcp.add_jobs(*, scheduler=None, allow_run=False)`: `list_scheduled_jobs` and `get_job_queues` (each only when something is behind it); `allow_run=True` adds `run_scheduled_job(job, scheduler_name=None)` and needs `allow_writes=True`.
- `mcp.add_commands(include)`: named `@app.command()` functions as tools (`seed-users` -> `seed_users`); needs `allow_writes=True`. Replies with `{"command", "result"}` or `{"command", "exit_code"}`; a non-zero exit code is a tool error.
- `mcp.add_remote(url, *, name=None, prefix="", token=None, headers=None, include="*", exclude=(), read_only=None, timeout=120.0, pin=True, pins=None)`: offers tools from another MCP server (Streamable HTTP), listed when an agent asks and kept five minutes, under `prefix`. Read-only only when the server marks `readOnlyHint` or `read_only=True`/`[names]` vouches; other tools need `allow_writes=True`. `token` may be a function (async or not) for tokens that expire, and gets the `Request` when it takes an argument (or only an optional one named `request`), for per-user tokens; each token has its own session and tool list. Answers come back as sent (JSON or server-sent events), cut at `max_result`; replies over 10 MB are refused and redirects aren't followed. Listing waits at most 15 seconds and isn't retried for 30 seconds after a failure. The endpoint is allowed the slowest tool's `timeout` plus 5 seconds, even past the app's `request_timeout`. Logged: `mcp.remote_unavailable`, `mcp.remote_tool_skipped`.
- `mcp.add_databricks_genie(space_id, *, host=None, token=None, connection=None, prefix="genie_", include="*", timeout=120.0, pin=True, pins=None)`: Databricks' managed MCP server for a Genie space (`/api/2.0/mcp/genie/<space_id>`); `connection=` takes host and token from a `DatabricksSQLDatabase`; tools are read-only.
- `mcp.add_snowflake_cortex(database, schema, server, *, account=None, token=None, connection=None, token_type=None, prefix="cortex_", include="*", read_only=None, timeout=900.0, pin=True, pins=None)`: a Snowflake-managed MCP server (`/api/v2/databases/<db>/schemas/<schema>/mcp-servers/<name>`); `connection=` takes the account from a `SnowflakeDatabase`; `token_type="PROGRAMMATIC_ACCESS_TOKEN"` adds Snowflake's token-type header.
- `cheema mcp [APP] [--app-dir DIR] [--factory] [--profile NAMES] [--path PATH] [--token-env VAR] [--check]`: serves the app's MCP endpoint over stdio (one JSON-RPC message per line; the app's own output goes to stderr; no job workers, brokers or schedulers), or with `--check` lists tools, resources and prompts and warns past 40 tools, 8,000-character schemas, 1,000-character descriptions or write tools without `auth=` (exit code 1 on setup errors).
- `mcp.tools` -> `{name: MCPTool}`; `MCPTool.definition()` is the tool as `tools/list` sends it. `cheema.mcp.protocol.SUPPORTED_VERSIONS` lists the protocol versions spoken.
- `cheema.mcp.fixed_token_auth(token, *, subject="fixed-token", scopes=())`: an `auth` that accepts one fixed bearer token, for tests and local work; logged as `mcp.fixed_token_auth` at startup.
- Audit: with `app.use_audit()`, each tool call is an `mcp.tool_call` event (actor, tool as target, outcome, status, masked arguments).
- Logged on `cheema.events`: `mcp.tool_call`, `mcp.tool_timeout`, `mcp.route_skipped`, `mcp.origin_refused`, `mcp.audience_refused`, `mcp.fixed_token_auth`. Audit events: `mcp.tool_call`, `mcp.resource_read`.

### Configuration
- `load_config(name="app", *, directory=".", profiles=None, env_prefix="APP_", dotenv=True, defaults=None, environ=None, required=False) -> Config`: reads `.env`, `.env.<profile>`, `app.toml`, `app-<profile>.toml` and prefixed environment variables, then resolves `${...}` placeholders. Raises `ConfigError` (a `ValueError` with `.errors`). See [Configuration](configuration.md).
- `Config`: a read-only mapping with `get("a.b", default)`, `section(prefix)`, `require(*keys)`, `bind(cls, prefix="", *, strict=False)`, `as_dict()`, `flat()`, and `profiles`, `files`, `sources` (dotted key -> file or `env:NAME`).
- `load_dotenv(path=".env", *, override=False, environ=None)`; `cheema.appconfig.parse_dotenv(text, *, environ=None)`, `active_profiles(profiles=None, *, environ=None)`, `bind_settings(cls, data, *, prefix="", strict=False)`.
- `Cheema.from_config(config=None, *, section="cheema", **load_kwargs)`: builds the app from the `[cheema]` table (strict `CheemaSettings` fields) and keeps the config on `app.config`.
- `app.add_config(config=None, **load_kwargs)`, `app.config`.
- `app.add_settings(cls, prefix="", *, strict=False)`: registers a dataclass or pydantic model; every registered class is bound in the `settings` startup step. `app.get_settings(cls)` returns the bound object; `use_settings(cls)` is the matching dependency.
- CLI: `cheema run|dev|worker|openapi|cmd|migrate ... --profile dev,eu` sets `CHEEMA_PROFILE`.

### Feature flags
- `app.features` -> `FeatureFlags` reading the `[features]` table of `app.config`; `app.use_features(flags)` replaces it.
- `FeatureFlags(flags=None, *, config=None, section="features", env_prefix="FEATURE_", environ=None)`: `define(name, default=False, *, description="", rollout=None) -> Feature`, `enabled(name, key=None)` (also `is_enabled`), `set(name, enabled=..., *, rollout=...)`, `clear(name=None)`, `info(name=None)`, `names()`, `require(name, *, key=None, status=404)`. Order: runtime change, `FEATURE_<NAME>`, config, default. An unknown flag is off.
- `require_feature(name, *, key=None, status=404, flags=None)`: a dependency that answers `status` while the flag is off; `key(request)` picks the rollout key.
- `Feature(name, default, description, rollout)`.
- Actuator: `include=[..., "features"]` adds `GET /features`, `GET|POST /features/{name}` (never public). Guide: `docs/feature-flags.md`.

### Startup banner, hooks and commands
- `Cheema(banner=None)`: `None` shows the built-in banner when `CHEEMA_BANNER` is on (set by `cheema run` / `cheema dev`, off with `--no-banner` or any JSON log format; `--banner` or `CHEEMA_BANNER=always` prints it with those too), `False` never, `True` always, a string (text or a file path) or a function of the app. Placeholders: `${app.title}`, `${app.version}`, `${cheema.version}`, `${python.version}`, `${profiles}`, `${pid}`, `${startup.seconds}`.
- `app.after_startup(fn=None, *, background=False)`: runs `fn` (optionally taking the app) after startup handlers, mounts, job workers, brokers and schedulers. Waited for by default, where an error fails startup; with `background=True` errors are logged as `app.after_startup_failed` and the task is cancelled at shutdown.
- `app.command(name=None, *, help=None, startup=True)` and `app.commands`: commands for `cheema cmd [--app APP] [--app-dir DIR] [--factory] [--profile NAMES] [NAME [ARGS...]]`. Parameters without defaults are positional, others `--options` (`--x/--no-x` for `bool`, repeatable for `list[...]`), converted by annotation; `app` gets the app. An `int` result is the exit code; dicts and lists print as JSON. `CLICommand` holds one command. Guide: `docs/startup-and-commands.md`.

### Role and scope checks
- `require_roles(*roles, user=None, claim="roles", any_of=False, status=403, hierarchy=None)`: a dependency returning the user; no user answers 401, a user without the roles answers `status` and logs `auth.forbidden` (and records it when the app has an audit log). `user` is the dependency that finds the user; without it `request.state.user` is used. `claim` may be a dotted path.
- `require_scopes(*scopes, user=None, claim="scope", any_of=False, status=403)`: the same for OAuth2 scopes; with an `oauth2_bearer(...)` user the scopes show in the route's OpenAPI `security`.
- `roles_of(principal, claim="roles") -> set[str]`, `RoleHierarchy(includes).expand(roles)`, `current_principal()` (the user the last check let through in this request). Guide: `docs/access-control.md`.

### Audit events
- `app.audit` -> `AuditLog` (made on first use, memory and logging stores); `app.use_audit(log=None, **kwargs)`.
- `AuditLog(sinks=None, *, mask=(), actor=None, chain=False, chain_key=None)`: `record(action, *, actor=None, target=None, outcome="success", details=None, request=None) -> AuditEvent` (also by calling the log), `record_nowait(...)`, `query(*, action=None, actor=None, outcome=None, since=None, limit=100)` (`action="order.*"` matches a prefix), `audited(action, *, target=None, details=None)` decorator, `info()`, `searchable`. Outcomes: `success`, `failure`, `denied`.
- Stores: `MemoryAuditSink(keep=1000)`, `LoggingAuditSink(level=INFO)`, `JSONLinesAuditSink(path)`, `SQLiteAuditSink(path, *, table="audit_events")` with `prune(days)` and `close()`.
- `AuditEvent`: `action`, `actor`, `target`, `outcome`, `details`, `request_id`, `trace_id`, `ip`, `method`, `path`, `timestamp`, `id`, `time`, `as_dict()`.
- Actuator: `include=[..., "auditevents"]` adds `GET /auditevents?action=&actor=&outcome=&since=&limit=` (never public). Guide: `docs/audit.md`.

### Translations
- `app.add_translations(translations="locales", **kwargs)`, `app.translations`.
- `Translations(directory=None, *, messages=None, default="en", param="lang", cookie="lang")`: `<locale>.json` / `.toml` files; `gettext(key, locale=None, *, count=None, default=None, **values)` (also `t`), `translator(locale)`, `locale_for(request)`, `best_match(wanted)`, `locales`, `keys(locale)`, `missing()`, `reload()`, `install(templates)`.
- `Translator`: `t(key, **values)` (also callable), `locale`. `use_translator(translations=None)`: a dependency giving the request's `Translator`.
- `cheema.i18n.parse_accept_language(header)`, `normalize_locale(value)`. Guide: `docs/translations.md`.

### Migrations
- `app.add_migrations(migrations="migrations", *, run_at_startup=False, **kwargs)`, `app.migrations`.
- `Migrations(directory="migrations", *, database="main", table="schema_migrations")`: `discover()`, `await status()`, `await migrate(to=None)`, `await rollback(to=None, *, steps=1)`, `await validate()`, `await repair()`, `await info()`. Files: `V<n>__<name>.sql` / `.py`, undo in `U<n>__<name>.sql` or after `-- cheema:down`; `-- cheema:no-transaction` runs a file outside a transaction.
- `MigrationError`, `Migration`, `cheema.migrations.split_statements(sql, kind="")`.
- CLI: `cheema migrate [up|down|status|validate|repair] [--to N] [--steps N] [--dir DIR] [--database NAME] [--json] [--app APP]`.
- Actuator: `include=[..., "migrations"]` adds `GET /migrations` (never public). Guide: `docs/migrations.md`.

## 9. Testing Helpers

### `TestClient`

Synchronous test client for app-level testing.

Constructor:

```python
TestClient(app)
```

Request methods:

- `request(method, path, *, headers=None, params=None, json_body=None, json=..., data=None, content=None, files=None, follow_redirects=False)`
- `get`, `post`, `put`, `patch`, `delete`, `head`, `options`
- `dependency_override(original, override)` context manager
- `dependency_overrides({original: override, ...})` context manager
- `override_scope(name="scope")` context manager

### `TestResponse`

- Fields: `status_code`, `headers`, `content`
- Method: `json()`

Example:

```python
from cheema import Cheema, TestClient

app = Cheema()

@app.get("/ping")
async def ping():
    return {"ok": True}

def test_ping():
    client = TestClient(app)
    resp = client.get("/ping")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
```

### `AsyncTestClient`

Async test client with lifespan support and HTTP/WebSocket helpers.

- Async context manager: `async with AsyncTestClient(app) as client: ...`
- HTTP methods: `request`, `get`, `post`, `put`, `patch`, `delete`, `head`, `options`
- WebSocket helper: `await client.websocket_connect(path, *, headers=None, params=None, subprotocols=None)`
- Dependency contexts: `dependency_override(...)`, `dependency_overrides(...)`, `override_scope(...)`

### `MCPTestClient`

Calls an app's MCP endpoint as an agent does (protocol 2026-07-28, with its headers), without a running server.

- `MCPTestClient(app, path="/mcp", *, token=None, headers=None)`; a context manager runs startup and shutdown.
- `list_tools()`, `tool_names()`, `call_tool(name, arguments=None, *, progress=None, answer=None)`, `list_resources()`, `list_resource_templates()`, `read_resource(uri)`, `list_prompts()`, `get_prompt(name, arguments=None)`, `request(method, params=None)`.
- A JSON-RPC error raises `MCPError` (`code`, `message`, `data`, `status`); a route's 4xx or 5xx is a tool result with `isError` set.

### `WebSocketTestSession`

Returned by `AsyncTestClient.websocket_connect(...)`.

- Send: `send_text`, `send_bytes`, `send_json`
- Receive: `receive`, `receive_text`, `receive_json`
- Lifecycle: `close`
- Properties: `accepted`, `closed`, `subprotocol`

### Uploads and redirects in tests

`client.post("/upload", files={"file": ("a.txt", b"hi", "text/plain")}, data={"note": "x"})` sends a multipart form. `follow_redirects=True` follows redirects within the app; one to another host is returned as it is. Both clients take them.

## 10. Job Queue Primitives

### `InMemoryJobQueue`

In-process async queue for background jobs: `InMemoryJobQueue(*, keep_finished=100_000)`. That many succeeded jobs are kept for `get_job()` and idempotency keys; `None` keeps all. Failed jobs are always kept.

- Registration: `register(name, handler)`
- Worker lifecycle: `start(*, workers=1)`, `stop()`, `join(*, timeout=None)`
- Enqueue: `enqueue(name, payload=None, *, delay_seconds=None, run_at=None, retry=None, idempotency_key=None)`
- Inspection: `get_job(job_id)`, `failed_jobs()`, `await replay(job_id)`

### `JobQueue` (durable)

Guide: [Events across workers](events.md#durable-jobs).

- `JobQueue(store=None, *, name="jobs", workers=1, lease_seconds=60, poll_interval=0.5, stop_timeout=30, keep_succeeded=86400)`; `store` defaults to `MemoryJobStore()`
- Stores: `MemoryJobStore()`, `SQLiteJobStore(path="cheema_jobs.db", *, table="cheema_jobs", busy_timeout=5.0)`, `RedisJobStore(url=None, *, client=None, database=None, prefix="cheema:queue", adapter_list="cheema:jobs")`
- Registration: `register(name, handler)` or `@queue.job(name=None)`; handlers ask for `payload`, `job` and `queue` by name
- Enqueue: `await enqueue(name, payload=None, *, delay_seconds=None, run_at=None, retry=None, idempotency_key=None)` returns the job ID
- Inspection: `get_job(job_id)`, `jobs(status="queued", *, limit=100)`, `failed_jobs(*, limit=100)`, `counts()`, `stats()`; `replay(job_id)` queues a failed job again
- Running: `start(workers=None)`, `stop()`, `run_once()`, `run_until_empty(*, timeout=None)`
- Your own store implements `JobStore`; its `claim(worker, lease_until, now, names=None)` takes only jobs named in `names`
- App: `app.add_job_queue(queue, *, workers=True)`, `app.job_queues`; `cheema worker app:app [--queue NAME] [--broker NAME] [--scheduler NAME] [--concurrency N] [--burst]`

### Scheduled jobs

Guide: [Scheduled jobs](scheduling.md).

- App: `@app.every(seconds=None, *, minutes=None, hours=None, days=None, offset=0, name=None, timeout=None, overlap=False, jitter=0, run_on_start=False)`, `@app.cron(expression, *, timezone=None, name=None, timeout=None, overlap=False, jitter=0, run_on_start=False)`; `app.add_scheduler(scheduler=None, *, run=True)` returns the scheduler, `app.schedulers`
- `Scheduler(*, lock=None, name="scheduler", misfire_grace=60.0, shutdown_timeout=30.0)`: `every(...)` and `cron(...)` decorators, `add(fn, trigger, *, name=None, timeout=None, overlap=False, jitter=0, run_on_start=False)`, `remove(name)`, `pause(name)`, `resume(name)`, `await run_now(name)`, `jobs`, `running`, `info()`, `start()`, `stop(timeout=None)`, `connect()`, `close()`
- Triggers: `Every(seconds, *, offset=0)`, `Cron(expression, *, timezone=None)`; `CronExpression(expression, timezone=None).next_after(datetime)`
- Locks: `MemoryLock()`, `SQLiteLock(path="cheema-scheduler.db", *, table="cheema_scheduler_locks")`, `RedisLock(url=None, *, client=None, database=None, prefix="cheema:scheduler")`; your own lock implements `SchedulerLock`: `acquire(key, owner, ttl) -> bool`, `release(key, owner)`
- `ScheduledJob.info()`: `name`, `target`, `trigger`, `paused`, `running`, `next_run`, `last_run`, `last_duration_seconds`, `last_status`, `last_error`, `runs`, `failures`, `skipped`

### Retry, timeout, circuit breaker and bulkhead

Guide: [Retry, timeout and circuit breaker](resilience.md). All work on sync and async functions except `timeout`, which is async only.

- `retry(attempts=3, *, on=Exception, backoff=0.2, multiplier=2.0, max_backoff=10.0, jitter=True, retry_if=None, on_retry=None)`; also `@retry` bare
- `timeout(seconds, *, name=None)`: decorator for `async def` functions and `async with` block; raises `TimeLimitError`
- `CircuitBreaker(name=None, *, failure_threshold=5, reset_timeout=30.0, half_open_calls=1, on=Exception, exclude=(), on_state_change=None)`: decorator, `with` / `async with`, `call(func, *args, **kwargs)`, `state` (`"closed"`, `"open"`, `"half_open"`), `retry_after()`, `reset()`, `info()`
- `Bulkhead(max_concurrent, *, max_wait=0.0, name=None)` and `bulkhead(...)`: decorator, `with` / `async with`, `acquire()`, `await acquire_async()`, `release()`, `active`, `info()`
- `circuit_breakers()` and `bulkheads()`: the named ones still in use, by name
- Errors, all `HTTPError`s: `CircuitOpenError` (503, `Retry-After`, `.circuit`, `.retry_after`), `BulkheadFullError` (503, `Retry-After: 1`, `.bulkhead`, `.max_concurrent`), `TimeLimitError` (504, also a `TimeoutError`, `.seconds`, `.name`)

## 10a. Events, Broadcast, Brokers and CloudEvents

Guide: [Events across workers](events.md).

- App events: `@app.on(pattern)`, `await app.emit(name, data=None, *, wait=False)`, `app.events` (an `EventBus(*, max_pending=10000)` with `on`, `off`, `listeners`, `emit`, `drain(timeout)`, `info()`)
- `Broadcast(backend=None, *, max_queue=1000)`: `connect()`, `disconnect()`, `publish(channel, message)`, `subscribe(channel, *, max_queue=None)` (async context manager), `relay(channel, manager, *, group=None)`, `sse(channel, *, event=None, json_data=False)`, `info()`; backends `MemoryBroadcast()`, `RedisBroadcast(url=None, *, client=None, database=None, prefix="", poll_timeout=1.0)`, `PostgresBroadcast(dsn=None, *, database=None, connect_kwargs=None)`; `app.add_broadcast(broadcast, *, name="main")`, `app.broadcasts`
- Brokers: `@broker.subscriber(source, *, concurrency=1, **options)`, `await broker.publish(target, message, *, headers=None, content_type=None, **options)`, `start()`, `stop()`, `info()`; `app.add_broker(broker, *, consume=True)`, `app.brokers`
  - `RabbitMQBroker(url="amqp://guest:guest@localhost/", *, name=None, prefetch=10, exchange_type="topic", durable=True, connect_kwargs=None, stop_timeout=30.0)`; subscriber options `exchange`, `routing_key`, `arguments`, `requeue`; publish option `exchange`. `durable=False` needs a server that permits `transient_nonexcl_queues`; current RabbitMQ versions refuse such queues by default
  - `SQSBroker(*, name=None, region_name=None, endpoint_url=None, wait_seconds=20, batch_size=10, visibility_timeout=None, unwrap_sns=True, session_kwargs=None, stop_timeout=30.0, **client_kwargs)`; publish options `delay_seconds`, `message_group_id`, `deduplication_id`
  - `SNSBroker(*, name=None, region_name=None, endpoint_url=None, topic_arn_prefix=None, session_kwargs=None, **client_kwargs)`; publish only, options `subject`, `message_group_id`, `deduplication_id`
  - `AzureServiceBusBroker(connection_string=None, *, namespace=None, credential=None, name=None, max_messages=10, max_wait_time=5.0, client_kwargs=None, stop_timeout=30.0)`; subscriber option `subscription`; publish options `topic`, `message_id`, `subject`, `session_id`
- `BrokerMessage`: `body`, `source`, `content_type`, `headers`, `id`, `delivery_count`, `raw`, `text()`, `json()`, `data`
- CloudEvents: `CloudEvent(type, source, data=None, id=..., time=..., subject=None, datacontenttype=None, dataschema=None, specversion="1.0", extensions={})` with `to_http(mode="structured")`, `from_http(headers, body)`, `to_json()`, `from_json()`, `to_dict()`, `from_dict()`, `validate()`; `CloudEventResponse(event, *, mode="structured", status=200, headers=None, background=None)`; `read_cloud_event` as a dependency

### Retry and records

- `RetryPolicy(max_retries=0, base_delay=1.0, backoff=2.0, max_delay=60.0, jitter=0.0)`
- `JobRecord(id, name, payload, run_at, status, attempts, result, error, idempotency_key, ...)`

### External queue adapters

- `CeleryQueueAdapter(celery_app)`
- `RQQueueAdapter(rq_queue)`: delays and schedules need `rq worker --with-scheduler`
- `RedisQueueAdapter(redis_client, *, list_name="cheema:jobs")`

## 11. Extension and Integration APIs

### Extension helpers (`cheema.extensions`)

- `CheemaExtension` protocol (`name`, `setup(app)`)
- `ExtensionRegistry(auth_providers, telemetry_exporters, cache_backends)`
- `register_extension_hook(app, hook)`
- `run_extension_hooks(app, event, **kwargs)`
- `setup_extension(extension, app)`

### Integration bridges (`cheema.integrations`)

- SQLAlchemy:
  - `create_sqlalchemy_engine(url, **kwargs)`
  - `register_sqlalchemy(app, url, *, engine_key="db_engine", session_factory_key="db_session_factory", create_engine_fn=None, sessionmaker_fn=None, async_=None, session_kwargs=None, **engine_kwargs)`: an async driver in the URL, or `async_=True`, creates an `AsyncEngine` and `async_sessionmaker` (`expire_on_commit=False` by default); the engine is disposed at shutdown.
  - `is_async_url(url)` (in `cheema.integrations.sqlalchemy`)
  - `make_sqlalchemy_session_dependency(*, session_factory_key="db_session_factory", commit_on_exit=False, offload=None)`: yields a session; on the way out it rolls back if the handler or dependency failed, commits when `commit_on_exit` is set (rolling back if the commit fails), and always closes the session. Those blocking calls run in a worker thread so they don't stall the event loop. `offload=False` keeps them on the loop thread; by default they stay there only for an engine that keeps one connection per thread, such as SQLite `:memory:`. Async sessions are awaited.
- Auth starter helpers:
  - `AuthContext`
  - `build_bearer_guard(*, header_name="authorization", token_parser=None)`: pass `token_parser`, which checks the token and returns its claims; without it any token is accepted as `"anonymous"`
  - `build_scope_guard(auth_dep, *, required_scopes=None)`
- Pagination/filtering:
  - `PageParams`
  - `parse_pagination`: a dependency that reads `page`, `size`, `offset`, `limit`, `sort` and `order` from the query string and returns `PageParams`. `default_size` (20) and `max_size` (100) are set by the app: `Depends(functools.partial(parse_pagination, max_size=500))`. Use `page` with `size`, or `offset` with `limit`
  - `apply_pagination(items, params)`
  - `apply_sorting(items, *, sort, order="asc")`: items without a value come last (first with `order="desc"`), and an unknown field leaves the order as it is. Check `sort` against a list of your own if some fields should not be sortable
  - `apply_filters(items, filters)`
- Settings bridge:
  - `load_pydantic_settings(settings_cls, **kwargs)`
  - `settings_dependency(settings_cls, *, cache=True, **kwargs)`

## 12. Published Docs

The published docs are at https://pycheemaapi.devconsole.org/
