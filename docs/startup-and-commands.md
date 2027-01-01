# Startup banner, after-startup hooks and commands

## Startup banner

`cheema run` and `cheema dev` print a short banner once the app is ready: the app's title and
version, the py-cheema-api and Python versions, the active profiles, the process id and how long
startup took.

- `cheema run --no-banner` turns it off, and `CHEEMA_BANNER=0` does the same anywhere.
- When the app is served another way (`uvicorn main:app`, tests), there is no banner unless
  `CHEEMA_BANNER=1` is set or the app asks for one.
- JSON logs (`Cheema(log_format=...)`, any format) turn the default banner off, so log lines stay
  JSON. `cheema run --banner` (or `CHEEMA_BANNER=always`) prints it with JSON logs too.
- With `--workers 4`, each worker prints it.

Choose your own with `Cheema(banner=...)`:

| `banner=` | Result |
| --- | --- |
| `None` (default) | the built-in banner when `CHEEMA_BANNER` is on |
| `False` | never |
| `True` | always, the built-in banner |
| a string | your text, always; a path to a text file is read from the file |
| a function | called with the app, returns the text |

Text can use `${app.title}`, `${app.version}`, `${cheema.version}`, `${python.version}`,
`${profiles}`, `${pid}` and `${startup.seconds}`. Anything else in `${...}` is left as it is.
The banner goes to standard error.

## Running code once the app is ready

`@app.after_startup` runs a function after everything else has started: startup handlers,
mounted apps, job workers, brokers and schedulers. Use it to warm a cache, register with a
service directory or send a "deployed" message.

```python
@app.after_startup
async def warm_cache(app):
    await load_popular_items(app.databases["main"])


@app.after_startup(background=True)
async def announce():
    await notify_ops_channel("shop is up")
```

- The function may take the app as its one argument.
- By default the app waits for it, and an error fails startup, like a startup handler.
- With `background=True` it runs while the app serves requests. An error is logged as
  `app.after_startup_failed`, and a task still running at shutdown is cancelled.
- `/actuator/startup` shows how long the `after_startup` step took.

## Custom commands

`@app.command()` adds a command to `cheema cmd`, for jobs you run by hand: seed data, clear a
cache, re-send a webhook.

```python
@app.command()
async def seed_users(count: int, *, admin: bool = False, prefix: str = "user", app=None):
    """Add test users to the database."""
    async with app.databases["main"].acquire() as conn:
        for i in range(count):
            await conn.execute("insert into users(name, admin) values (?, ?)", [f"{prefix}{i}", admin])
    return {"added": count}
```

```bash
cheema cmd                                    # list the app's commands
cheema cmd seed-users 10 --admin --prefix qa  # run one
cheema cmd seed-users --help
cheema cmd --app shop.main:app --profile dev seed-users 5
```

- The command name is the function name with `_` as `-`, unless you pass a name:
  `@app.command("seed")`. Its help comes from the docstring or `help=`.
- Parameters without a default are positional arguments. Parameters with one are `--options`.
  `bool` options become `--flag` / `--no-flag`. Values are converted by the annotation: `int`,
  `float`, `str`, `pathlib.Path`, and `list[...]` (a repeatable option).
- A parameter named `app` gets the app.
- The app starts first, so databases and state resources are ready. Job workers, broker
  consumers, schedulers and `after_startup` hooks don't run, and the app stops when the command
  ends. `@app.command(startup=False)` skips startup for commands that don't need it.
- The command may be `async def` or a plain function.
- Returning an `int` sets the exit code. A dict or list is printed as JSON, and anything else is
  printed as text. An error prints the traceback and exits with 1.
