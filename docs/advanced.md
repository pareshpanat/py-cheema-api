# py-cheema-api Advanced

## Routing and architecture
- Split domains with `APIRouter`
- Compose apps via `include_router(...)`
- Dependency scopes: app-level `Cheema(..., dependencies=[...])`, router-level `APIRouter(..., dependencies=[...])`, route-level `@app.get(..., dependencies=[...])`, and include-time `include_router(..., dependencies=[...])`
- Mount sub-apps with `app.mount("/v2", other_app)`
- Use host-based dispatch with `app.mount_host("*.example.com", app)`
- Version an API with `app.include_version("v1", router, deprecated=..., sunset=...)` to serve `/v1` and `/v2` side by side
- Build links from route names with `app.url_path_for(...)` / `request.url_for(...)` instead of hard-coding paths
- Render HTML with the optional `Jinja2Templates` helper (`[templates]` extra)
- Opt in to RFC 9457 problem-details errors with `Cheema(problem_details=True)`

## Data handling
- Multipart form/file parsing with limits
- Upload spooling and hardening controls
- Custom JSON encoders (`app.json_encoder(...)`)

## Runtime features
- Streaming responses and background tasks
- Conditional/range file serving
- WebSocket routes with dependency injection; their `BackgroundTasks` run after the handler ends, unless it failed
- ConnectionManager for groups and broadcast
- Request/app mutable state via `request.state` and `app.state`
- Lifespan resource registration with cleanup (`app.add_state_resource(...)`)
- App state dependency helpers (`app.state_dependency(...)`, `app_state_dependency(...)`)
- `@retry`, `@timeout`, `CircuitBreaker` and `@bulkhead` around calls to other services (see [Retry, timeout and circuit breaker](resilience.md))

## Security
- API key / Basic / Bearer / JWT / OAuth2 dependencies
- Gates (`auth=`, `docs_auth=`) for mounted apps, the docs pages and ops endpoints (see [Role and scope checks](access-control.md#gates-auth))
- WS token/JWT helpers
- Trusted host and session middleware

## OpenAPI customization
- Route-level metadata: `deprecated`, `callbacks`, `webhooks`, `examples`, `openapi_extra`
- App-level schema hooks:
  - `app.set_openapi_extension("x-...", value)`
  - `@app.openapi_transform`
- Optional Pydantic v2 request/response + schema integration when installed (`pip install "py-cheema-api[pydantic]"`)
- WS docs extensions:
  - `x-cheema-websockets`
  - `x-cheema-websocket-conventions`

## Observability
- Request IDs and context propagation
- Structured logging hook middleware
- Metrics hook middleware + Prometheus endpoint
- Tracing hooks and OpenTelemetry-compatible adapter
- JSON logs with vendor presets, trace IDs on every line and named events: see [Logging and Caching](logging-and-caching.md)

## Databases
- `app.add_database()` with SQLite built in, and Postgres, MySQL, SQL Server, Oracle, Redis, MongoDB, Databricks SQL, Snowflake, BigQuery, DuckDB, DynamoDB, Cosmos DB and Firestore as extras
- `use_database()` for a connection per request, optionally inside a transaction
- Readiness route, query stats, slow-query log and async SQLAlchemy sessions
- Details: [Databases](databases.md)

## Events across workers
- App events with `@app.on()` and `app.emit()`
- `Broadcast` channels on Redis or Postgres, relayed to WebSockets or streamed as SSE
- Durable `JobQueue` on SQLite or Redis, with leases, a dead-letter list and `cheema worker`
- Scheduled jobs on intervals and cron lines, once across workers (see [Scheduled jobs](scheduling.md))
- RabbitMQ, SQS, SNS and Azure Service Bus brokers, CloudEvents, and a FastStream recipe for Kafka and NATS
- Details: [Events across workers](events.md)

## Actuator ops endpoints
- `app.add_actuator("/actuator", include=[...], auth=...)` for ops endpoints
- Health with liveness and readiness groups, info, metrics, Prometheus, loggers, env, thread dump, mappings, startup, scheduled tasks, circuit breakers and status
- Health only by default; sensitive endpoints refuse to start without `auth`; `port=` serves them on an internal port
- `app.availability` and `app.set_availability()` for probes; readiness drops when shutdown begins
- `include=[..., "admin"]` adds a dashboard page that costs nothing while closed
- Details: [Actuator](actuator.md)

## Profiles and config files
- `app.toml` plus `app-<profile>.toml`, picked with `CHEEMA_PROFILE` or `cheema run --profile dev`
- `.env` and `.env.<profile>` files, `APP_DATABASE__POOL__SIZE`-style overrides and `${...}` placeholders
- `app.add_settings(DatabaseSettings, "database")` binds a dataclass or pydantic model and stops startup on a bad value
- Details: [Configuration](configuration.md)

## Data and dashboards
- `CSVResponse`, `NDJSONResponse` and `JSONArrayResponse` stream rows; `table_response()` lets `?format=` or `Accept` choose
- Handlers can return pandas, polars, pyarrow, DuckDB or DB-API cursor results as they are
- `app.mount(..., auth=...)` and `login_required()` put the session login in front of mounted apps
- `mount_streamlit()` serves a Streamlit dashboard under the API
- Details: [Data and dashboards](data-and-dashboards.md)

## Caching
- Per-route response caching with `cache=` on GET routes, `ETag`/`304`, `Vary` and tags
- `@cached` for async functions, cleared by key, tag or all at once
- Details: [Logging and Caching](logging-and-caching.md)

## Testing workflows
- Sync test surface: `TestClient`
- Async test surface: `AsyncTestClient` for async HTTP tests
- WebSocket tests: `await client.websocket_connect(...)` returning `WebSocketTestSession` with send/receive helpers

## Background jobs
- `InMemoryJobQueue` for in-process async workers
- Retry and backoff policy via `RetryPolicy`
- Delay/schedule support (`delay_seconds` / `run_at`)
- Idempotency keys on enqueue
- Adapter hooks for Celery/RQ/Redis queue bridges; RQ delays and schedules need `rq worker --with-scheduler`
