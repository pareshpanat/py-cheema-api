"""Markers such as ``Body()`` on model fields are reported."""
from __future__ import annotations

import dataclasses
from typing import Annotated, Optional

from cheema import Body, Cheema, Model, Query, field


def ignored(app: Cheema) -> list[str]:
    return [item for f in app.security_report() if f.code == "field_marker_ignored" for item in f.items]


def test_the_security_check_names_markers_on_model_fields():
    class Inner(Model):
        a: Annotated[int, Body(ge=1)]

    class Outer(Model):
        inner: list[Inner] = None
        b: int = Body(ge=1)
        c: Optional[Annotated[str, Query(min_length=3)]] = None

    @dataclasses.dataclass
    class Page:
        size: Annotated[int, Query(le=50)] = 10

    class Fine(Model):
        a: int = field(ge=1)
        b: Annotated[int, field(le=5)] = None

    app = Cheema()

    @app.post("/outer")
    async def outer(data: Outer):
        return "ok"

    @app.get("/page")
    async def page(data: Page = Query()):
        return "ok"

    @app.post("/fine")
    async def fine(data: Fine, n: Annotated[int, Body(ge=1)] = 1, m: int = Query(ge=1, default=1)):
        return "ok"

    assert ignored(app) == ["POST /outer  (Inner.a, Outer.b, Outer.c)", "GET /page  (Page.size)"]
    assert {f.level for f in app.security_report() if f.code == "field_marker_ignored"} == {"warning"}
