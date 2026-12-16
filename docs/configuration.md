# Configuration: profiles, config files and typed settings

py-cheema-api reads configuration the way Spring Boot does, with the standard library only
(`tomllib`, `dataclasses`, `os.environ`):

- `app.toml` holds the defaults, and `app-<profile>.toml` overrides them for a profile such as `dev` or `prod`.
- A `.env` file (and `.env.<profile>`) fills in environment variables that aren't already set.
- Environment variables starting with `APP_` override any file. `APP_DATABASE__POOL__SIZE=20` sets `database.pool.size`.
- `${...}` placeholders refer to other keys or to environment variables.
- Typed settings classes (dataclasses or pydantic models) are checked when the app starts, so a typo
  or a bad value stops startup with one message that lists every problem.

```toml
# app.toml
[cheema]
title = "shop"
version = "2.3.0"

[database]
url = "postgresql://shop:${DB_PASSWORD}@${database.host}/shop"
host = "localhost"
echo = false

[database.pool]
size = 5
timeout = "30s"
```

```toml
# app-dev.toml
[database]
echo = true
```

```python
from dataclasses import dataclass, field
from datetime import timedelta

from cheema import Cheema, use_settings


@dataclass
class Pool:
    size: int = 5
    timeout: timedelta = timedelta(seconds=30)


@dataclass
class DatabaseSettings:
    url: str
    host: str = "localhost"
    echo: bool = False
    pool: Pool = field(default_factory=Pool)


app = Cheema.from_config()                  # reads .env, app.toml, app-<profile>.toml and APP_* variables
app.add_settings(DatabaseSettings, "database", strict=True)


@app.get("/db")
async def db_info(settings: DatabaseSettings = use_settings(DatabaseSettings)):
    return {"echo": settings.echo, "pool": settings.pool.size}
```

```bash
CHEEMA_PROFILE=dev cheema run main:app
cheema run main:app --profile dev          # the same
```

## Order of precedence

From lowest to highest:

1. `defaults=` passed to `load_config()`
2. `app.toml`
3. `app-<profile>.toml`, one per active profile, in the order given
4. Environment variables with the prefix (`APP_` by default)

Before that, `.env` and then `.env.<profile>` are loaded into the environment. Variables that are
already set win over both files, as with Spring Boot and most dotenv loaders, so a real deploy
environment always beats a file checked into the repo.

Active profiles come from `profiles=`, or else `CHEEMA_PROFILE` (which `.env` may set), as a comma
or space separated list: `CHEEMA_PROFILE="prod,eu"`.

## Environment overrides

With the default `env_prefix="APP_"`, every variable starting with `APP_` becomes a key: the rest
of the name is lowercased and `__` separates levels.

| Variable | Key |
| --- | --- |
| `APP_DEBUG=true` | `debug` |
| `APP_DATABASE__URL=...` | `database.url` |
| `APP_DATABASE__POOL__SIZE=20` | `database.pool.size` |

Values from the environment are strings; typed settings convert them. Pass `env_prefix=None` to
turn this off.

## Placeholders

Strings may contain `${name}`. A dotted name that exists in the config (`${database.host}`) is
used first, then an environment variable (`${DB_PASSWORD}`). `${NAME:-fallback}` gives a value
for an unset or empty variable. An unknown name stops loading with a `ConfigError`, and so do
placeholders that refer to each other in a loop.

## The `.env` format

```bash
# comments and blank lines are skipped
export CHEEMA_PROFILE=dev
DB_PASSWORD='kept as is, no ${expansion}'
GREETING="line one\nline two"          # escapes and ${VAR} work in double quotes
CACHE_URL=redis://${REDIS_HOST:-localhost}:6379
```

`load_dotenv(path=".env", override=False)` loads a file on its own, and `parse_dotenv(text)`
parses one without touching the environment.

## Typed settings

`app.add_settings(cls, prefix, strict=False)` registers a settings class for the section at
`prefix`. All registered classes are bound in the first startup step, named `settings`, so a
wrong value stops the app before it takes traffic:

```text
invalid configuration:
  - database.echo: expected true or false, got 'maybe'
  - database.pool.size: expected a whole number, got 'twenty'
  - database.pool.timout: not a setting of Pool
```

`strict=True` also reports keys that the class doesn't have, in nested tables too, which catches typos.

Handlers get the bound object with `use_settings(cls)`; other code calls `app.get_settings(cls)`.
Both return the same object each time.

Conversions:

| Field type | Accepts |
| --- | --- |
| `bool` | `true/false`, `yes/no`, `on/off`, `1/0` |
| `int`, `float`, `Decimal` | numbers or numeric strings (`"0x10"`, `"1_000"`) |
| `timedelta` | `"250ms"`, `"30s"`, `"5m"`, `"2h"`, `"1d"`, or a number of seconds |
| `datetime`, `date`, `time` | ISO strings |
| `Enum`, `Literal[...]` | a value, or an enum member's name |
| `list[...]`, `tuple[...]`, `set[...]` | TOML arrays, or comma-separated strings from the environment |
| `dict[str, ...]` | TOML tables |
| `Optional[...]` | an empty string means `None` |
| nested dataclass | a TOML table |
| `Path` | a string |

A field can read another key with `field(metadata={"key": "other-name"})`, and keys written with
hyphens (`pool-size`) match fields written with underscores (`pool_size`). Pydantic models are
validated with `model_validate`, and their errors are listed the same way.

## The app itself

`Cheema.from_config(section="cheema")` builds the app from the `[cheema]` table, which takes the
same fields as `CheemaSettings` (`title`, `version`, `request_timeout`, `docs_url` and so on), and
keeps the loaded config on `app.config`. `Cheema.from_env()` still works and needs no file.

To add config to an app built another way, call `app.add_config()` with a `Config` or with the
same arguments as `load_config()`.

## Reading config directly

```python
from cheema import load_config

config = load_config()                          # same arguments as above
config.get("database.pool.size", 5)
config.require("database.url", "cheema.title")  # ConfigError listing every missing key
config.section("database").as_dict()
config.sources["database.echo"]                 # "app-dev.toml"
config.profiles, config.files
```

## With the actuator

`/actuator/env` lists the active profiles, the files that were read and every config key with
the file or variable it came from, with secrets masked, much like Spring Boot's `env` endpoint.

## Compared with Spring Boot

| Spring Boot | py-cheema-api |
| --- | --- |
| `application.yml` / `application.properties` | `app.toml` |
| `application-dev.yml` | `app-dev.toml` |
| `spring.profiles.active` / `SPRING_PROFILES_ACTIVE` | `CHEEMA_PROFILE`, `--profile` |
| `@ConfigurationProperties(prefix = "database")` | `app.add_settings(DatabaseSettings, "database")` |
| Relaxed binding (`DATABASE_POOL_SIZE`) | `APP_DATABASE__POOL__SIZE` |
| `${...}` placeholders | `${...}` placeholders, with `:-` defaults |
| `@Validated` settings fail startup | settings bound in the `settings` startup step |
