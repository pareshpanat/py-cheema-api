"""The audit log: chains that stay whole, secrets in lists, and calls that were stopped."""
import asyncio
import dataclasses
import json
import subprocess
import sys
import threading
import time

import pytest

from cheema import (
    AuditLog,
    Cheema,
    JSONLinesAuditSink,
    LoggingAuditSink,
    MemoryAuditSink,
    SQLiteAuditSink,
)
from cheema.audit import AuditEvent, _chain_hash, verify_audit_chain
from cheema.testing import TestClient


@pytest.fixture(params=["sqlite", "jsonl"])
def store(request, tmp_path):
    if request.param == "sqlite":
        return lambda: SQLiteAuditSink(tmp_path / "a.db")
    return lambda: JSONLinesAuditSink(tmp_path / "a.jsonl")


def numbers(log):
    sink = log.sinks[0]
    events = sink.read() if hasattr(sink, "read") else [e.as_dict() for e in reversed(sink.query(limit=10_000))]
    return [e["details"]["_chain"]["seq"] for e in events]


def test_a_chain_written_by_many_threads(store):
    log = AuditLog([store()], chain=True)
    threads = [threading.Thread(target=lambda: [log.record("x") for _ in range(25)]) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert log.verify() == [] and numbers(log) == list(range(1, 301))


def test_processes_share_one_chain_in_sqlite(tmp_path):
    path = tmp_path / "a.db"
    code = (
        "import sys\nfrom cheema import AuditLog, SQLiteAuditSink\n"
        f"log = AuditLog([SQLiteAuditSink({str(path)!r})], chain_key='k')\n"
        "for i in range(40): log.record('x', details={'by': sys.argv[1]})\nassert log.failed == 0"
    )
    SQLiteAuditSink(path).query()  # the table is there
    running = [subprocess.Popen([sys.executable, "-c", code, str(n)]) for n in range(3)]
    assert [p.wait(30) for p in running] == [0, 0, 0]
    log = AuditLog([SQLiteAuditSink(path)], chain_key="k")
    assert log.verify() == [] and numbers(log) == list(range(1, 121))


def test_two_logs_on_one_table_take_turns(tmp_path):
    one, two = (AuditLog([SQLiteAuditSink(tmp_path / "a.db"), MemoryAuditSink()], chain=True) for _ in range(2))
    for log in (one, two, two, one, two):
        log.record("x")
    assert one.verify() == [] == two.verify()


def test_a_chain_goes_on_after_a_restart(store):
    for i in range(3):
        log = AuditLog([MemoryAuditSink(), store()], chain=True)
        log.record("x", details={"note": "a" * 70_000, "i": i})
        log.record("y", details={"quantities": {2: 5, 10: 1}})
        assert log.verify() == []
    assert numbers(AuditLog([store()])) == [1, 2, 3, 4, 5, 6]


def test_a_line_cut_by_a_crash(tmp_path):
    path = tmp_path / "a.jsonl"
    AuditLog([JSONLinesAuditSink(path)], chain=True).record("x")
    with open(path, "a") as fh:
        fh.write('{"action":"y","det')
    log = AuditLog([JSONLinesAuditSink(path)], chain=True)
    log.record("z")
    log.record("z")
    assert [e["action"] for e in log.sinks[0].read()] == ["x", "z", "z"] and log.verify() == []
    lines = path.read_text().splitlines()
    path.write_text("\n".join([lines[0], "[1]", *lines[1:]]) + "\n")
    assert log.verify() == []
    path.write_text("\n".join([lines[0], *lines[1:2], lines[2][:40], lines[3]]) + "\n")  # an event in the middle is cut
    assert log.verify() == ["events 2 to 2 are missing before event %s (z)" % json.loads(lines[3])["id"], "event 3 (z) doesn't follow the event before it"]


def age(sink, days, actions):
    sink._connect().execute(f"UPDATE audit_events SET timestamp = timestamp - ? WHERE action IN ({','.join('?' * len(actions))})", (days * 86400, *actions))


@pytest.mark.parametrize("key", [None, "k"])
def test_pruning_keeps_the_rest_verifiable(tmp_path, key):
    sink = SQLiteAuditSink(tmp_path / "a.db")
    log = AuditLog([sink], chain=True, chain_key=key)
    for action in ("old", "old", "older", "new", "new"):
        log.record(action)
    age(sink, 100, ["old", "older"])
    assert sink.prune(90) == 3 and log.verify() == []
    assert sink.prune(90) == 0 and log.verify() == []
    sink._connect().execute("DELETE FROM audit_events WHERE rowid = (SELECT min(rowid) FROM audit_events)")
    assert "events 4 to 4 are missing" in log.verify()[0]  # removed by other hands
    age(sink, 100, ["new"])
    assert sink.prune(90) == 1
    restarted = AuditLog([SQLiteAuditSink(tmp_path / "a.db")], chain=True, chain_key=key)
    restarted.record("next")
    assert restarted.verify() == [] and numbers(restarted) == [6]


def test_a_forged_note_about_pruning_is_noticed(tmp_path):
    sink = SQLiteAuditSink(tmp_path / "a.db")
    log = AuditLog([sink], chain_key="k")
    for _ in range(3):
        log.record("x")
    link = log.query()[1].details["_chain"]
    db = sink._connect()
    db.execute("DELETE FROM audit_events WHERE rowid <= 2")
    assert log.verify() == ["the chain starts at event 3, so earlier events are missing"]
    db.execute("CREATE TABLE audit_events_pruned (seq, hash, signature)")
    db.execute("INSERT INTO audit_events_pruned VALUES (?, ?, 'x')", (link["seq"], link["hash"]))
    assert "isn't signed" in log.verify()[0]


def test_pruning_an_unchained_log_is_as_before(tmp_path):
    sink = SQLiteAuditSink(tmp_path / "a.db")
    log = AuditLog([sink])
    for action in ("new", "old", "new"):
        log.record(action)
    age(sink, 100, ["old"])
    assert sink.prune(90) == 1 and [e.action for e in sink.query()] == ["new", "new"]


def test_a_full_memory_sink_is_no_tampering():
    log = AuditLog([MemoryAuditSink(keep=10)], chain=True)
    for _ in range(25):
        log.record("x")
    assert log.verify() == [] == log.verify(limit=5)
    del log.sinks[0]._events[4]
    assert "events 20 to 20 are missing" in log.verify()[0]
    log.sinks[0].clear()
    log.record("x")
    assert log.verify() == []


def test_changes_are_still_found(store):
    log = AuditLog([store()], chain=True)
    for i in range(4):
        log.record("x", actor=f"u{i}")
    events = [e if isinstance(e, dict) else e.as_dict() for e in (log.sinks[0].read() if hasattr(log.sinks[0], "read") else reversed(log.query()))]
    assert verify_audit_chain(events) == []
    for change in (lambda e: e.pop(1), lambda e: e.insert(1, e[2]), lambda e: e[2].update(actor="eve"), lambda e: e.pop(0), lambda e: e.reverse()):
        copy = json.loads(json.dumps(events))
        change(copy)
        assert verify_audit_chain(copy)


def test_damaged_events_are_reported_not_raised():
    memory = MemoryAuditSink()
    log = AuditLog([memory], chain=True)
    log.record("a")
    log.record("b")
    events = [json.loads(json.dumps(e.as_dict())) for e in reversed(memory.query())]

    def problems(change):
        copy = json.loads(json.dumps(events))
        change(copy[1])
        return verify_audit_chain(copy)

    assert problems(lambda e: None) == []
    for change in (
        lambda e: e.update(time="1999-01-01T00:00:00.000Z"), lambda e: e.pop("action"), lambda e: e.update(details="x"),
        lambda e: e["details"]["_chain"].update(hash="\xe9"), lambda e: e.update(timestamp="soon"), lambda e: e.update(timestamp=10**400),
        lambda e: e["details"]["_chain"].update(prev="\ud800"),
    ):
        assert problems(change)
    assert verify_audit_chain([{}, 5, None])


@dataclasses.dataclass
class Point:
    x: int


class Awkward:
    def __str__(self):
        raise RuntimeError


def test_any_details_can_be_recorded_in_a_chain(store):
    log = AuditLog([store(), MemoryAuditSink()], chain=True)
    shared = [1]
    for details in ({"m": {2: "a", 10: "b"}}, {1: "a", "b": 2}, {"p": Point(1), "l": threading.Lock(), "n": float("nan")}, {"s": {1}, (1, 2): 3}, {"a": Awkward()}, {"b": b"x"}, {"list": shared}):
        log.record("x", details=details)
    shared.append(2)
    assert log.verify() == [] and log.failed == 0
    assert AuditLog([log.sinks[1]], chain=True).verify() == []
    loop: dict = {}
    loop["self"] = [loop]
    log.record("x", details=loop)
    assert log.verify() == []


def test_half_characters_from_a_client_lose_no_event(tmp_path):
    sink = SQLiteAuditSink(tmp_path / "a.db")
    for log in (AuditLog([sink]), AuditLog([SQLiteAuditSink(tmp_path / "b.db")], chain=True)):
        log.record("auth.login", actor="ann\ud800", target="\udfff", details={"name": "\ud800"})
        log.record("auth.login", actor="J\u00fcrgen")
        assert log.failed == 0 and [e.actor for e in log.query()] == ["J\u00fcrgen", "ann?"]
    assert log.verify() == []


def test_a_store_that_fails_changes_no_answer_and_leaves_no_gap(tmp_path, monkeypatch):
    app = Cheema()
    app.use_audit(sinks=[SQLiteAuditSink(tmp_path / "none" / "a.db")], chain=True)

    @app.post("/x")
    async def act():
        app.audit("x")
        return 1

    with TestClient(app) as c:
        assert c.post("/x").status_code == 200

    sink = SQLiteAuditSink(tmp_path / "a.db")
    log = AuditLog([sink, LoggingAuditSink()], chain=True)
    log.record("a")
    with monkeypatch.context() as patch:
        patch.setattr(sink, "write", lambda event: 1 / 0)
        log.record("lost")
    log.record("b")
    assert log.failed == 1 and log.verify() == [] and [e.action for e in log.query()] == ["b", "a"]


def test_a_store_that_missed_an_event_says_so(tmp_path, monkeypatch):
    sink, lines = SQLiteAuditSink(tmp_path / "a.db"), JSONLinesAuditSink(tmp_path / "a.jsonl")
    log = AuditLog([sink, lines], chain=True)
    log.record("a")
    with monkeypatch.context() as patch:
        patch.setattr(sink, "write", lambda event: 1 / 0)
        log.record("b")
    log.record("c")
    assert "events 2 to 2 are missing" in log.verify()[0]
    assert verify_audit_chain(lines.read()) == []


def test_a_sink_may_record_an_event_itself():
    memory = MemoryAuditSink()

    class Echo:
        def write(self, event):
            if event.action == "x":
                log.record("echo")

    log = AuditLog([Echo(), memory], chain=True)
    done = threading.Thread(target=lambda: [log.record("x") for _ in range(3)], daemon=True)
    done.start()
    done.join(5)
    assert not done.is_alive() and len(memory) == 6 and log.verify() == []


def test_a_sink_of_ones_own_with_query_works_as_before():
    class Mine:
        def __init__(self):
            self.rows = []

        def write(self, event):
            self.rows.append(event)

        def query(self, *, limit=100, **_):
            return list(reversed(self.rows))[:limit]

    sink = Mine()
    for _ in range(2):
        log = AuditLog([sink], chain=True)
        log.record("x")
        assert log.verify() == []
    sink.rows.pop(0)
    assert log.verify() == ["the chain starts at event 2, so earlier events are missing"]


def test_chains_from_earlier_versions_still_verify():
    event = AuditEvent(action="order.paid", actor="ann", target="order:1", details={"n": 1, "\u00fc": [1.5, None]}, timestamp=1_700_000_000.25, id="e1")
    assert _chain_hash(event, 1, "", None) == "sha256:cf2214cc304bc06d02df437074e6eb5ab858c943e5a9bf4b17ab7cf2033329ba"
    assert _chain_hash(event, 2, "sha256:x", b"k") == "hmac-sha256:2d31a798c64f5193c3fa8e2b18673979f040ea79da8a0cdc6ccf2979b1dbbfc0"


def test_secrets_in_lists_are_masked():
    memory = MemoryAuditSink()
    AuditLog([memory]).record(
        "import", details={"users": [{"name": "a", "password": "hunter22"}], "t": ({"token": "tok_abc"}, 3), "urls": [["amqp://u:pw1@h"]], "passwords": ["x"]}
    )
    kept = memory.query()[0].details
    assert kept["users"] == [{"name": "a", "password": "******"}] and kept["t"] == ({"token": "******"}, 3)
    assert "pw1" not in str(kept["urls"]) and kept["passwords"] == "******"


def test_a_stopped_call_is_recorded():
    app, memory = Cheema(request_timeout=0.2), MemoryAuditSink()
    app.use_audit(AuditLog([memory]))

    @app.post("/refund")
    @app.audit.audited("order.refunded")
    async def refund():
        await asyncio.sleep(3)

    with TestClient(app) as c:
        assert c.post("/refund").status_code == 408
    [event] = memory.query()
    assert event.outcome == "failure" and event.details["error"].startswith("CancelledError")


def test_query_filters_agree(tmp_path):
    memory, table = MemoryAuditSink(), SQLiteAuditSink(tmp_path / "a.db")
    log = AuditLog([memory, table])
    for action in ("order.paid", "ORDER.x", "order_x", "order.%"):
        log.record(action)
    for wanted, count in (("order.*", 2), ("order.%", 1), ("ORDER.*", 1)):
        assert len(memory.query(action=wanted)) == len(table.query(action=wanted)) == count
    assert memory.query(limit=0) == [] == table.query(limit=0)


def test_recording_in_a_chain_stays_quick(tmp_path):
    log = AuditLog([SQLiteAuditSink(tmp_path / "a.db")], chain=True)
    started = time.perf_counter()
    for _ in range(200):
        log.record("x")
    assert time.perf_counter() - started < 5
