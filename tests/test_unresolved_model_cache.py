"""A model that names something not defined yet keeps its validator until more names exist."""
import sys
from typing import Optional

import pytest

from cheema import Cheema, TestClient
from cheema.models import Model, compile_model_validator


class Row(Model):
    id: int
    hook: "Optional[LaterClass]" = None  # noqa: F821 - defined by a test below, on purpose


class Rows(Model):
    rows: list[Row]


def test_the_validator_is_not_rebuilt_for_every_call():
    rows = compile_model_validator(Rows)
    assert rows({"rows": [{"id": 1}]}).rows[0].id == 1
    first = compile_model_validator(Row)
    assert rows({"rows": [{"id": 1}, {"id": 2}]}).rows[1].id == 2
    assert compile_model_validator(Row) is first


def test_the_name_is_checked_once_it_exists(monkeypatch):
    before = compile_model_validator(Row)

    class LaterClass(Model):
        n: int

    monkeypatch.setattr(sys.modules[__name__], "LaterClass", LaterClass, raising=False)
    after = compile_model_validator(Row)
    assert after is not before
    assert after({"id": 1, "hook": {"n": 2}}).hook.n == 2


class Report(Model):
    id: int
    sink: "Optional[NeverImported]" = None  # noqa: F821 - stays unknown, on purpose


def test_the_warning_names_the_field_that_goes_unchecked():
    app = Cheema()

    @app.get("/rows", response_model=Report)
    def rows():
        return {"id": 1}

    with pytest.warns(UserWarning, match=r"type of Report\.sink \(used by the response_model\)"):
        assert TestClient(app).get("/rows").status_code == 200
