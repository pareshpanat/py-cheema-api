import dataclasses

import pytest

from cheema import Cheema, Config, ConfigError, FeatureFlags, TestClient, load_config
from cheema.appconfig import bind_settings, load_dotenv, parse_dotenv

# -- feature flags --------------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["maybe", 150, -5, [1], {"rollout": 150}])
def test_an_unreadable_flag_is_off_and_logged_once(value, caplog):
    flags = FeatureFlags({"pay": True}, config={"features": {"pay": value}}, environ={})
    with caplog.at_level(20, "cheema.events"):
        assert not flags.enabled("pay") and not flags.enabled("pay")
    assert [r.event for r in caplog.records] == ["feature.bad_config"]
    assert flags.info("pay")["source"] == "config"


def test_an_unreadable_variable_turns_the_flag_off(caplog):
    flags = FeatureFlags({"pay": True}, environ={"FEATURE_PAY": "offf"})
    with caplog.at_level(20, "cheema.events"):
        assert not flags.enabled("pay")
    assert caplog.records[0].variable == "FEATURE_PAY"
    flags.set("pay", True)
    assert flags.enabled("pay")


@pytest.mark.parametrize("value", ["", None])
def test_an_empty_flag_value_is_not_set(value):
    assert FeatureFlags({"pay": True}, config={"features": {"pay": value}}, environ={"FEATURE_PAY": " "}).enabled("pay")


def test_variables_override_keys_written_with_hyphens(tmp_path):
    (tmp_path / "app.toml").write_text('[features]\nnew-checkout = true\n[db]\npool-size = 5\n[db.read-only]\nmax-rows = 1\n')
    config = load_config(directory=tmp_path, environ={
        "APP_FEATURES__NEW_CHECKOUT": "off", "APP_DB__POOL_SIZE": "20", "APP_DB__READ_ONLY__MAX_ROWS": "9", "APP_FEATURES__BRAND_NEW": "on",
    })
    assert config.get("db.pool-size") == config.get("db.pool_size") == "20"
    assert config.get("db.read-only.max-rows") == "9"
    assert config.sources["db.pool-size"] == "env:APP_DB__POOL_SIZE"
    app = Cheema()
    app.add_config(config)
    app.features.define("brand-new")
    assert not app.features.enabled("new-checkout") and app.features.enabled("brand-new")
    assert "brand_new" not in app.features.names()

    @dataclasses.dataclass
    class Db:
        size: int = dataclasses.field(default=1, metadata={"key": "pool-size"})

    assert config.bind(Db, "db").size == 20
    assert bind_settings(Db, {"pool_size": "7"}, strict=True).size == 7


def test_an_exact_key_wins_over_a_similar_one(tmp_path):
    (tmp_path / "app.toml").write_text('a-b = 1\na_b = 2\ncamelCase = 3\n')
    config = load_config(directory=tmp_path, environ={"APP_CAMELCASE": "4"})
    assert (config.get("a-b"), config.get("a_b"), config.get("camelCase")) == (1, 2, "4")
    flags = FeatureFlags(config={"features": {"x-y": False, "x_y": True}}, environ={})
    assert not flags.enabled("x-y") and flags.enabled("x_y")


# -- files ----------------------------------------------------------------------------------------


def test_files_may_start_with_a_byte_order_mark(tmp_path):
    (tmp_path / ".env").write_text("A=1\n", encoding="utf-8-sig")
    (tmp_path / "app.toml").write_text('name = "é"\n', encoding="utf-8-sig")
    environ = {}
    assert load_dotenv(tmp_path / ".env", environ=environ) == {"A": "1"}
    assert load_config(directory=tmp_path, environ={}).get("name") == "é"


def test_a_comment_after_an_empty_value():
    text = "PW=   # set me\nCOLOR=#fff\nX=a#b # note\nY=\nQ=\"# kept\"\n"
    assert parse_dotenv(text, environ={}) == {"PW": "", "COLOR": "#fff", "X": "a#b", "Y": "", "Q": "# kept"}


@pytest.mark.parametrize(("environ", "expected"), [
    ({"URL": "http://h"}, "http://h/x"), ({"FALLBACK": "f"}, "f/x"), ({}, "deep/x"),
])
def test_a_default_may_be_a_placeholder(environ, expected, tmp_path):
    text = "${URL:-${FALLBACK:-${NONE:-deep}}}/x"
    (tmp_path / "app.toml").write_text(f'url = "{text}"\n')
    assert load_config(directory=tmp_path, dotenv=False, environ=environ).get("url") == expected
    assert parse_dotenv(f"V={text}\nW=\"{text}\"", environ=environ) == {"V": expected, "W": expected}


def test_placeholders_that_arent_nested_work_as_before():
    env = {"A": "1"}
    text = "${A} ${B:-x} ${B} ${a:b} ${} ${A:-{}} ${open ${B:-${A}"
    assert parse_dotenv(f"V={text}", environ=env)["V"] == "1 x  ${a:b} ${} 1} ${A"


# -- settings classes -----------------------------------------------------------------------------


def test_a_refused_secret_is_not_in_the_message():
    @dataclasses.dataclass
    class Api:
        api_key: int = 0
        url: int = 0
        retries: int = 0
        tokens: list[int] = dataclasses.field(default_factory=list)

    with pytest.raises(ConfigError) as caught:
        bind_settings(Api, {"api_key": "HUNTER2", "url": "redis://:HUNTER2@h", "retries": "many", "tokens": ["HUNTER2"]}, prefix="api")
    assert "HUNTER2" not in str(caught.value)
    assert caught.value.errors == [
        "api.api_key: expected a whole number, got '******'",
        "api.url: expected a whole number, got 'redis://:******@h'",
        "api.retries: expected a whole number, got 'many'",
        "api.tokens[0]: expected a whole number, got '******'",
    ]


def test_pydantic_errors_are_listed_without_secrets():
    pydantic = pytest.importorskip("pydantic")

    class Db(pydantic.BaseModel):
        pool_size: int = 1
        password: str = pydantic.Field("x" * 20, min_length=12)
        code: pydantic.SecretStr = pydantic.Field(pydantic.SecretStr("x" * 20), min_length=12)
        mode: str = "a"

        @pydantic.field_validator("password")
        @classmethod
        def strong(cls, value):
            raise ValueError(f"weak: {value}")

    app = Cheema()
    app.add_config(Config({"db": {"password": "HUNTER2HUNTER2", "code": "HUNTER2", "pool-size": "ten"}}))
    app.add_settings(Db, "db")
    with pytest.raises(RuntimeError) as caught, TestClient(app):
        pass
    text = str(caught.value)
    assert "HUNTER2" not in text and "errors.pydantic.dev" not in text
    assert "- db.password: Value error, weak: ******" in text
    assert "- db.code: " in text
    assert "- db.pool_size: " in text and "got 'ten'" in text
    with pytest.raises(ConfigError, match="mode: Field required|mode"):
        bind_settings(Db, {"mode": None})


def test_pydantic_models_honour_strict_and_hyphens():
    pydantic = pytest.importorskip("pydantic")

    class Pool(pydantic.BaseModel):
        max_size: int = 1

    class Db(pydantic.BaseModel):
        pool_size: int = 1
        url: str = pydantic.Field("", alias="db-url")
        pool: Pool = Pool()
        replicas: list[Pool] = []
        other: Pool | None = None

    data = {"pool-size": 5, "db-url": "u", "pool": {"max-size": 7}, "replicas": [{"max-size": 8}], "other": {"max-size": 9}}
    db = bind_settings(Db, data, strict=True)
    assert (db.pool_size, db.url, db.pool.max_size, db.replicas[0].max_size, db.other.max_size) == (5, "u", 7, 8, 9)
    assert bind_settings(Db, {"pool_size": 1, "pool-size": 2}).pool_size == 1
    assert bind_settings(Db, {"pool_sise": 50}).pool_size == 1  # only strict looks for typos
    with pytest.raises(ConfigError) as caught:
        bind_settings(Db, {"pool_sise": 50, "pool": {"min": 1}, "replicas": [{}, {"min": 1}]}, prefix="db", strict=True)
    assert caught.value.errors == [
        "db.pool_sise: not a setting of Db", "db.pool.min: not a setting of Pool", "db.replicas[1].min: not a setting of Pool",
    ]

    @dataclasses.dataclass
    class App:
        db: Db

    assert bind_settings(App, {"db": {"pool-size": 3}}).db.pool_size == 3


def test_pydantic_models_with_their_own_rule_for_extra_keys():
    pydantic = pytest.importorskip("pydantic")

    class Open(pydantic.BaseModel):
        model_config = {"extra": "allow"}
        pool_size: int = 1

    class Closed(pydantic.BaseModel):
        model_config = {"extra": "forbid"}
        pool_size: int = 1

    both = bind_settings(Open, {"pool-size": 2, "more": 3}, strict=True)
    assert both.pool_size == 2 and both.more == 3
    assert bind_settings(Closed, {"pool-size": 2}).pool_size == 2
    limits = pydantic.RootModel[dict[str, int]]
    assert bind_settings(limits, {"per-user": 2}, strict=True).root == {"per-user": 2}
    with pytest.raises(ConfigError, match="pasword: Extra inputs") as caught:
        bind_settings(Closed, {"pasword": "HUNTER2"}, strict=True)
    assert len(caught.value.errors) == 1 and "HUNTER2" not in str(caught.value)
