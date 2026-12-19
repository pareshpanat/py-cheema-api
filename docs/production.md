# Production mode

Production mode makes an app secure by default. When it is on, the app:

1. **Denies by default.** Every route needs an auth check unless you mark it public, so a
   forgotten check stops the app instead of leaving a route open.
2. **Refuses unsafe settings at startup** and says exactly what to change: weak or well-known
   secrets, CORS open to every website, API docs without `docs_auth`, an MCP endpoint
   without `auth`, and debug or development settings.
3. **Adds protections:** browser security headers on every response, `Cache-Control: no-store`
   on replies to signed-in requests, and a host check when you list your hosts.

Attackers now scan the internet with AI tools and try weak settings within hours of an app
going live, and many apps are written with AI help that skips security setup. Production mode
makes the safe setup the one you get without asking.

The checks run once, when the app starts, so requests cost nothing extra. Apps that aren't in
production mode behave exactly as before.

## Turning it on

Production mode is on when any of these holds, checked in this order:

| Setting | Example |
|---|---|
| `Cheema(production=True)` (`False` turns it off whatever the environment says) | `app = Cheema(production=True)` |
| `CHEEMA_ENV` is `production` or `prod` (any other value turns it off) | `CHEEMA_ENV=production cheema run main:app` |
| An active config profile is `prod` or `production` | `CHEEMA_PROFILE=prod`, `cheema run --profile prod` |

`cheema run main:app --production` sets `CHEEMA_ENV=production` for you. `app.production` tells
you whether it is on.

## Before you deploy: `cheema security`

```bash
cheema security main:app
```

prints what production mode would refuse and warn about, whatever environment you run it in, and
exits with code 1 when it would refuse to start. Run it in CI to catch a new open route before it
ships. In code, `app.security_report()` returns the same findings.

## Deny by default

These count as an auth check on a route:

- `jwt_auth`, `api_key_auth`, `bearer_auth`, the `oauth2_*` helpers, `websocket_token_auth`
  and `websocket_jwt_auth`, on the route or anywhere in its dependencies;
- `require_roles(...)` and `require_scopes(...)`;
- dependencies on the app (`Cheema(dependencies=[...])`) or a router (`APIRouter(dependencies=[...])`);
- your own dependency, or an auth middleware that covers every route, marked with `@auth_check`;
- a `Cheema` app mounted under another with `app.mount(prefix, child, auth=...)`.

Mark routes that are meant to be open with `@public`, above or below the route decorator:

```python
from cheema import Cheema, Depends, auth_check, jwt_auth, public

app = Cheema(production=True, docs_auth=admin_only)
user = jwt_auth(os.environ["JWT_SECRET"])

@app.get("/health")
@public
async def health():
    return {"ok": True}

@app.get("/orders")
async def orders(me=Depends(user)):
    ...

@auth_check
async def session_user(request):  # your own check
    ...
```

or list path patterns: `SecurityPolicy(public_paths=["/health", "/public/*"])`.

The framework's own routes are already covered: actuator endpoints check their own `auth`,
`add_readiness_route()` is open (it only says up or down), `add_status_route(auth=...)` checks
its gate, and the MCP endpoint checks its `auth` (an MCP endpoint without one is reported on
its own). `add_status_route()` without `auth` is reported, because it shows the app's routes and
middleware to everyone. Static files from `mount_static()` are treated as public. Mounted apps
without `auth=` get a warning, since they may check access themselves.

## What the startup check refuses

| Code | Refused when | Fix |
|---|---|---|
| `route_without_auth` | a route has no auth check and isn't public | add an auth dependency or `@public` |
| `weak_secret` | a `SessionMiddleware` secret or an HMAC `jwt_auth` secret is shorter than 32 characters, a well-known value such as `changeme`, or repeats a few characters | load a random secret from the environment: `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `cors_any_origin` | `CORSMiddleware` allows every origin (`"*"`, origins left out, or a regex that matches any site) | list your sites in `allow_origins` |
| `docs_public` | `/docs`, `/redoc` or `/openapi.json` is on without `docs_auth` | `Cheema(docs_auth=...)`, turn them off, or `SecurityPolicy(public_docs=True)` for a public API |
| `mcp_without_auth` | `app.add_mcp()` has no `auth` | `add_mcp(auth=jwt_auth(...), resource_url=...)` |
| `mcp_fixed_token` | the MCP endpoint uses `fixed_token_auth`, which is for tests | a real token check |
| `debug_mode` | `CHEEMA_DEBUG` is on, or the app runs under `cheema dev` | serve with `cheema run` |

And what it only warns about:

| Code | Warned when |
|---|---|
| `no_allowed_hosts` | no host list (`CHEEMA_ALLOWED_HOSTS` or `SecurityPolicy(allowed_hosts=...)`) and no `TrustedHostMiddleware` |
| `no_rate_limit` | no `RateLimitMiddleware` |
| `session_cookie_not_secure` | `SessionMiddleware` without `https_only=True` |
| `debug_logging` | the `cheema` logger is at `DEBUG`, which can write request data to logs |
| `actuator_details_public` | `add_actuator(show_details="always")` |
| `mount_without_auth` | a mounted app has no `auth=` gate |

The refusal is an `InsecureSettingsError` raised during startup, so the server prints the whole
list and stops. Every finding is also logged as a `security.startup_check` event. If the server
skips the lifespan startup, the app runs the check on its first request and answers 503 until the
settings are fixed.

Rate limits aren't switched on for you, because behind a proxy without `ProxyHeadersMiddleware`
every client shares the proxy's address and a default limit would throttle everyone together.
Add one with a key per signed-in user or per address:

```python
from cheema import ProxyHeadersMiddleware, RateLimitMiddleware, rate_limit_key

app.use_asgi(ProxyHeadersMiddleware(trusted_cidrs=["10.0.0.0/8"]))
app.use_asgi(RateLimitMiddleware(max_requests=300, window_seconds=60, key_func=rate_limit_key))
```

`rate_limit_key` gives each `Authorization` token its own bucket (it keeps a hash, never the
token) and counts anonymous callers by IP address.

## Protections added at startup

- `SecurityHeadersMiddleware`: `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
  `Referrer-Policy: strict-origin-when-cross-origin`, `Cross-Origin-Opener-Policy: same-origin`,
  a `Permissions-Policy` that turns off camera, microphone, location and payment, a
  `Content-Security-Policy` that lets nothing load or frame JSON responses, and
  `Strict-Transport-Security` (one year) on HTTPS requests. Replies to requests with an
  `Authorization` header get `Cache-Control: no-store` unless they set their own. A header your
  route already sets is kept. Use it in development too with `app.use_asgi(SecurityHeadersMiddleware())`.
- `TrustedHostMiddleware` for the hosts in `CHEEMA_ALLOWED_HOSTS` (comma-separated,
  `*.example.com` for subdomains) or `SecurityPolicy(allowed_hosts=[...])`. Other `Host`
  headers get a 400.

Both go just inside `ProxyHeadersMiddleware` when you have one, so they see the scheme and host
your proxy forwarded. Neither is added twice if you added it yourself.

Body size limits (`max_body_bytes`, 1 MB by default), multipart limits, request timeouts and
concurrency limits are on in every mode already.

## Changing the defaults: `SecurityPolicy`

```python
from cheema import Cheema, SecurityPolicy

app = Cheema(security=SecurityPolicy(
    public_paths=["/health", "/public/*"],
    public_docs=True,                      # a public API with public docs
    allowed_hosts=["api.example.com"],
    headers={"frame_options": "SAMEORIGIN", "hsts_include_subdomains": True},
    ignore=["no_rate_limit"],              # skip a finding by its code
))
```

| Field | Default | Meaning |
|---|---|---|
| `deny_by_default` | `True` | routes need an auth check or `@public` |
| `public_paths` | `()` | path patterns that count as public |
| `headers` | `True` | add `SecurityHeadersMiddleware`; `False` to skip, or a dict of its options |
| `allowed_hosts` | `None` | hosts for `TrustedHostMiddleware`; `None` reads `CHEEMA_ALLOWED_HOSTS` |
| `public_docs` | `False` | allow the docs without `docs_auth` |
| `startup_check` | `"refuse"` | `"warn"` logs findings and starts anyway; `"off"` skips the check |
| `ignore` | `()` | finding codes to skip |

`CHEEMA_SECURITY_CHECK=warn` (or `off`) overrides `startup_check` without a code change, for the
day you must deploy before you can fix a finding.

`cheema worker`, `cheema cmd` and `cheema mcp` (stdio) serve no HTTP, so they skip the check.

## Apps that call a language model: `cheema.llm`

A model can't tell your instructions from instructions hidden in a user's message, a document
or a fetched page, and what it writes back can carry them on into your database, a command or a
page. `cheema.llm` has small, standard-library guards for both directions:

```python
from cheema.llm import UNTRUSTED_NOTICE, check_sql, check_url, redact_secrets, safe_argv, safe_html, untrusted

system = "You answer questions about orders.\n" + UNTRUSTED_NOTICE
prompt = f"Question: {untrusted(question, source='user')}\nPage: {untrusted(page_text, source='web')}"

sql = check_sql(model_sql, tables=["orders", "customers"])  # one read-only SELECT on these tables
argv = safe_argv(model_cmd, allowed_programs=["git"])        # for subprocess.run(argv), never shell=True
url = check_url(model_url, allowed_hosts=["*.example.com"])  # no private addresses or other hosts
html = safe_html(model_reply)                                 # shown as text, never run
log_line = redact_secrets(model_reply)                        # keys and tokens hidden
```

- `untrusted(text, source=...)` wraps text in an `<untrusted>` block whose closing tag carries a
  random id, removes characters that hide text from people (Unicode tag characters, direction
  overrides, zero-width characters) and breaks up lookalike tags, so the text can't end the block
  early. Put `UNTRUSTED_NOTICE` in the system prompt.
- `check_sql(sql, tables=...)` allows one `SELECT` or `WITH ... SELECT` and refuses comments, a
  second statement, writes (including data-changing CTEs, `SELECT INTO` and `FOR UPDATE`) and
  functions that read files, reach the network or sleep. With `tables`, every table after `FROM`
  or `JOIN` must be listed.
- `safe_argv(text, allowed_programs=...)` refuses shell syntax and programs you didn't list, and
  options unless `allow_options=True`, since an option like `--upload-pack=...` can run another
  program.
- `check_url(url, allowed_hosts=..., schemes=("https",))` refuses other schemes (`javascript:`,
  `file:`), user names in the address, `localhost` and local names, and private, loopback,
  link-local and reserved addresses, including the cloud metadata address.
- `safe_html(text)` escapes text for a page. `redact_secrets(text)` hides private keys, cloud and
  API keys, GitHub, Slack and Stripe tokens, JWTs, bearer tokens and `password=...` values.

Each check raises `LLMOutputError` with a reason you can log or send back to the model. They
narrow the damage; they don't make a model trustworthy. Give the model's database user read-only
rights and its tools the least access they need.
