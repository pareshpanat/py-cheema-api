# Feature flags

Turn parts of an app on and off without a deploy: for everyone, for nobody, or for a fixed share
of users. Standard library only. Every app has `app.features`, which also reads the `[features]`
table of `app.config` when you use [config files](configuration.md).

```python
from cheema import Cheema, Request, require_feature

app = Cheema()
app.features.define("new-checkout", description="the new checkout flow")
app.features.define("search-v2", default=True, rollout=20)


@app.post("/checkout", dependencies=[require_feature("new-checkout")])
async def checkout():
    ...


@app.get("/search")
async def search(req: Request, q: str):
    user_id = req.headers.get("x-user-id")
    if app.features.enabled("search-v2", key=user_id):
        return await search_v2(q)
    return await search_v1(q)
```

## Where a flag's value comes from

Highest first:

1. A change made while the app runs: `app.features.set("new-checkout", True)`, or
   `POST /actuator/features/new-checkout`. `app.features.clear("new-checkout")` undoes it.
2. An environment variable: `FEATURE_NEW_CHECKOUT=on`. The name is the flag in capitals with
   anything that isn't a letter or digit as `_`. `on`, `off`, `true`, `false`, `1`, `0` work, and
   a number such as `25` means on for 25% of keys.
3. The `[features]` table of `app.config`:

   ```toml
   [features]
   new-checkout = true
   search-v2 = { enabled = true, rollout = 50 }
   ```

   `APP_FEATURES__NEW_CHECKOUT=off` also changes `new-checkout` in the file.

4. The `default` given to `define()` (off when not given).

A flag that nothing defines is off, and the first check of it is logged as `feature.unknown`, so a
typo shows up in the logs instead of quietly hiding a feature. A config entry or `FEATURE_*`
variable that can't be read, such as `rollout = 150` or `enabled = "maybe"`, turns that flag off and
is logged once as `feature.bad_config`, so one bad value never turns into errors on every request.

## Rolling out to a share of users

`rollout=25` turns a flag on for 25% of keys. A key is whatever you pass as `key=`: a user id, a
tenant id, an account number. The same key always gets the same answer, on every worker and
after a restart, because the choice comes from a hash of the flag name and the key. Raising the
rollout from 25 to 50 keeps the first 25% on and adds more. With no key the flag is off, so a
partial rollout never turns on by accident for anonymous traffic.

## Guarding routes

`require_feature("name")` is a dependency for `dependencies=[...]`. While the flag is off the
route answers 404, as if it didn't exist. Pass `status=403` to say "not for you" instead, and
`key=` a function of the request to use a rollout:

```python
@app.get("/beta/report", dependencies=[require_feature("beta-report", key=lambda req: req.headers.get("x-user-id"))])
async def beta_report():
    ...
```

`flags.require("name")` does the same for a `FeatureFlags` of your own.

## Your own flag set

`FeatureFlags(flags=None, *, config=None, section="features", env_prefix="FEATURE_", environ=None)`
builds a separate set. `config` is a mapping, an app `Config` or a function returning one;
`env_prefix=None` turns environment variables off. Give it to the app with `app.use_features(flags)`.

## Watching and changing flags

- `app.add_actuator(include=[..., "features"], auth=...)` adds `GET /actuator/features`,
  `GET /actuator/features/{name}` and `POST /actuator/features/{name}` with
  `{"enabled": true}`, `{"rollout": 25}`, or `{"enabled": null, "rollout": null}` to undo a change.
  The endpoint is never public.
- The admin dashboard has a Features tab with On, Off and Undo buttons.
- `/actuator/prometheus` adds `cheema_feature_enabled{name}` and, for partial rollouts,
  `cheema_feature_rollout_percent{name}`.
- Changes are logged as `feature.changed` and `feature.cleared`.

A change made while the app runs applies to the worker process that handled it. With several
workers, set flags in config or the environment, or send the change to each worker.
