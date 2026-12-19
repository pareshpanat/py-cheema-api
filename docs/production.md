# Production mode

Production mode checks an app's security settings when it starts and tells you what to fix.
By default it only logs warnings, so an app behaves exactly as it did before. Stricter
protections are there when you opt in:

| Opt-in | What it does |
|---|---|
| `SecurityPolicy(startup_check="refuse")` | stops the app at startup instead of warning, with the list of fixes |
| `SecurityPolicy(deny_by_default=True)` | every route needs an auth check unless you mark it `@public` |
| `SecurityPolicy(headers=True)` | adds `SecurityHeadersMiddleware` to every response |
| `SecurityPolicy(allowed_hosts=[...])` or `CHEEMA_ALLOWED_HOSTS` | adds `TrustedHostMiddleware` |
| `SecurityPolicy.strict()` | the first three together |

Attackers now scan the internet with AI tools and try weak settings within hours of an app
going live, and many apps are written with AI help that skips security setup. The check makes
those settings visible before an attacker finds them.

The check runs once, when the app starts, so requests cost nothing extra.

## Turning it on

Production mode is on when any of these holds, checked in this order:

| Setting | Example |
|---|---|
| `Cheema(production=True)` (`False` turns it off whatever the environment says) | `app = Cheema(production=True)` |
| `CHEEMA_ENV` is `production` or `prod` (any other value turns it off) | `CHEEMA_ENV=production cheema run main:app` |
| An active config profile is `prod` or `production` | `CHEEMA_PROFILE=prod`, `cheema run --profile prod` |

`cheema run main:app --production` sets `CHEEMA_ENV=production` for you. `app.production` tells
you whether it is on.

Findings are logged as `security.startup_check` events on the `cheema.events` logger (errors at
`ERROR`, the rest at `WARNING`). Logging is quiet until you set it up, for example with
`Cheema(log_format="json")`, so run `cheema security` to see them on the command line.

## Before you deploy: `cheema security`

```bash
cheema security main:app            # what the startup check finds
cheema security main:app --strict   # as SecurityPolicy.strict() would, routes without auth included
```

prints each finding with its fix, whatever environment you run it in, and exits with code 1 when
a finding is an error. Run it in CI. In code, `app.security_report()` returns the same findings.

## What the check finds

Errors are the findings that `startup_check="refuse"` stops the app for:

| Code | Found when | Fix |
|---|---|---|
| `weak_secret` | a `SessionMiddleware` secret or an HMAC `jwt_auth` secret is shorter than 32 characters, a well-known value such as `changeme`, or repeats a few characters | load a random secret from the environment: `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `cors_any_origin` | `CORSMiddleware` allows every origin (`"*"`, origins left out, or a regex that matches any site) | list your sites in `allow_origins` |
| `docs_public` | `/docs`, `/redoc` or `/openapi.json` is on without `docs_auth` | `Cheema(docs_auth=...)`, turn them off, or `SecurityPolicy(public_docs=True)` for a public API |
| `mcp_without_auth` | `app.add_mcp()` has no `auth` | `add_mcp(auth=jwt_auth(...), resource_url=...)` |
| `mcp_fixed_token` | the MCP endpoint uses `fixed_token_auth`, which is for tests | a real token check |
| `debug_mode` | `CHEEMA_DEBUG` is on, or the app runs under `cheema dev` | serve with `cheema run` |
| `route_without_auth` | only with `deny_by_default=True`: a route has no auth check and isn't public | add an auth dependency or `@public` |

Warnings:

| Code | Found when |
|---|---|
| `no_allowed_hosts` | no host list (`CHEEMA_ALLOWED_HOSTS` or `SecurityPolicy(allowed_hosts=...)`) and no `TrustedHostMiddleware` |
| `no_rate_limit` | no `RateLimitMiddleware` |
| `session_cookie_not_secure` | `SessionMiddleware` without `https_only=True` |
| `debug_logging` | the `cheema` logger is at `DEBUG`, which can write request data to logs |
| `actuator_details_public` | `add_actuator(show_details="always")` |
| `mount_without_auth` | only with `deny_by_default=True`: a mounted app has no `auth=` gate |

With `startup_check="refuse"`, an error raises `InsecureSettingsError` during startup, so the
server prints the whole list and stops. If the server skips the lifespan startup, the app runs
the check on its first request and answers 503 until the settings are fixed.
`CHEEMA_SECURITY_CHECK=warn` (or `off`, or `refuse`) overrides `startup_check` without a code
change, for the day you must deploy before you can fix a finding.

`cheema worker`, `cheema cmd` and `cheema mcp` (stdio) serve no HTTP, so they skip the check.

## Deny by default (opt-in)

With `SecurityPolicy(deny_by_default=True)`, these count as an auth check on a route:

- `jwt_auth`, `api_key_auth`, `bearer_auth`, the `oauth2_*` helpers, `websocket_token_auth`
  and `websocket_jwt_auth`, on the route or anywhere in its dependencies;
- `require_roles(...)` and `require_scopes(...)`;
- dependencies on the app (`Cheema(dependencies=[...])`) or a router (`APIRouter(dependencies=[...])`);
- your own dependency, or an auth middleware that covers every route, marked with `@auth_check`;
- a `Cheema` app mounted under another with `app.mount(prefix, child, auth=...)`.

Mark routes that are meant to be open with `@public`, above or below the route decorator, or
list path patterns with `SecurityPolicy(public_paths=["/health", "/public/*"])`:

```python
from cheema import Cheema, Depends, SecurityPolicy, auth_check, jwt_auth, public

app = Cheema(docs_auth=admin_only, security=SecurityPolicy.strict())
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

The framework's own routes are already covered: actuator endpoints check their own `auth`,
`add_readiness_route()` is open (it only says up or down), `add_status_route(auth=...)` checks
its gate, and the MCP endpoint checks its `auth`. `add_status_route()` without `auth` is
reported, because it shows the app's routes and middleware to everyone. Static files from
`mount_static()` are treated as public.

## Security headers (opt-in)

`SecurityPolicy(headers=True)` adds `SecurityHeadersMiddleware` at startup, and you can add it
in any mode with `app.use_asgi(SecurityHeadersMiddleware())`. It sets
`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
`Referrer-Policy: strict-origin-when-cross-origin`, `Cross-Origin-Opener-Policy: same-origin`,
a `Permissions-Policy` that turns off camera, microphone, location and payment, a
`Content-Security-Policy` that lets nothing load or frame JSON responses, and
`Strict-Transport-Security` (one year) on HTTPS requests. Replies to requests with an
`Authorization` header get `Cache-Control: no-store` unless they set their own. A header your
route already sets is kept, and `None` leaves one out:
`SecurityPolicy(headers={"frame_options": "SAMEORIGIN"})`.

`SecurityPolicy(allowed_hosts=["api.example.com", "*.example.org"])`, or
`CHEEMA_ALLOWED_HOSTS=api.example.com`, adds `TrustedHostMiddleware`; other `Host` headers get a
400. Both middlewares go just inside `ProxyHeadersMiddleware` when you have one, so they see the
scheme and host your proxy forwarded, and neither is added twice.

Rate limits stay yours to add, because behind a proxy without `ProxyHeadersMiddleware` every
client shares the proxy's address. `rate_limit_key` gives each `Authorization` token its own
bucket (it keeps a hash, never the token) and counts anonymous callers by IP address:

```python
from cheema import ProxyHeadersMiddleware, RateLimitMiddleware, rate_limit_key

app.use_asgi(ProxyHeadersMiddleware(trusted_cidrs=["10.0.0.0/8"]))
app.use_asgi(RateLimitMiddleware(max_requests=300, window_seconds=60, key_func=rate_limit_key))
```

## `SecurityPolicy`

| Field | Default | Meaning |
|---|---|---|
| `startup_check` | `"warn"` | `"refuse"` stops the app on an error; `"off"` skips the check |
| `deny_by_default` | `False` | routes need an auth check or `@public` |
| `public_paths` | `()` | path patterns that count as public |
| `headers` | `False` | add `SecurityHeadersMiddleware`; `True` or a dict of its options |
| `allowed_hosts` | `None` | hosts for `TrustedHostMiddleware`; `None` reads `CHEEMA_ALLOWED_HOSTS` |
| `public_docs` | `False` | don't report the docs without `docs_auth` |
| `ignore` | `()` | finding codes to skip |

`SecurityPolicy.strict(**overrides)` sets `startup_check="refuse"`, `deny_by_default=True` and
`headers=True`, and takes any field to change.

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
