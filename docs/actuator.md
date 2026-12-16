# Actuator: ops endpoints

`app.add_actuator()` adds a set of ops endpoints under one path, in the manner of Spring Boot
Actuator. It needs nothing beyond the standard library and reuses what the app already knows:
its databases, job queues, brokers, the status payload and `PrometheusMiddleware`.

```python
from cheema import Cheema, Request

app = Cheema(title="shop", version="2.3.0")


def ops_only(req: Request) -> bool:
    return req.headers.get("authorization") == "Bearer " + OPS_TOKEN


app.add_actuator(
    "/actuator",
    include=["health", "info", "metrics", "prometheus", "loggers", "env", "threaddump", "mappings", "startup"],
    auth=ops_only,
    info={"build": {"commit": GIT_SHA}},
)
```

With no arguments, `app.add_actuator()` serves `/actuator/health` only, much as Spring Boot
exposes only `health` over HTTP by default.

## Endpoints

| Endpoint | What it returns | Public by default |
| --- | --- | --- |
| `GET /actuator` | Links to every included endpoint | yes |
| `GET /actuator/health` | `{"status": "UP"}` (200) or `DOWN` / `OUT_OF_SERVICE` (503); components when authorized | yes |
| `GET /actuator/health/liveness` | Whether the app is working at all; ignores databases | yes |
| `GET /actuator/health/readiness` | Whether it should get traffic: databases, your checks, and readiness state | yes |
| `GET /actuator/info` | App title and version, cheema and Python versions, OS, pid, plus your `info=` | yes |
| `GET /actuator/metrics` | CPU time, memory, threads, open files, GC, uptime, in-flight and per-route HTTP stats, databases, job queues, brokers | no |
| `GET /actuator/prometheus` | `PrometheusMiddleware`'s output (when installed) plus process metrics, in Prometheus text format | no |
| `GET /actuator/loggers` | Every logger with its configured and effective level | never |
| `GET /actuator/loggers/{name}` | One logger (`ROOT` for the root logger) | never |
| `POST /actuator/loggers/{name}` | Change a level while the app runs: `{"configuredLevel": "DEBUG"}`, or `null` to clear it; answers 204 | never |
| `GET /actuator/env` | Environment variables with secrets masked, the active profiles, and with `app.config` set, the config files read and each key with the file or variable it came from (see [Configuration](configuration.md)) | never |
| `GET /actuator/threaddump` | The stack of every thread and every asyncio task | never |
| `GET /actuator/mappings` | Routes with their handler, plus mounts, static mounts and host mounts | no |
| `GET /actuator/startup` | When startup began and ended, and how long each step took | no |
| `GET /actuator/status` | The same payload as `add_status_route()` | no |

`include="*"` turns every endpoint on. All answers carry `Cache-Control: no-store`, and none
appear in the OpenAPI document.

## Who can see what

- `auth` is called with the `Request`, sync or async, exactly like the status route's gate:
  return `False` (401) or raise `HTTPError` to refuse, return a `Response` (such as a redirect)
  to send it instead, and anything else lets the request through.
- Endpoints not listed in `public` (default `("health", "info")`) need `auth`. Including one
  without `auth` raises `ValueError` at setup, so nothing sensitive is opened by mistake.
- `loggers`, `env` and `threaddump` can never be public.
- `show_details` controls health components: `"when_authorized"` (default), `"always"` or
  `"never"`. A caller that fails `auth` still gets the plain status, so load balancers can
  call `/actuator/health` without a token.

## Health

`/actuator/health` combines:

- `livenessState` and `readinessState` (see below)
- `db`: every database added with `readiness=True`, pinged within `health_timeout` seconds
- `diskSpace`: free space at `disk_space_path`, `DOWN` below `disk_space_threshold` bytes (10 MB)
- `ping`, and each of your `health_checks`

```python
async def redis_ok():
    return await redis.ping()

app.add_actuator(health_checks={"redis": redis_ok, "queue": lambda: {"ok": True, "depth": 12}})
```

A check is `DOWN` when it returns `False`, returns a dict with `"ok": False` or
`"status": "DOWN"`, raises, or times out. A returned dict is shown as the check's details.

### Liveness and readiness

Point Kubernetes probes at `/actuator/health/liveness` and `/actuator/health/readiness`. The app
keeps both states:

```python
app.availability                      # {"liveness": "CORRECT", "readiness": "ACCEPTING_TRAFFIC"}
app.set_availability(readiness="REFUSING_TRAFFIC")   # take this instance out of rotation
app.set_availability(liveness="BROKEN")              # ask the orchestrator to restart it
```

Readiness turns to `REFUSING_TRAFFIC` by itself when shutdown begins, so the readiness probe
fails while in-flight requests drain.

## Changing log levels

```bash
curl -X POST localhost:8000/actuator/loggers/cheema.access \
     -H 'authorization: Bearer …' -H 'content-type: application/json' \
     -d '{"configuredLevel": "WARNING"}'
```

Level names are Python's (`CRITICAL`, `ERROR`, `WARNING`, `INFO`, `DEBUG`, `NOTSET`); Spring's
`FATAL`, `WARN`, `TRACE`, `OFF` and `ALL` are accepted too. The change applies to the worker
process that handled the request; with several workers, send it to each or set levels at startup.

## Environment

Values whose name contains `secret`, `passw`, `pwd`, `token`, `key`, `credential`, `auth`,
`private`, `signature`, `cookie`, `session`, `dsn` or `salt` show as `******`, and so does the
password inside any URL (`postgres://app:******@db/shop`). Add your own words with
`env_mask=["internal", "account"]`.

## A separate admin port

```python
app.add_actuator(include="*", auth=ops_only, port=8081)   # host="127.0.0.1" by default
```

With `port=`, the endpoints are served only on that port, by a small standard-library HTTP/1.1
listener that starts and stops with the app, and not on the app's own port. It closes each
connection after one response, refuses chunked bodies and bodies over 1 MB, and is meant for
probes, scrapers and admin calls inside your network, not for public traffic. With several
workers, each tries to bind the port with `SO_REUSEPORT`; where that isn't available, the first
worker gets it and the others log `actuator port not opened` and carry on. `actuator.port` is
the bound port (useful with `port=0` in tests).

## Startup timing

`app.startup_info` (and `/actuator/startup`) reports when startup began, when the app was ready,
and the time spent in each step: state resources, `lifespan=`, startup handlers, mounted apps and
job workers.

## Compared with Spring Boot Actuator

| Spring Boot | py-cheema-api |
| --- | --- |
| `management.endpoints.web.exposure.include` | `include=[...]` or `include="*"` |
| `management.endpoint.health.show-details=when-authorized` | `show_details="when_authorized"` |
| `management.server.port=8081` | `port=8081` |
| Spring Security on actuator endpoints | `auth=` |
| `HealthIndicator` beans | `health_checks={...}` |
| `info.*` properties, `git.properties` | `info={...}` or a function |
| `ApplicationAvailability` | `app.availability`, `app.set_availability()` |
| Spring Boot Admin UI | Not included; Prometheus and Grafana, or any client of these endpoints |
