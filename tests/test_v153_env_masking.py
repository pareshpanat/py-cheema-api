import time

import pytest

from cheema import Cheema, Config
from cheema.actuator import MASK, _mask_setting, mask_value


@pytest.mark.parametrize(("value", "shown"), [
    ("amqp://u:pw1@h1,amqp://u:pw2@h2", f"amqp://u:{MASK}@h1,amqp://u:{MASK}@h2"),
    ("postgres://u:pa/ss@h/db", f"postgres://u:{MASK}@h/db"),
    ("postgres://u:p@ss@h/db", f"postgres://u:{MASK}@h/db"),
    ("see https://u:pw@h:80/x for more", f"see https://u:{MASK}@h:80/x for more"),
    ("jdbc:postgresql://h/db?user=a&password=pw", f"jdbc:postgresql://h/db?user=a&password={MASK}"),
    ("jdbc:sqlserver://h;user=a;password=pw;x=1", f"jdbc:sqlserver://h;user=a;password={MASK};x=1"),
    ("https://h/x?api_key=pw&page=2", f"https://h/x?api_key={MASK}&page=2"),
])
def test_every_password_in_a_url_is_masked(value, shown):
    assert mask_value("URL", value) == shown


@pytest.mark.parametrize("value", [
    "http://h:8080/x?email=a@b.com", "http://[::1]:8080/x@y", "https://example.com/a@b", "kafka://h1:9092,h2:9092/x?a=b@c",
    "mongodb://h1:27017,h2/db", "https://h/?page=2&sort=name", "plain text with key=value",
])
def test_values_without_secrets_stay_as_they_are(value):
    assert mask_value("URL", value) == value


def test_settings_are_masked_inside_lists_tables_and_text():
    def shown(value, key="conn"):
        return _mask_setting(key, value, ())

    assert shown([{"host": "a", "password": "p"}, "redis://:p@h"]) == [{"host": "a", "password": MASK}, f"redis://:{MASK}@h"]
    assert shown({"a": {"url": "x://u:p@h", "n": 1}}) == {"a": {"url": f"x://u:{MASK}@h", "n": 1}}
    assert shown("host=db password=p user=u") == f"host=db password={MASK} user=u"
    assert shown("Protocol=https;AccountKey=ab==;Suffix=z") == f"Protocol=https;AccountKey={MASK};Suffix=z"
    assert shown('{"user": "u", "password": "p"}') == '{"user": "u", "password": "******"}'
    for plain in ('{"a":1}', "[x] todo", "a=b", 5, None, ["a", 1], "-Xmx2g -Dfile=x"):
        assert shown(plain) == plain
    assert shown(["a"], "api_keys") == MASK


def test_env_endpoint_masks_config_lists(monkeypatch):
    monkeypatch.setenv("BROKERS", "amqp://u:pw1@h1,amqp://u:pw2@h2")
    app = Cheema()
    app.add_config(Config({"replicas": [{"host": "a", "password": "pw3"}], "ports": [1, 2]}))
    actuator = app.add_actuator(include=["env"], auth=lambda req: True)
    data = actuator.env_payload()
    assert data["environment"]["BROKERS"] == f"amqp://u:{MASK}@h1,amqp://u:{MASK}@h2"
    assert data["config"]["replicas"]["value"] == [{"host": "a", "password": MASK}]
    assert data["config"]["ports"]["value"] == [1, 2]


def test_long_text_with_many_addresses_is_masked_quickly():
    text = "://a:b" * 40_000
    started = time.perf_counter()
    assert mask_value("note", text + " @") == text + " @"
    assert mask_value("note", "x://u:p@h " + text) == f"x://u:{MASK}@h " + text
    assert time.perf_counter() - started < 1
