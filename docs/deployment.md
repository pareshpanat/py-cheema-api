# py-cheema-api Deployment

## Runtime baseline
- Python 3.11+
- ASGI server: `uvicorn` (or equivalent)
- Reverse proxy (Nginx/Traefik/Cloud LB) recommended

## Running the app

`cheema` is installed with the package; serving needs uvicorn (`pip install "py-cheema-api[server]"`).

```bash
cheema dev main:app                 # development: 127.0.0.1:8000, reload on file changes
cheema run main:app --workers 4     # production: 0.0.0.0:8000, no reload
python -m cheema run main:app       # same, without the console script
```

- The app argument is `module:attribute`; leave it out and `main.py`, `app.py` or `api.py` (attribute `app`) is used if it exists.
- Options: `--host`, `--port`, `--workers`, `--log-level`, `--access-log/--no-access-log`, `--root-path`, `--proxy-headers/--no-proxy-headers`, `--app-dir`, `--factory`, `--profile`, `--banner/--no-banner`, `--production`.
- `--root-path /api` is for a proxy that serves the app under `/api` and takes that off before it passes the request on. Write your routes without it (`/items`, not `/api/items`): URLs, redirects and the docs pages add it.
- Reload is stdlib-only: a supervisor polls file changes and restarts the server process. Tune it with `--reload-dir`, `--reload-include` (default `*.py`), `--reload-exclude` and `--reload-interval` (seconds, default 0.5). If the app fails to start (for example a syntax error), the supervisor waits for the next change and tries again.
- `--reload` can't be combined with `--workers`.
- Running uvicorn directly (`uvicorn main:app`) still works the same as before.
- `cheema openapi main:app > openapi.json` writes the OpenAPI document without starting a server (options: `--app-dir`, `--factory`, `--output`/`-o`, `--indent`; `0` for compact JSON). `cheema --version` prints the installed version.

## Production startup
- Turn production mode on with `CHEEMA_ENV=production`, a `prod` profile or `cheema run --production`: the app logs a warning with the fix for each unsafe setting. `SecurityPolicy.strict()` makes it refuse to start instead, require auth on every route unless `@public`, and add security headers. Run `cheema security main:app` in CI. See [Production mode](production.md).
- Use multiple workers based on CPU and latency profile
- Set explicit timeout/body/concurrency limits in `Cheema(...)`
- Enable health checks via lightweight route (`/ping`)

## Container guidance
- Keep image minimal and pinned
- Install app with wheel/sdist artifact in CI
- Run as non-root
- Expose only required port

## Security deployment
- Set `CHEEMA_ALLOWED_HOSTS=api.example.com` so production mode adds a host check, or add `TrustedHostMiddleware` yourself
- Enforce HTTPS at edge
- Use secure cookie settings in `SessionMiddleware`
- Rotate JWT keys and secrets

## Readiness checks
- Add `app.add_readiness_route("/ready")` and point your load balancer or Kubernetes readiness probe at it: it answers 503 while a database is down
- Keep the liveness probe on a route that doesn't touch the database, so a database outage doesn't restart every worker

## Observability deployment
- With `Cheema.from_env()`, set `CHEEMA_LOG_FORMAT` to your log service's preset (`datadog`, `newrelic`, `gelf`, `cloudwatch`, `gcp`, `azure`, `otel` or `json`); otherwise pass `Cheema(log_format=...)`. Run uvicorn or `cheema run` with `--no-access-log` so each request is logged once
- Add `RequestIDMiddleware`
- Configure structured log sink via hook
- Enable metrics hooks and optional Prometheus endpoint
- Wire tracing middleware to existing telemetry backend

## CI/CD release flow
- CI gates: lint/test/build/twine check
- Tag release: `vX.Y.Z`
- Publish via trusted publishing workflow
- Auto-create draft changelog and release notes from merged PR labels
