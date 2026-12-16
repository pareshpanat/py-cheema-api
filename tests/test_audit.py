import json
import logging

import pytest

from cheema import (
    AuditLog,
    Cheema,
    Depends,
    HTTPError,
    JSONLinesAuditSink,
    LoggingAuditSink,
    MemoryAuditSink,
    Request,
    SQLiteAuditSink,
    TestClient,
    require_roles,
)


def test_record_masks_secrets_and_queries_newest_first():
    sink = MemoryAuditSink()
    log = AuditLog([sink])
    log("order.created", actor={"sub": "ana"}, target=1, details={"total": 5, "card_token": "x", "password": "p"})
    log.record("order.refunded", actor="bob", target=1, outcome="failure")
    log.record("user.login", actor="ana")
    events = sink.query()
    assert [e.action for e in events] == ["user.login", "order.refunded", "order.created"]
    created = events[-1]
    assert created.actor == "ana" and created.target == "1"
    assert created.details["total"] == 5
    assert created.details["card_token"] != "x" and created.details["password"] != "p"
    assert [e.action for e in log.query(action="order.*")] == ["order.refunded", "order.created"]
    assert [e.action for e in log.query(actor="ana")] == ["user.login", "order.created"]
    assert [e.action for e in log.query(outcome="failure")] == ["order.refunded"]
    assert len(log.query(limit=1)) == 1
    assert log.info()["recorded"] == 3 and log.searchable
    d = created.as_dict()
    assert d["time"].endswith("Z") and d["action"] == "order.created"


def test_validation_and_custom_mask_and_actor():
    log = AuditLog([MemoryAuditSink()], mask=("ssn",), actor=lambda u: u["email"])
    with pytest.raises(ValueError):
        log.record("")
    with pytest.raises(ValueError):
        log.record("x", outcome="maybe")
    e = log.record("x", actor={"email": "a@x"}, details={"ssn": "123"})
    assert e.actor == "a@x" and e.details["ssn"] != "123"
    with pytest.raises(TypeError):
        AuditLog([object()])


def test_memory_keep_and_since():
    sink = MemoryAuditSink(keep=2)
    log = AuditLog([sink])
    for i in range(3):
        log.record(f"a{i}")
    assert len(sink) == 2 and [e.action for e in sink.query()] == ["a2", "a1"]
    assert sink.query(since="2999-01-01T00:00:00Z") == []
    assert len(sink.query(since=0)) == 2


def test_broken_sink_does_not_stop_others(caplog):
    class Bad:
        def write(self, event):
            raise OSError("disk full")

    good = MemoryAuditSink()
    log = AuditLog([Bad(), good])
    with caplog.at_level(logging.ERROR, logger="cheema.events"):
        log.record("x")
    assert len(good) == 1 and log.failed == 1
    assert any("audit.sink_failed" in r.getMessage() or getattr(r, "event", "") == "audit.sink_failed" for r in caplog.records)


def test_logging_and_jsonl_and_sqlite_sinks(tmp_path, caplog):
    path = tmp_path / "audit.jsonl"
    db = tmp_path / "audit.db"
    sqlite_sink = SQLiteAuditSink(db)
    log = AuditLog([LoggingAuditSink(), JSONLinesAuditSink(path), sqlite_sink])
    with caplog.at_level(logging.INFO, logger="cheema.events"):
        log.record("order.created", actor="ana", target=7, details={"n": 1})
        log.record("order.deleted", actor="bob", outcome="denied")
    lines = [json.loads(x) for x in path.read_text().splitlines()]
    assert [x["action"] for x in lines] == ["order.created", "order.deleted"]
    assert caplog.records
    rows = log.query(action="order.*")
    assert [e.action for e in rows] == ["order.deleted", "order.created"]
    assert rows[1].details == {"n": 1} and rows[1].target == "7"
    assert [e.action for e in sqlite_sink.query(outcome="denied")] == ["order.deleted"]
    assert sqlite_sink.prune(days=0) == 2 and sqlite_sink.query() == []
    sqlite_sink.close()


def test_audited_decorator_in_routes():
    app = Cheema()
    sink = MemoryAuditSink()
    audit = app.use_audit(AuditLog([sink]))

    def user(req: Request):
        return {"sub": "ana", "roles": ["staff"]}

    @app.post("/orders/{order_id}/refund")
    @audit.audited("order.refund", target="order_id")
    async def refund(order_id: int, req: Request, me=Depends(require_roles("staff", user=user))):
        if order_id == 0:
            raise HTTPError(403, "no")
        if order_id == 13:
            raise ValueError("unlucky")
        return {"ok": order_id}

    client = TestClient(app)
    assert client.post("/orders/5/refund").status_code == 200
    assert client.post("/orders/0/refund").status_code == 403
    assert client.post("/orders/13/refund").status_code == 500
    events = sink.query(action="order.refund")
    assert [(e.target, e.outcome) for e in events] == [("13", "failure"), ("0", "denied"), ("5", "success")]
    assert events[-1].actor == "ana" and events[-1].path == "/orders/5/refund" and events[-1].method == "POST"
    assert "unlucky" in events[0].details["error"]


def test_audited_sync_function():
    log = AuditLog([MemoryAuditSink()])

    @log.audited("thing.done", target=lambda x: f"x{x}", details=lambda x: {"double": x * 2})
    def do(x):
        return x + 1

    assert do(2) == 3
    (e,) = log.query()
    assert e.target == "x2" and e.details == {"double": 4} and e.outcome == "success"


def test_app_audit_lazy_and_actuator(tmp_path):
    app = Cheema()
    assert app._audit is None
    app.audit("startup.checked")
    assert app.audit.info()["recorded"] == 1
    app.add_actuator(include=["auditevents", "metrics"], auth=lambda req: True)
    client = TestClient(app)
    r = client.get("/actuator/auditevents?action=startup.*")
    assert r.status_code == 200
    body = r.json()
    assert [e["action"] for e in body["events"]] == ["startup.checked"] and body["searchable"]
    assert client.get("/actuator/auditevents?limit=x").status_code == 400
    assert client.get("/actuator/auditevents?outcome=meh").status_code == 400
    assert client.get("/actuator/metrics").json()["audit"]["recorded"] == 1
    with pytest.raises(ValueError):
        Cheema().add_actuator(public=["auditevents"])
