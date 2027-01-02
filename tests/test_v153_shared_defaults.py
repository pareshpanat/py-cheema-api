"""Defaults that are not copied for each request, and optional numbers that are left empty."""
import enum
import sys
import threading
from collections import deque
from decimal import Decimal
from typing import Any, Optional

import pytest

from cheema import Body, Cheema, Depends, Form, Query
from cheema.models import Model, default_copier
from cheema.testing import TestClient


class Store(dict):
    """An object of the app's own, not a value."""


def test_what_the_app_means_to_share_stays_shared():
    store = Store()
    table = {str(i): {"codes": [i]} for i in range(2000)}
    seen = []

    def client(_made={}):  # noqa: B006
        return _made.setdefault("client", object())

    class Item(Model):
        name: str
        prices: Any = table

    app = Cheema()

    @app.get("/")
    def handler(c=Depends(client), s: Any = store, t: dict = table, q: Any = Query(default=table)):
        s["hits"] = s.get("hits", 0) + 1
        seen.append(c)
        return [t is table, q is table]

    @app.post("/item")
    def item(item: Item):
        return item["prices"] is table

    with TestClient(app) as tc:
        assert [tc.get("/").json() for _ in range(2)] == [[True, True]] * 2
        assert tc.post("/item", json={"name": "a"}).json() is True
    assert store == {"hits": 2}
    assert seen[0] is seen[1]


@pytest.mark.parametrize("table", [{}, {"by_id": {}}])
def test_a_lookup_table_filled_at_startup_is_not_copied(table):
    app = Cheema()

    @app.get("/")
    def handler(t: dict = table):
        return t is table

    client = TestClient(app)
    assert client.get("/").json() is False
    table.get("by_id", table).update({i: {"id": i} for i in range(2000)})
    assert client.get("/").json() is True


def test_a_body_default_may_hold_something_that_cannot_be_copied():
    lock = threading.Lock()
    app = Cheema()

    @app.post("/")
    def handler(n: int = Body(default=1), held: list = Body(default=[lock])):
        held.append(n)
        return [held[0] is lock, len(held)]

    with TestClient(app) as tc:
        assert [tc.post("/", json={"n": 2}).json() for _ in range(2)] == [[True, 2]] * 2


class Level(enum.IntEnum):
    LOW = 1


@pytest.mark.parametrize("annotation", [Decimal, Optional[Decimal], Level])
def test_an_optional_number_left_empty_in_a_form_is_accepted(annotation):
    app = Cheema()

    @app.get("/")
    def search(top: annotation = Query(default=None, ge=1)):
        return [top]

    @app.get("/must")
    def must(top: annotation = Query(ge=1)):
        return [top]

    @app.post("/")
    def form(top: annotation = Form(default=None, ge=1)):
        return [top]

    with TestClient(app) as tc:
        assert tc.get("/?top=").json() == [""]
        assert tc.post("/", data={"top": ""}).json() == [""]
        assert tc.get("/?top=0").status_code == 422
        assert tc.get("/must?top=").status_code == 422


def test_a_default_that_gets_a_connection_at_startup_still_works():
    """Something that can't be copied may be put in it after the route was added."""
    pool, seen = deque([[]]), []
    app = Cheema()

    @app.startup
    def connect():
        pool.append(threading.Lock())

    @app.get("/")
    def handler(pool: Any = pool):
        seen.append(pool)
        pool[0].append(1)
        return [len(pool), len(pool[0])]

    with TestClient(app) as client:
        assert [client.get("/").json() for _ in range(2)] == [[2, 1], [2, 1]]
    assert seen[0][1] is seen[1][1] is pool[1]


def test_what_a_pydantic_default_holds():
    pydantic = pytest.importorskip("pydantic")

    class Service:
        calls = 0

    class Options(pydantic.BaseModel):
        model_config = {"extra": "allow"}
        tags: list = []
        rows: list = []
        _service: Any = pydantic.PrivateAttr(default_factory=Service)
        _seen: list = pydantic.PrivateAttr(default_factory=list)

    default = Options(more=[])
    app = Cheema()

    @app.get("/")
    def handler(options: Any = default):
        options._service.calls += 1
        for kept in (options.tags, options.more, options._seen):
            kept.append(1)
        return [options._service.calls, len(options.tags), len(options.more), len(options._seen), options is default]

    with TestClient(app) as client:
        assert [client.get("/").json() for _ in range(2)] == [[1, 1, 1, 1, False], [2, 1, 1, 1, False]]
        default.rows.extend(range(1001))  # a lookup table by now: copying it would slow every request down
        assert client.get("/").json()[-1] is True


def test_a_default_that_another_thread_writes_to():
    table = {"a": []}
    make = default_copier(table)
    stop = threading.Event()

    def write():
        n = 0
        while not stop.is_set():
            n += 1
            table[n % 500] = [n]
            if n % 500 == 0:
                for key in range(500):
                    table.pop(key, None)

    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-5)
    writer = threading.Thread(target=write)
    writer.start()
    try:
        assert all("a" in make() for _ in range(2000))
    finally:
        stop.set()
        writer.join()
        sys.setswitchinterval(interval)
