"""SQLAlchemy session dependency: blocking calls run off the event loop (1.0.5)."""
import threading

import pytest

from cheema import Cheema, HTTPError, TestClient
from cheema.integrations.sqlalchemy import make_sqlalchemy_session_dependency


class RecordingSession:
    def __init__(self, log, *, fail_commit=False):
        self.log = log
        self.fail_commit = fail_commit

    def _record(self, name):
        self.log.append((name, threading.current_thread() is threading.main_thread()))

    def commit(self):
        self._record("commit")
        if self.fail_commit:
            raise RuntimeError("commit failed")

    def rollback(self):
        self._record("rollback")

    def close(self):
        self._record("close")


class AsyncRecordingSession:
    def __init__(self, log):
        self.log = log

    async def commit(self):
        self.log.append("commit")

    async def rollback(self):
        self.log.append("rollback")

    async def close(self):
        self.log.append("close")


def make_app(factory, **kwargs):
    app = Cheema()
    app.state.db_session_factory = factory
    Db = make_sqlalchemy_session_dependency(**kwargs)

    @app.get("/ok")
    async def ok(db=Db):
        return {"ok": True}

    @app.get("/fail")
    async def fail(db=Db):
        raise HTTPError(409, "conflict")

    return app


def test_commit_and_close_run_in_worker_thread():
    log = []
    c = TestClient(make_app(lambda: RecordingSession(log), commit_on_exit=True))
    assert c.get("/ok").status_code == 200
    assert log == [("commit", False), ("close", False)]


def test_error_rolls_back_and_closes_without_commit():
    log = []
    c = TestClient(make_app(lambda: RecordingSession(log), commit_on_exit=True))
    assert c.get("/fail").status_code == 409
    assert [name for name, _ in log] == ["rollback", "close"]


def test_failed_commit_rolls_back_and_still_closes():
    log = []
    c = TestClient(make_app(lambda: RecordingSession(log, fail_commit=True), commit_on_exit=True))
    assert c.get("/ok").status_code == 500
    assert [name for name, _ in log] == ["commit", "rollback", "close"]


def test_offload_false_keeps_calls_on_loop_thread():
    log = []
    c = TestClient(make_app(lambda: RecordingSession(log), commit_on_exit=True, offload=False))
    c.get("/ok")
    assert log == [("commit", True), ("close", True)]


def test_async_sessions_are_awaited():
    log = []
    c = TestClient(make_app(lambda: AsyncRecordingSession(log), commit_on_exit=True))
    c.get("/ok")
    c.get("/fail")
    assert log == ["commit", "close", "rollback", "close"]


@pytest.mark.parametrize("url", ["sqlite:///:memory:", "file"])
def test_real_sqlalchemy_sessions(tmp_path, url):
    sa = pytest.importorskip("sqlalchemy")
    from cheema.integrations.sqlalchemy import register_sqlalchemy

    if url == "file":
        url = f"sqlite:///{tmp_path / 'app.db'}"
    app = Cheema()
    register_sqlalchemy(app, url)
    Db = make_sqlalchemy_session_dependency(commit_on_exit=True)

    @app.on_event("startup")
    async def create_table():
        with app.state.db_engine.begin() as conn:
            conn.exec_driver_sql("create table t (x integer)")

    @app.post("/rows")
    async def add(db=Db):
        db.execute(sa.text("insert into t values (1)"))
        return {}

    @app.get("/rows")
    async def count(db=Db):
        return {"n": db.execute(sa.text("select count(*) from t")).scalar()}

    with TestClient(app) as c:
        c.post("/rows")
        c.post("/rows")
        assert c.get("/rows").json() == {"n": 2}
