# Logging and caching

New in 1.1.0. Everything here is in the standard library: no extra installs.

## Logging

### Turn it on

```python
from cheema import Cheema

app = Cheema(title="orders", version="2.3.0", log_format="json")
```

`log_format=` does two things:

1. Sends every log line in the process (yours and your libraries') to stdout as one JSON object per line.
2. Adds an access log line for every request, with the request ID and trace ID on every line written while the request runs.

Pass `access_log=False` to keep the IDs but drop the access lines. `log_level=` sets the level (default `INFO`).

With `Cheema.from_env()` the same settings come from the environment (an app made with `Cheema()` doesn't read them):

| Variable | Meaning |
|---|---|
| `CHEEMA_LOG_FORMAT` | `json`, `datadog`, `newrelic`, `gelf`, `cloudwatch`, `gcp`, `azure` or `otel` |
| `CHEEMA_LOG_LEVEL` | `DEBUG`, `INFO`, `WARNING`, ... |
| `CHEEMA_ACCESS_LOG` | `true` / `false` |

Run uvicorn or `cheema run` with `--no-access-log` so you don't get two access lines per request.

With no `log_format=`, py-cheema-api prints nothing: its loggers have a `NullHandler`, as libraries should. The one exception is [production mode](production.md): when nothing else would write its security findings, they are printed to standard error.

### What a line looks like

```python
import logging
log = logging.getLogger("orders")

@app.post("/orders")
async def create_order():
    log.info("order created", extra={"order_id": 17})
    return {"id": 17}
```

```json
{"timestamp": "2026-12-15T21:04:11.532Z", "level": "INFO", "logger": "orders", "message": "order created",
 "service": "orders", "request_id": "9f1c...", "trace_id": "0af7651916cd43dd8448eb211c80319c",
 "span_id": "5d1e3b1a2c4f6a7b", "order_id": 17}
```

Fields passed with `extra=` are added to the line. Exceptions logged with `log.exception(...)` get an `error` object with `kind`, `message` and `stack`. NaN and Infinity are written as `null`.

### Request and trace IDs

- The request ID comes from the `x-request-id` header if the caller sent one, otherwise a new one is made. `RequestIDMiddleware` and the access log share the same ID. Its `header_name` and `generator` win over the ID the access log made up.
- A W3C `traceparent` header continues the caller's trace: lines carry its trace ID, and the caller's span becomes the parent. Without one, each request starts a new trace.
- If OpenTelemetry is installed and a span is active, its trace and span IDs are used instead.
- `get_trace_context()` returns the current `TraceContext` (with `.traceparent()` to pass on to services you call).

### Access log

One line per request on the `cheema.access` logger, with an `http` object: method, path, query, route template (`/static/{path}` for static files; with the prefix for mounted apps), status code, duration in milliseconds, response size, client IP, user agent and protocol. 5xx responses are logged at `ERROR`, so setting `cheema.access` to `WARNING` keeps server errors and drops the rest. Unhandled exceptions are also logged on `cheema.error` with their traceback.

Values of query parameters that usually carry secrets (`token`, `access_token`, `password`, `secret`, `code`, `key`, `api_key`, `signature`, `session` and a few more) are written as `***`. Pass your own list with `LoggingMiddleware(redact_query=[...])`, or `redact_query=()` to log every value.

For more control, add the middleware yourself:

```python
from cheema import LoggingMiddleware

app.use_asgi(LoggingMiddleware(skip_paths=["/health"], request_id_header="x-correlation-id"))
```

### Vendor presets

`log_format=` picks field names that each service reads without extra setup:

| Preset | Made for | Notable fields |
|---|---|---|
| `json` | anything | `timestamp`, `level`, `logger`, `message`, `trace_id`, `span_id` |
| `datadog` | Datadog | `status`, `dd.trace_id`/`dd.span_id` (decimal, for log and trace correlation), `dd.service`/`env`/`version`, standard `http.*` and `network.client.ip`, `duration` in ns |
| `newrelic` | New Relic | epoch-ms `timestamp`, `trace.id`, `span.id`, `entity.name`, `hostname`, `error.class` |
| `gelf` | Graylog | GELF 1.1: `short_message`, `full_message`, syslog `level`, extra fields, `static_fields` included, prefixed with `_` |
| `cloudwatch` | AWS CloudWatch | same as `json`, which Logs Insights reads directly |
| `gcp` | Google Cloud Logging | `severity`, `logging.googleapis.com/trace` (with `project=` or `GOOGLE_CLOUD_PROJECT`), `spanId`, `httpRequest` |
| `azure` | Azure Monitor | `operation_Id`, `operation_ParentId`, `cloud_RoleName`, Application Insights levels |
| `otel` | OpenTelemetry collectors | `severity_number`, `body`, `attributes` with semantic-convention keys, `resource` |

Service name, version and environment come from `Cheema(title=, version=)`, or from `DD_SERVICE` / `OTEL_SERVICE_NAME`, `DD_VERSION` and `DD_ENV`.

To configure logging without an app (a worker, a script):

```python
from cheema import configure_logging

configure_logging("gcp", level="INFO", service="billing-worker", project="my-project")
```

Calling it again replaces the handler it installed rather than adding a second one. `root=False` limits it to the `cheema` loggers.

### Named application events

```python
app.log_event("order.created", order_id=17, total=42.5)
```

Events go to the `cheema.events` logger with an `event` field, so you can search and alert on them by name. py-cheema-api logs these itself:

| Event | Level | When |
|---|---|---|
| `app.startup` / `app.shutdown` | INFO | lifespan start and end |
| `app.startup_failed` | ERROR | a startup handler raised |
| `rate_limit.exceeded` | WARNING | `RateLimitMiddleware` returned 429 |
| `csrf.rejected` | WARNING | `CSRFMiddleware` rejected a request |
| `job.failed` | ERROR | a job used up its retries |
| `job.no_handler` | WARNING | a job is due whose name no worker here knows; it waits |
| `job.lease_not_renewed` | WARNING | a `JobQueue` worker couldn't extend the lease of a running job |
| `job.result_dropped` | WARNING | a job's result can't be stored as JSON |
| `job.redis_scripts_refused` | WARNING | Redis refused a `RedisJobStore` script, so a job moves in several steps |
| `broadcast.connection_lost`, `broadcast.reconnect_failed` | WARNING | `PostgresBroadcast` lost its connection, or a try to get it back failed |
| `broadcast.reconnected` | INFO | `PostgresBroadcast` is connected again |
| `broker.unroutable` | WARNING | RabbitMQ dropped a message, because its queue doesn't exist |
| `broker.declare_failed` | WARNING | a RabbitMQ queue couldn't be declared when the broker connected |
| `broker.extend_failed` | WARNING | SQS or Service Bus refused more time for a running handler |
| `broker.visibility_unknown` | WARNING | SQS didn't give the queue's visibility timeout |

`log_event()` does the same outside an app.

## Caching

### Cache a route

```python
@app.get("/products/{pid}", cache=60)
async def product(pid: int):
    ...
```

`cache=` takes seconds, `True` (60 seconds) or a `RouteCache` for more options. Only GET and HEAD routes can be cached. While the entry is fresh, the handler is skipped and the stored response is sent. Dependencies still run on every request, and so do the background tasks they add, so auth checks on the route keep working.

Every cached response gets an `ETag`. A request with a matching `If-None-Match` gets `304 Not Modified` with no body, if the reply was a 2xx.

```python
from cheema import RouteCache

@app.get(
    "/catalog",
    cache=RouteCache(
        ttl=300,
        vary=("accept-language",),           # separate entries per language
        cache_control="public, max-age=60",  # or True for "max-age=<ttl>"
        tags=("catalog",),                   # or a function of the request
    ),
)
async def catalog():
    ...
```

What is **not** cached:

- requests with an `Authorization`, `Cookie` or API key header (`x-api-key`, or one given to `api_key_auth()`), since their answers are usually per user (set `skip_authorized=False` with a `key` or `vary` that names the user if you want per-user entries; a `vary` that names the API key header is enough by itself)
- responses other than 200 (change with `statuses=`). An error the handler raises is never stored, whatever `statuses` says: return a response to have it cached
- replies whose handler changed the session, or that hold the visitor's CSRF token
- responses with `Set-Cookie`, `Cache-Control: no-store` or `private`, or `Vary: *`
- streaming responses and responses with background tasks of the handler

A `Vary` header set by the handler is respected: entries are kept per value of those headers.

The cache key is the method, host, path and the query string sorted by parameter name. If the response depends on something else, pass `key=` (a function of the request) or don't cache the route. Headers and cookies that dependencies set through `response: Response` are added to cached answers too.

### Clear by tag

```python
@app.get("/products/{pid}", cache=RouteCache(ttl=300, tags=lambda r: ["products", f"product:{r.path_params['pid']}"]))
async def product(pid: str): ...

@app.put("/products/{pid}")
async def update_product(pid: str):
    ...
    await app.cache.invalidate(tag=f"product:{pid}")
```

`invalidate()` also takes `tags=[...]` or `prefix="..."` and returns how many entries it removed.

### Cache any async function

```python
from cheema import cached

@cached(ttl=300, tags=["prices"])
async def exchange_rate(currency: str) -> float:
    ...

await exchange_rate("EUR")               # runs once, then served from the cache
await exchange_rate.invalidate("EUR")    # forget one result
await exchange_rate.cache_clear()        # forget all of them
```

Concurrent calls with the same arguments share one call. Exceptions are not cached. `key=` replaces the default key (built from the arguments) and `namespace=` replaces the function's dotted name in it.

- `exchange_rate("EUR")` and `exchange_rate(currency="EUR")` are the same entry.
- The key uses the arguments' `repr`. An object without one of its own (most classes, so also `self`) has its own results while it lives, in this process; use `key=` to share them between workers. A large numpy array or DataFrame prints shortened, so two different ones can look the same: give `key=` for those.
- Functions made by one function are kept apart when they use its variables; `namespace=` makes them share.

### Where entries live

Routes and `@cached` use `app.cache`, which defaults to one in-memory `MemoryCache` shared by the process (`cheema.cache.default_cache`). Pass `Cheema(cache=...)` or `@cached(cache=...)` to use another store. Any object with async `get`, `set`, `delete` and `invalidate` methods (the `CacheBackend` protocol) works, so a Redis-backed store can be dropped in.

Entries are per process. With several workers, each one has its own cache.
