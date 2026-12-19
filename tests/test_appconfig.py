import dataclasses
import datetime as dt
import decimal
import enum
from pathlib import Path
from typing import Annotated, Literal, Optional, Union

import pytest

from cheema import Cheema, Config, ConfigError, load_config, load_dotenv, use_settings
from cheema.appconfig import active_profiles, bind_settings, parse_dotenv
from cheema.cli import build_parser
from cheema.cli import main as cli_main
from cheema.testing import TestClient


def write(folder: Path, name: str, text: str) -> Path:
    path = folder / name
    path.write_text(text, encoding="utf-8")
    return path


@dataclasses.dataclass
class Pool:
    size: int = 5
    timeout: dt.timedelta = dt.timedelta(seconds=30)


@dataclasses.dataclass
class DatabaseSettings:
    url: str
    pool: Pool = dataclasses.field(default_factory=Pool)
    echo: bool = False
    replicas: list[str] = dataclasses.field(default_factory=list)


class Mode(enum.Enum):
    FAST = "fast"
    SAFE = "safe"


# -- .env -----------------------------------------------------------------------------------------
def test_parse_dotenv_forms():
    text = '''
# comment
export A=1
B = two words  # trailing comment
C='single ${A} kept'
D="line1\\nline2 \\"q\\" ${A}"
E="multi
line"
F=${A}-${MISSING:-fallback}-${HOME_SET}
G=
H=x#not-a-comment
'''
    values = parse_dotenv(text, environ={"HOME_SET": "h"})
    assert values == {
        "A": "1",
        "B": "two words",
        "C": "single ${A} kept",
        "D": 'line1\nline2 "q" 1',
        "E": "multi\nline",
        "F": "1-fallback-h",
        "G": "",
        "H": "x#not-a-comment",
    }


@pytest.mark.parametrize("text", ["NOEQUALS", "1BAD=x", "A='open", 'A="open'])
def test_parse_dotenv_errors(text):
    with pytest.raises(ConfigError):
        parse_dotenv(text, environ={})


def test_load_dotenv_keeps_existing(tmp_path):
    write(tmp_path, ".env", "A=from-file\nB=from-file\n")
    env = {"A": "already"}
    assert load_dotenv(tmp_path / ".env", environ=env) == {"A": "from-file", "B": "from-file"}
    assert env == {"A": "already", "B": "from-file"}
    load_dotenv(tmp_path / ".env", environ=env, override=True)
    assert env["A"] == "from-file"
    assert load_dotenv(tmp_path / "missing.env", environ=env) == {}


def test_active_profiles():
    assert active_profiles("dev, eu  local,dev") == ("dev", "eu", "local")
    assert active_profiles(environ={"CHEEMA_PROFILE": "prod"}) == ("prod",)
    assert active_profiles(environ={}) == ()
    with pytest.raises(ConfigError):
        active_profiles("../etc")


# -- load_config ----------------------------------------------------------------------------------
def test_files_profiles_env_and_sources(tmp_path):
    write(tmp_path, "app.toml", '[database]\nurl = "sqlite:///base.db"\necho = false\n[database.pool]\nsize = 5\n[feature]\nname = "base"\n')
    write(tmp_path, "app-dev.toml", '[database]\necho = true\n[feature]\nname = "dev"\n')
    write(tmp_path, "app-local.toml", '[feature]\nname = "local"\n')
    env = {"CHEEMA_PROFILE": "dev,local", "APP_DATABASE__POOL__SIZE": "9", "OTHER": "x"}
    config = load_config(directory=tmp_path, environ=env)
    assert config.profiles == ("dev", "local")
    assert [Path(f).name for f in config.files] == ["app.toml", "app-dev.toml", "app-local.toml"]
    assert config.get("database.echo") is True
    assert config.get("database.pool.size") == "9"
    assert config.get("feature.name") == "local"
    assert config.get("nope.nothing", 3) == 3
    assert config.sources["database.url"] == "app.toml"
    assert config.sources["database.echo"] == "app-dev.toml"
    assert config.sources["database.pool.size"] == "env:APP_DATABASE__POOL__SIZE"
    assert config.sources["feature.name"] == "app-local.toml"
    assert "database.url" in config and "database.nope" not in config
    assert config["database"]["url"] == "sqlite:///base.db"
    assert len(config) == 2 and sorted(config) == ["database", "feature"]
    settings = config.bind(DatabaseSettings, "database")
    assert settings.pool.size == 9 and settings.echo is True


def test_dotenv_can_pick_the_profile(tmp_path):
    write(tmp_path, ".env", "CHEEMA_PROFILE=test\nSECRET=base\n")
    write(tmp_path, ".env.test", "SECRET=from-test\nEXTRA=1\n")
    write(tmp_path, "app.toml", 'secret = "${SECRET}"\nextra = "${EXTRA:-0}"\n')
    env: dict[str, str] = {}
    config = load_config(directory=tmp_path, environ=env)
    assert config.profiles == ("test",)
    # .env set SECRET first, so .env.test doesn't override it
    assert config.get("secret") == "base"
    assert config.get("extra") == "1"
    env2 = {"SECRET": "real-env"}
    assert load_config(directory=tmp_path, environ=env2, dotenv=True).get("secret") == "real-env"
    no_dotenv = load_config(directory=tmp_path, environ={"SECRET": "s"}, dotenv=False)
    assert no_dotenv.profiles == () and no_dotenv.get("extra") == "0"


def test_placeholders(tmp_path):
    write(tmp_path, "app.toml", '''
[db]
host = "db.internal"
port = 5432
url = "postgresql://${db.host}:${db.port}/${DB_NAME:-shop}"
flag = "${feature.on}"
[feature]
on = true
''')
    config = load_config(directory=tmp_path, environ={"DB_NAME": "a${literal}"})
    assert config.get("db.url") == "postgresql://db.internal:5432/a${literal}"
    assert config.get("db.flag") == "true"
    write(tmp_path, "app.toml", 'a = "${NOT_SET}"\nb = "${db}"\n[db]\nx = 1\n')
    with pytest.raises(ConfigError) as info:
        load_config(directory=tmp_path, environ={})
    assert len(info.value.errors) == 2
    write(tmp_path, "app.toml", 'a = "${b}"\nb = "${a}"\n')
    with pytest.raises(ConfigError, match="nest too deeply"):
        load_config(directory=tmp_path, environ={})


def test_missing_and_bad_files(tmp_path):
    assert dict(load_config(directory=tmp_path, environ={})) == {}
    with pytest.raises(ConfigError, match="not found"):
        load_config(directory=tmp_path, environ={}, required=True)
    write(tmp_path, "app.toml", "not = [valid")
    with pytest.raises(ConfigError, match="app.toml"):
        load_config(directory=tmp_path, environ={})


def test_defaults_and_custom_name_and_prefix(tmp_path):
    write(tmp_path, "service.toml", "[cache]\nttl = 60\n")
    config = load_config("service", directory=tmp_path, environ={"SVC_CACHE__TTL": "5", "SVC_": "ignored"}, env_prefix="SVC_", defaults={"cache": {"ttl": 1, "size": 100}})
    assert config.get("cache.ttl") == "5"
    assert config.get("cache.size") == 100
    assert config.sources["cache.size"] == "defaults"
    assert load_config("service", directory=tmp_path, environ={"SVC_CACHE__TTL": "5"}, env_prefix=None).get("cache.ttl") == 60


def test_config_helpers():
    config = Config({"a": {"b": {"c": 1}, "list": [1, 2]}, "top": "x"}, profiles=["p"])
    assert config.sources["a.b.c"] == "code"
    section = config.section("a")
    assert section.get("b.c") == 1 and section.sources == {"b.c": "code", "list": "code"}
    assert config.flat() == {"a.b.c": 1, "a.list": [1, 2], "top": "x"}
    copy = config.as_dict()
    copy["a"]["b"]["c"] = 2
    assert config.get("a.b.c") == 1
    with pytest.raises(ConfigError, match="expected a table"):
        config.section("top")
    with pytest.raises(ConfigError) as info:
        config.require("top", "a.b.c", "missing.one", "also.missing")
    assert info.value.errors == ["missing.one: missing", "also.missing: missing"]
    assert "profiles=['p']" in repr(config)


# -- binding --------------------------------------------------------------------------------------
@dataclasses.dataclass
class Everything:
    name: str
    count: int
    ratio: float
    on: bool
    mode: Mode
    level: Literal["low", "high"]
    tags: list[str]
    pair: tuple[int, str]
    limits: dict[str, int]
    timeout: dt.timedelta
    path: Path
    price: decimal.Decimal
    day: dt.date
    maybe: Optional[int] = None
    either: Union[int, str] = 0
    note: Annotated[str, "doc"] = ""
    renamed: str = dataclasses.field(default="", metadata={"key": "other-name"})
    dashed_key: int = 0


def test_bind_converts_strings():
    raw = {
        "name": 5,
        "count": "0x10",
        "ratio": "0.5",
        "on": "yes",
        "mode": "SAFE",
        "level": "high",
        "tags": "a, b ,c",
        "pair": ["1", "x"],
        "limits": {"a": "1"},
        "timeout": "250ms",
        "path": "/tmp/x",
        "price": "9.99",
        "day": "2026-12-15",
        "maybe": "",
        "either": "word",
        "other-name": "r",
        "dashed-key": "3",
    }
    value = bind_settings(Everything, raw)
    assert value.name == "5" and value.count == 16 and value.ratio == 0.5 and value.on is True
    assert value.mode is Mode.SAFE and value.level == "high"
    assert value.tags == ["a", "b", "c"] and value.pair == (1, "x") and value.limits == {"a": 1}
    assert value.timeout == dt.timedelta(milliseconds=250)
    assert value.path == Path("/tmp/x") and value.price == decimal.Decimal("9.99")
    assert value.day == dt.date(2026, 12, 15)
    assert value.maybe is None and value.either == "word"
    assert value.renamed == "r" and value.dashed_key == 3


def test_bind_reports_every_problem():
    raw = {
        "count": "many",
        "ratio": "fast",
        "on": "maybe",
        "mode": "turbo",
        "level": "mid",
        "tags": 3,
        "pair": [1],
        "limits": "x",
        "timeout": "soon",
        "price": "abc",
        "day": "someday",
        "path": "/x",
        "maybe": "nope",
        "extra": 1,
    }
    with pytest.raises(ConfigError) as info:
        bind_settings(Everything, raw, prefix="app", strict=True)
    errors = "\n".join(info.value.errors)
    for needle in [
        "app.name: missing",
        "app.count: expected a whole number",
        "app.ratio: expected a number",
        "app.on: expected true or false",
        "app.mode: must be one of fast, safe",
        "app.level: must be one of 'low', 'high'",
        "app.tags: expected a list",
        "app.pair: expected 2 items",
        "app.limits: expected a table",
        "app.timeout: expected a duration",
        "app.price: expected a decimal",
        "app.day: expected an ISO date",
        "app.maybe: expected a whole number",
        "app.extra: not a setting of Everything",
    ]:
        assert needle in errors, needle
    assert str(info.value).startswith("invalid configuration:")


def test_bind_more_edges():
    @dataclasses.dataclass
    class Checked:
        port: int

        def __post_init__(self):
            if not 0 < self.port < 65536:
                raise ValueError("port out of range")

    with pytest.raises(ConfigError, match="port out of range"):
        bind_settings(Checked, {"port": 0})
    with pytest.raises(ConfigError, match="expected a whole number"):
        bind_settings(Checked, {"port": True})
    with pytest.raises(ConfigError, match="expected a table"):
        bind_settings(Checked, ["x"])
    with pytest.raises(TypeError):
        bind_settings(dict, {})
    assert bind_settings(Pool, None) == Pool()
    assert bind_settings(Pool, {"size": 7.0, "timeout": 2}).timeout == dt.timedelta(seconds=2)

    @dataclasses.dataclass
    class Nested:
        pool: Pool
        pools: list[Pool]
        any_value: object = None

    out = bind_settings(Nested, {"pool": {"size": "1"}, "pools": [{"size": 2}], "any_value": [1]})
    assert out.pool.size == 1 and out.pools[0].size == 2 and out.any_value == [1]
    with pytest.raises(ConfigError, match="pool: expected a table"):
        bind_settings(Nested, {"pool": 1, "pools": []})
    with pytest.raises(ConfigError, match="app.pools\\[0\\].sise: not a setting of Pool"):
        bind_settings(Nested, {"pool": {}, "pools": [{"sise": 1}]}, prefix="app", strict=True)


def test_bind_pydantic_model():
    pydantic = pytest.importorskip("pydantic")

    class Model(pydantic.BaseModel):
        port: int

    assert bind_settings(Model, {"port": "80"}).port == 80
    with pytest.raises(ConfigError):
        bind_settings(Model, {"port": "x"})


# -- the app --------------------------------------------------------------------------------------
def test_app_settings_checked_at_startup(tmp_path):
    write(tmp_path, "app.toml", '[database]\nurl = "sqlite:///x.db"\n[database.pool]\nsize = "nope"\n')
    app = Cheema()
    app.add_config(load_config(directory=tmp_path, environ={}))
    app.add_settings(DatabaseSettings, "database")
    with pytest.raises(RuntimeError, match="database.pool.size: expected a whole number"):
        with TestClient(app):
            pass


def test_app_settings_dependency(tmp_path):
    write(tmp_path, "app.toml", '[database]\nurl = "sqlite:///x.db"\nreplicas = ["a", "b"]\n')
    app = Cheema()
    config = app.add_config(directory=tmp_path, environ={})
    assert app.config is config
    app.add_settings(DatabaseSettings, "database")

    @app.get("/db")
    async def db(settings: DatabaseSettings = use_settings(DatabaseSettings)):
        return {"url": settings.url, "replicas": settings.replicas, "size": settings.pool.size}

    with TestClient(app) as c:
        assert c.get("/db").json() == {"url": "sqlite:///x.db", "replicas": ["a", "b"], "size": 5}
    assert app.get_settings(DatabaseSettings) is app.get_settings(DatabaseSettings)
    with pytest.raises(KeyError):
        app.get_settings(Pool)


def test_app_settings_without_config():
    app = Cheema()
    app.add_settings(Pool, "pool")
    assert app.get_settings(Pool) == Pool()
    assert app.config is None


def test_from_config(tmp_path):
    write(tmp_path, "app.toml", '[cheema]\ntitle = "Shop"\nversion = "3.1"\nrequest_timeout = "5"\ndocs_url = ""\n')
    app = Cheema.from_config(directory=tmp_path, environ={})
    assert app._title == "Shop" and app._version == "3.1" and app.request_timeout == 5.0
    assert app.config.get("cheema.title") == "Shop"
    write(tmp_path, "app.toml", "[cheema]\ntitel = \"typo\"\n")
    with pytest.raises(ConfigError, match="cheema.titel: not a setting of CheemaSettings"):
        Cheema.from_config(directory=tmp_path, environ={})
    assert Cheema.from_config(Config({}))._title == "py-cheema-api"


def test_actuator_env_shows_config_with_sources(tmp_path, monkeypatch):
    write(tmp_path, "app.toml", '[database]\nurl = "postgresql://app:pw@db/shop"\npassword = "x"\napi_key = 12\nport = 5432\n')
    monkeypatch.delenv("CHEEMA_PROFILE", raising=False)
    # A prod profile turns production mode on, which refuses public API docs.
    app = Cheema(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_config(directory=tmp_path, environ={"CHEEMA_PROFILE": "prod"})
    app.add_actuator(include=["env"], auth=lambda r: True)
    with TestClient(app) as c:
        body = c.get("/actuator/env").json()
    assert body["activeProfiles"] == ["prod"]
    assert body["configFiles"][0].endswith("app.toml")
    assert body["config"]["database.url"] == {"value": "postgresql://app:******@db/shop", "source": "app.toml"}
    assert body["config"]["database.password"]["value"] == "******"
    assert body["config"]["database.api_key"]["value"] == "******"
    assert body["config"]["database.port"]["value"] == 5432


def test_cli_profile_option(monkeypatch, tmp_path):
    import sys

    monkeypatch.delenv("CHEEMA_PROFILE", raising=False)
    monkeypatch.delitem(sys.modules, "main", raising=False)
    monkeypatch.setattr(sys, "path", list(sys.path))
    for command in ("run", "dev", "worker", "openapi"):
        assert build_parser().parse_args([command, "main:app", "--profile", "dev,eu"]).profile == "dev,eu"
    write(tmp_path, "app.toml", '[cheema]\ntitle = "base"\n')
    write(tmp_path, "app-dev.toml", '[cheema]\ntitle = "dev title"\n')
    write(tmp_path, "main.py", "from cheema import Cheema\napp = Cheema.from_config(directory=__import__('os').path.dirname(__file__))\n")
    out = tmp_path / "openapi.json"
    assert cli_main(["openapi", "main:app", "--app-dir", str(tmp_path), "--profile", "dev", "-o", str(out)]) == 0
    assert '"dev title"' in out.read_text()
    sys.modules.pop("main", None)


def test_env_overrides_match_mixed_case_keys_and_numbers_are_base_ten(tmp_path):
    write(tmp_path, "app.toml", "[db]\npoolSize = 5\n[server]\nport = 80\n")
    env = {"APP_DB__POOLSIZE": "20", "APP_SERVER__PORT": "08080"}
    config = load_config(directory=tmp_path, environ=env)
    assert config["db"] == {"poolSize": "20"}
    assert config.sources["db.poolSize"] == "env:APP_DB__POOLSIZE"

    @dataclasses.dataclass
    class Server:
        port: int

    assert bind_settings(Server, config["server"]).port == 8080
    assert bind_settings(Server, {"port": "0x10"}).port == 16
    assert bind_settings(Server, {"port": "-0b11"}).port == -3
