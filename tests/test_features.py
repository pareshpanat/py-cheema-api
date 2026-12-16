import pytest

from cheema import Cheema, Feature, FeatureFlags, TestClient, require_feature
from cheema.appconfig import Config


def test_define_default_and_unknown(caplog):
    flags = FeatureFlags(environ={})
    feature = flags.define("new-checkout", default=True, description="the new checkout")
    assert isinstance(feature, Feature)
    assert flags.enabled("new-checkout") is True
    assert flags.enabled("nope") is False
    assert "new-checkout" in flags and len(flags) == 1
    assert list(flags) == ["new-checkout"]
    with pytest.raises(ValueError):
        flags.define("bad name")


def test_constructor_mapping():
    flags = FeatureFlags({"a": True, "b": {"default": False, "description": "bee"}}, environ={})
    assert flags.enabled("a") and not flags.enabled("b")
    assert flags.info("b")["description"] == "bee"


def test_order_override_env_config_default():
    env = {}
    flags = FeatureFlags(config={"features": {"x": False}}, environ=env)
    flags.define("x", default=True)
    assert flags.info("x")["source"] == "config" and not flags.enabled("x")
    env["FEATURE_X"] = "on"
    assert flags.info("x")["source"] == "env" and flags.enabled("x")
    flags.set("x", False)
    assert flags.info("x")["source"] == "override" and not flags.enabled("x")
    flags.clear("x")
    assert flags.enabled("x")
    env.clear()
    assert not flags.enabled("x")


def test_env_name_mangling_and_rollout_number():
    flags = FeatureFlags(environ={"FEATURE_NEW_CHECKOUT": "30"})
    flags.define("new-checkout")
    info = flags.info("new-checkout")
    assert info["enabled"] is True and info["rollout"] == 30


def test_rollout_is_stable_and_roughly_right():
    flags = FeatureFlags(environ={})
    flags.define("beta", default=True, rollout=25)
    on = [k for k in range(2000) if flags.enabled("beta", key=k)]
    assert 380 < len(on) < 620
    assert all(flags.enabled("beta", key=k) for k in on[:50])
    assert flags.enabled("beta") is False  # no key: off
    flags.set("beta", rollout=100)
    assert flags.enabled("beta")
    with pytest.raises(ValueError):
        flags.set("beta", rollout=150)
    with pytest.raises(ValueError):
        flags.set("beta")


def test_config_table_forms():
    flags = FeatureFlags(config={"features": {"a": {"enabled": True, "rollout": 10}, "b": "off", "c": True}}, environ={})
    assert flags.names() == ["a", "b", "c"]
    assert flags.info("a")["rollout"] == 10
    assert not flags.enabled("b") and flags.enabled("c")


def test_app_features_read_config():
    app = Cheema()
    app.add_config(Config({"features": {"search-v2": True}}))
    assert app.features.enabled("search-v2")
    mine = FeatureFlags(environ={})
    assert app.use_features(mine) is mine and app.features is mine


def test_require_feature_dependency():
    app = Cheema()
    app.features.define("beta", default=False)
    app.features.define("pilot", default=True, rollout=50)

    @app.get("/beta", dependencies=[require_feature("beta")])
    async def beta():
        return {"ok": True}

    @app.get("/pilot", dependencies=[require_feature("pilot", key=lambda req: req.headers.get("x-user"), status=403)])
    async def pilot():
        return {"ok": True}

    client = TestClient(app)
    assert client.get("/beta").status_code == 404
    app.features.set("beta", True)
    assert client.get("/beta").status_code == 200
    codes = {client.get("/pilot", headers={"x-user": str(u)}).status_code for u in range(40)}
    assert codes == {200, 403}


def test_flags_require_method():
    flags = FeatureFlags(environ={})
    flags.define("x")
    app = Cheema()

    @app.get("/x", dependencies=[flags.require("x")])
    async def x():
        return "ok"

    client = TestClient(app)
    assert client.get("/x").status_code == 404
    flags.set("x", True)
    assert client.get("/x").status_code == 200


def test_actuator_features_endpoint():
    app = Cheema()
    app.features.define("dark-mode", description="dark theme")
    app.add_actuator(include=["features", "prometheus", "metrics"], auth=lambda req: True)
    client = TestClient(app)
    data = client.get("/actuator/features").json()["features"]
    assert data["dark-mode"]["enabled"] is False and data["dark-mode"]["source"] == "default"
    assert client.get("/actuator/features/nope").status_code == 404
    assert client.post("/actuator/features/dark-mode", json={"enabled": True}).status_code == 204
    assert client.get("/actuator/features/dark-mode").json()["source"] == "override"
    assert 'cheema_feature_enabled{name="dark-mode"} 1' in client.get("/actuator/prometheus").text
    assert client.post("/actuator/features/dark-mode", json={"rollout": 20}).status_code == 204
    assert 'cheema_feature_rollout_percent{name="dark-mode"} 20.0' in client.get("/actuator/prometheus").text
    assert client.post("/actuator/features/dark-mode", json={"rollout": 500}).status_code == 400
    assert client.post("/actuator/features/dark-mode", json={"enabled": "yes"}).status_code == 400
    assert client.post("/actuator/features/dark-mode", json={}).status_code == 400
    assert client.post("/actuator/features/dark-mode", json={"enabled": None, "rollout": None}).status_code == 204
    assert client.get("/actuator/features/dark-mode").json()["source"] == "default"
    assert "features" in client.get("/actuator/metrics").json()


def test_features_never_public():
    with pytest.raises(ValueError, match="features"):
        Cheema().add_actuator(include=["features"], public=["features"])


def test_bad_config_turns_the_flag_off_and_logs_once(caplog):
    flags = FeatureFlags(
        config={"features": {"bad": {"enabled": True, "rollout": "150"}, "off": {"enabled": "false"}, "on": {"enabled": "yes", "rollout": "25"}, "odd": {"enabled": "maybe"}}},
        environ={},
    )
    with caplog.at_level("WARNING", logger="cheema.events"):
        assert flags.enabled("bad", "u1") is False and flags.enabled("bad", "u2") is False
        assert flags.enabled("off") is False
        assert flags.enabled("odd") is False
    assert flags.enabled("on", "someone") in (True, False)
    assert [getattr(r, "feature", "") for r in caplog.records if getattr(r, "event", "") == "feature.bad_config"] == ["bad", "odd"]
