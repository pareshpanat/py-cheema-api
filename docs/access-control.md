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

- No user (the `user` dependency returned `None`) answers **401** with `WWW-Authenticate: Bearer`.
- A user without the roles answers **403** with `{"required": [...], "mode": "all"}`, and is
  logged as the `auth.forbidden` event.
- The dependency returns the user, and `current_principal()` gives it to code further down the
  same request, such as the audit log.

## Options

| Option | Default | What it does |
| --- | --- | --- |
| `user` | `None` | The dependency that finds the user. With none, `request.state.user` is used, so a middleware can set it. |
| `claim` | `"roles"` (`"scope"` for scopes) | Where the roles are. A dotted path such as `"realm_access.roles"` reaches into nested claims. |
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

A check with `user=` also works as a gate: pass it as the `auth=` of `mount`, `add_mcp`,
`add_actuator` or `add_status_route`, or as `docs_auth=`, and the user is looked up first.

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
