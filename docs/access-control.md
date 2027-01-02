# Role and scope checks

Let a request through only when its user has the right roles or OAuth2 scopes. The checks are
dependencies, so they work with any way of finding the user: `jwt_auth(...)`,
`oauth2_bearer(...)`, `api_key_auth(...)` or a function of your own. Standard library only.

```python
from cheema import Cheema, Depends, require_roles, require_scopes
from cheema.security import jwt_auth

app = Cheema()
auth = jwt_auth(secret="change-me")


@app.delete("/users/{user_id}")
async def delete_user(user_id: int, me=Depends(require_roles("admin", user=auth))):
    ...  # `me` is the decoded token


@app.post("/orders", dependencies=[Depends(require_scopes("orders:write", user=auth))])
async def create_order():
    ...
```

An API key is not a user yet: `api_key_auth(...)` returns the key itself, which has no roles. Turn
it into a user with a function of your own:

```python
from cheema import api_key_auth

KEYS = {"k-7f3a": {"name": "billing", "roles": ["admin"]}}

def key_user(key=Depends(api_key_auth())):
    return KEYS.get(key)          # None answers 401


@app.get("/invoices", dependencies=[Depends(require_roles("admin", user=key_user))])
async def invoices():
    ...
```

- No user (the `user` dependency returned `None`) answers **401** with `WWW-Authenticate: Bearer`.
- A user without the roles answers **403** with `{"required": [...], "mode": "all"}`, and is
  logged as the `auth.forbidden` event. `require_scopes` also lists the `missing` scopes.
- The dependency returns the user, and `current_principal()` gives it to code further down the
  same request, such as the audit log.

## Options

| Option | Default | What it does |
| --- | --- | --- |
| `user` | `None` | The dependency that finds the user. With none, `request.state.user` is used, so a middleware can set it. |
| `claim` | `"roles"` (`"scope"` for scopes) | Where the roles are. A dotted path such as `"realm_access.roles"` reaches into nested claims. A key that is the whole name, such as `"https://app.example.com/roles"`, comes first. |
| `any_of` | `False` | `True` lets the user in with any one of the roles instead of all of them. |
| `status` | `403` | The status for a user without the roles. `404` hides that the route exists. |
| `hierarchy` | `None` | A `RoleHierarchy` so that one role includes others. |

Roles can be a list, a set, a string split on spaces or commas (`"orders:read orders:write"`) or
a dict whose keys are roles and values say whether the user has them. The user can be a dict or
an object with attributes.

## Role hierarchy

```python
from cheema import RoleHierarchy, require_roles

roles = RoleHierarchy({"admin": ["staff"], "staff": ["viewer"]})


@app.get("/reports")
async def reports(me=Depends(require_roles("viewer", user=auth, hierarchy=roles))):
    ...  # admins and staff get in too
```

## Gates: `auth=`

`mount`, `mount_host`, `add_mcp`, `add_actuator` and `add_status_route` take a gate as `auth=`, and
the docs pages take one as `docs_auth=`. A check with `user=` works there, and so does any function
that says who may pass:

```python
def staff_only(req, me=Depends(auth)):
    return "staff" in me["roles"]

app.mount("/console", admin_app, auth=require_roles("admin", user=auth))
app.add_status_route(auth=staff_only)
```

- It may be a plain or an async function. It gets the `Request`, and parameters with `Depends()` or
  `Security()` are filled in first, as on a route. It may also `yield` its answer.
- `False` refuses with 401. A raised `HTTPError` is sent as that error, and a `Response`, such as a
  redirect, is sent as it is.
- A built-in sign-in helper, such as `jwt_auth(...)` or `bearer_auth(auto_error=False)`, refuses
  when it finds nobody.
- Anything else lets the request in. That includes `None` from a function of your own, so return
  `False` to refuse. (The MCP endpoint is stricter: there `None` refuses too.)

## Scopes in the OpenAPI document

With an `oauth2_bearer(...)` user, `require_scopes` adds the scopes to the route's `security`
entry, so `/docs` shows which scopes each route needs. `require_roles` adds the scheme without
scopes.

## User set by a middleware

```python
async def load_user(req, call_next):
    req.state.user = await find_user(req.headers.get("authorization"))
    return await call_next(req)

app.use(load_user)


@app.get("/staff-only", dependencies=[Depends(require_roles("staff"))])
async def staff_only():
    ...
```

## Failed checks in the audit log

Once the app has an audit log (`app.audit` or `app.use_audit(...)`, see [Audit events](audit.md)),
each refused request is also recorded there as `auth.forbidden` with the outcome `denied`.
