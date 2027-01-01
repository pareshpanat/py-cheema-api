# Actuator: ops endpoints

`app.add_actuator()` adds a set of ops endpoints under one path. It needs nothing beyond the standard library and reuses what the app already knows:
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

With no arguments, `app.add_actuator()` serves `/actuator/health` only, so nothing else is
reachable until you ask for it.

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
| `POST /actuator/loggers/{name}` | Change a level while the app runs: `{"configuredLevel": "DEBUG"}`, or `null` to clear it; answers 204, or 404 for a logger that doesn't exist yet | never |
| `GET /actuator/env` | Environment variables with secrets masked, the active profiles, and with `app.config` set, the config files read and each key with the file or variable it came from (see [Configuration](configuration.md)) | never |
| `GET /actuator/threaddump` | The stack of every thread and every asyncio task | never |
| `GET /actuator/mappings` | Routes with their handler, plus mounts, static mounts and host mounts | no |
| `GET /actuator/startup` | When startup began and ended, and how long each step took | no |
| `GET /actuator/scheduledtasks` | Every scheduler and its jobs: trigger, next and last run, counts, last error (see [Scheduled jobs](scheduling.md)) | no |
| `GET /actuator/circuitbreakers` | Every named circuit breaker and bulkhead: state, counts, last error (see [Retry, timeout and circuit breaker](resilience.md)) | no |
| `GET /actuator/features` | Every feature flag: on or off, rollout share, and whether the default, config, an environment variable or a change at runtime set it (see [Feature flags](feature-flags.md)) | never |
| `GET /actuator/features/{name}` | One flag | never |
| `POST /actuator/features/{name}` | Change a flag while the app runs: `{"enabled": true}`, `{"rollout": 25}`, or both as `null` to undo the change; answers 204 | never |
| `GET /actuator/auditevents` | Recent audit events, newest first, filtered by `action` (`order.*` for a prefix), `actor`, `outcome`, `since` and `limit` (see [Audit events](audit.md)) | never |
| `GET /actuator/migrations` | Every versioned migration and whether it's applied, pending, changed or missing (see [Versioned SQL migrations](migrations.md)) | never |
| `GET /actuator/status` | The same payload as `add_status_route()` | no |
| `GET /actuator/admin` | A dashboard page (see [Admin dashboard](#admin-dashboard)) | the page holds no data |
| `GET /actuator/admin/data` | The dashboard's summary: app, health, process, HTTP, databases, job queues, brokers | never |

`include="*"` turns every endpoint on. All answers carry `Cache-Control: no-store`, and none
appear in the OpenAPI document.

## Who can see what

- `auth` is called with the `Request`, plain or async, exactly like the status route's gate: return
  `False` (401) or raise `HTTPError` to refuse, return a `Response` (such as a redirect) to send it
  instead, and anything else, `None` included, lets the request through. It may have `Depends()` or
  `Security()` parameters or `yield`. A built-in sign-in helper such as `jwt_auth(...)` refuses when
  it finds nobody. See [Gates](access-control.md#gates-auth).
- Endpoints not listed in `public` (default `("health", "info")`) need `auth`. Including one
  without `auth` raises `ValueError` at setup, so nothing sensitive is opened by mistake.
- `loggers`, `env`, `threaddump`, `features`, `auditevents`, `migrations` and `admin` can never be public.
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

A check is `DOWN` when it returns `False`, returns a dict with `"ok": False` or `"status": "DOWN"`,
raises, or times out. A returned dict is shown as the check's details. Checks run side by side, each
within `health_timeout` seconds (2 by default). A plain function runs in a thread of its own; write
a check `async def` if it needs the event loop or an object tied to the server's thread.

### Liveness and readiness

Point Kubernetes probes at `/actuator/health/liveness` and `/actuator/health/readiness`. The app
keeps both states:

```python
app.availability                      # {"liveness": "CORRECT", "readiness": "ACCEPTING_TRAFFIC"}
app.set_availability(readiness="REFUSING_TRAFFIC")   # take this instance out of rotation
app.set_availability(liveness="BROKEN")              # ask the orchestrator to restart it
```

Readiness turns to `REFUSING_TRAFFIC` by itself when shutdown begins. With `port=` (below) it does
so as soon as the process gets SIGTERM or SIGINT, so a probe on that port fails while in-flight
requests drain. On the app's own port, servers such as uvicorn stop taking connections first, so a
probe there can't connect.

## Changing log levels

```bash
curl -X POST localhost:8000/actuator/loggers/cheema.access \
     -H 'authorization: Bearer …' -H 'content-type: application/json' \
     -d '{"configuredLevel": "WARNING"}'
```

Level names are Python's (`CRITICAL`, `ERROR`, `WARNING`, `INFO`, `DEBUG`, `NOTSET`);
`FATAL`, `WARN`, `TRACE`, `OFF` and `ALL` are accepted too. The change applies to the worker
process that handled the request; with several workers, send it to each or set levels at startup.

## Environment

Values whose name contains `secret`, `passw`, `pwd`, `token`, `key`, `credential`, `auth`,
`private`, `signature`, `cookie`, `session`, `dsn`, `salt`, `passphrase`, `webhook`, `bearer` or
`apikey` show as `******`. So do names with `pat`, `sk`, `rk`, `jwt`, `pem`, `otp`, `pin`, `cred`,
`creds`, `hmac`, `cert` or `certificate` as a whole part (`GITHUB_PAT`, `STRIPE_SK`), values in a
well-known token format (GitHub, GitLab, Stripe, Slack, AWS, Google, npm and OpenAI-style keys, JWTs
and PEM private keys) whatever their name, and every password or secret-named parameter inside a URL
(`postgres://app:******@db/shop`), also in lists, tables and `name=value` text. Add your own words
with `env_mask=["internal", "account"]`.

## A separate admin port

```python
app.add_actuator(include="*", auth=ops_only, port=8081)   # host="127.0.0.1" by default
```

With `port=`, the endpoints are served only on that port, by a small standard-library HTTP/1.1
listener that starts and stops with the app, and not on the app's own port. It closes each
connection after one response, refuses chunked bodies and bodies over 1 MB, and is meant for probes,
scrapers and admin calls inside your network, not for public traffic. With several workers, each
tries to bind the port with `SO_REUSEPORT`; where that isn't available, the first worker gets it and
the others log `actuator port not opened` and carry on. `actuator.port` is the bound port (useful
with `port=0` in tests). `auth` sees your app as `req.app` there too, but there is no session: use a
token.

## Admin dashboard

```python
app.add_actuator(
    include=["health", "metrics", "loggers", "env", "mappings", "startup", "threaddump", "admin"],
    auth=ops_only,
)
```

`/actuator/admin` is a small dashboard built into the app
and served from the standard library: one HTML page of about 22 KB with its own CSS and script,
no build step, no CDN and no extra packages. It has an overview (status, uptime, CPU, memory,
threads, open files, requests, server errors and the busiest routes, with charts of the last 60
refreshes) and a tab for each other endpoint you include: health components, metrics, loggers
(with a level picker that changes them while the app runs), environment and config with
secrets masked, routes, startup steps, scheduled jobs, circuit breakers, feature flags (with On, Off and Undo
buttons), audit events, migrations and a thread dump.

The page itself is a fixed shell with no data in it. Everything it shows comes from
`/actuator/admin/data` and the other endpoints, which keep their `auth` check. The browser
sends the session cookie it already has, so cookie or Basic auth works as is; for a Bearer
token, the page asks for it and keeps it in the tab's `sessionStorage` until the tab closes.
The page is served with a strict Content Security Policy (only its own inline style and script,
fetches only from its own origin, no framing).

### Memory and CPU

The dashboard is built so that an open page costs next to nothing and a closed one costs
nothing:

- **Closed:** it starts no thread, no task and no middleware, and collects nothing. It holds
  two small cached results at most.
- **Open:** the overview asks for one summary every `admin_refresh` seconds (5 by default; the
  page offers 2, 5, 10 or 30). Other tabs load once when opened, and a thread dump is taken
  only when you press the button.
- **Hidden or idle:** the page stops asking while its tab is hidden, and pauses after 30
  minutes without a mouse or key press.
- **Many viewers:** one summary is built at most once a second and shared by every open page,
  and health checks (such as database pings) run at most once every `admin_health_ttl`
  seconds (10 by default).
- **Bounded:** the charts keep 60 points in the browser; the server keeps no history. The
  busiest-routes list is capped at 10.

`benchmarks/bench_admin.py` measures this and CI fails if it grows. A run on Python 3.13:

| Measure | Result | CI limit |
| --- | --- | --- |
| Threads, tasks or middleware added with the page closed | 0 | 0 |
| Memory to install it | about 500 KB | 512 KB |
| Page size | 22 KB | 32 KB |
| Summary size | about 1.3 KB | 16 KB |
| CPU per summary (95th percentile) | about 0.3 ms | 5 ms |
| One viewer at the default 5 s refresh | about 0.005% of one core | 0.1% |
| Ten viewers at 2 s | about 0.08% of one core | 0.5% |
| Memory growth after 2,000 refreshes | 10 to 35 KB | 256 KB |

Request counts and timings come from `PrometheusMiddleware`; without it, the page shows the rest
and says how to add them.

## Startup timing

`app.startup_info` (and `/actuator/startup`) reports when startup began, when the app was ready,
and the time spent in each step: state resources, `lifespan=`, startup handlers, mounted apps and
job workers.
