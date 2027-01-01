"""Audit events: a record of who did what, to what, and whether it worked.

``app.audit("order.cancelled", target="order:42")`` records an ``AuditEvent`` with the user,
time, request ID and trace ID (and, with ``request=req``, the client IP, method and path), and
writes it to every sink. Sinks:
``MemoryAuditSink`` (the last N events, for the actuator and tests), ``LoggingAuditSink`` (one
``audit`` event line on ``cheema.events``), ``JSONLinesAuditSink`` (a file) and
``SQLiteAuditSink`` (a table you can query). Standard library only.

A sink is any object with ``write(event)``; it is called in the request, so keep it quick.
A sink that raises is logged as ``audit.sink_failed`` and never fails the request.

``AuditLog(chain=True)`` makes the log tamper-evident: each event carries, in
``details["_chain"]``, its sequence number, the previous event's hash and its own hash, so
``verify_audit_chain()`` shows an edited, removed or reordered event.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import functools
import hashlib
import hmac
import inspect
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Iterator, Optional, Union

from .logs import log_event

__all__ = [
    "AuditEvent",
    "AuditLog",
    "MemoryAuditSink",
    "LoggingAuditSink",
    "JSONLinesAuditSink",
    "SQLiteAuditSink",
    "verify_audit_chain",
]

CHAIN_KEY = "_chain"

OUTCOMES = ("success", "failure", "denied")
_ACTOR_KEYS = ("sub", "username", "user_name", "email", "id", "name")


@dataclass
class AuditEvent:
    action: str
    actor: Optional[str] = None
    target: Optional[str] = None
    outcome: str = "success"
    details: dict[str, Any] = field(default_factory=dict)
    request_id: Optional[str] = None
    trace_id: Optional[str] = None
    ip: Optional[str] = None
    method: Optional[str] = None
    path: Optional[str] = None
    timestamp: float = field(default_factory=time.time)
    id: str = field(default_factory=lambda: uuid.uuid4().hex)

    @property
    def time(self) -> str:
        return datetime.fromtimestamp(self.timestamp, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["time"] = self.time
        return data


def actor_name(principal: Any) -> Optional[str]:
    """A short name for a user: a string as it is, else its ``sub``, ``username``, ``email``, ``id`` or ``name``."""
    if principal is None:
        return None
    if isinstance(principal, (str, int)):
        return str(principal)
    for key in _ACTOR_KEYS:
        value = principal.get(key) if isinstance(principal, dict) else getattr(principal, key, None)
        if value not in (None, ""):
            return str(value)
    return None


def _mask(details: dict[str, Any], extra: Iterable[str], inside: tuple[int, ...] = ()) -> dict[str, Any]:
    from .actuator import MASK, mask_value

    def item(key: str, value: Any, inside: tuple[int, ...]) -> Any:
        if isinstance(value, str):
            return mask_value(key, value, extra=extra)
        if isinstance(value, (dict, list, tuple)):
            if id(value) in inside or len(inside) > 50:  # it holds itself, or as good as
                return "..."
            inside = (*inside, id(value))
            if isinstance(value, dict):
                return _mask(value, extra, inside)
            items = [item(key, one, inside) for one in value]
            return items if isinstance(value, list) else tuple(items)
        return value

    out: dict[str, Any] = {}
    for key, value in details.items():
        if not isinstance(value, (str, dict)) and mask_value(str(key), "x", extra=extra) == MASK:
            out[key] = MASK
        else:
            out[key] = item(str(key), value, inside)
    return out


def _text(value: Any) -> Any:
    """Text without half characters (lone surrogates), which a database or file may refuse to store."""
    if isinstance(value, str) and not value.isascii():
        return value.encode("utf-8", "replace").decode("utf-8")
    return value


def _plain(value: Any) -> Any:
    """``value`` as plain JSON data, whatever it holds."""
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    try:
        return str(value)
    except Exception:
        return f"<{type(value).__name__}>"


def _stored_details(details: dict[str, Any]) -> dict[str, Any]:
    """``details`` as they will be read back from a file or a table, so that a hash of them still fits."""
    try:
        return json.loads(json.dumps(details, default=str))
    except Exception:
        pass
    try:
        return json.loads(json.dumps(_plain(details)))
    except Exception:
        return {"error": "the details could not be stored"}


def _since(value: Union[None, float, int, str, datetime]) -> Optional[float]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(value)
    except ValueError:
        text = value.strip().replace("Z", "+00:00")
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()


class MemoryAuditSink:
    """Keeps the last ``keep`` events in memory, newest first in ``query()``."""

    def __init__(self, keep: int = 1000):
        if keep < 1:
            raise ValueError("keep must be at least 1")
        self._events: collections.deque[AuditEvent] = collections.deque(maxlen=keep)
        self._dropped = False  # whether events were ever let go of
        self._lock = threading.Lock()

    def write(self, event: AuditEvent) -> None:
        with self._lock:
            self._dropped = self._dropped or len(self._events) == self._events.maxlen
            self._events.append(event)

    def query(self, *, action: Optional[str] = None, actor: Optional[str] = None, outcome: Optional[str] = None, since: Any = None, limit: int = 100) -> list[AuditEvent]:
        if limit == 0:
            return []
        after = _since(since)
        with self._lock:
            events = list(self._events)
        out: list[AuditEvent] = []
        for event in reversed(events):
            if action and not _action_matches(event.action, action):
                continue
            if actor and event.actor != actor:
                continue
            if outcome and event.outcome != outcome:
                continue
            if after is not None and event.timestamp < after:
                continue
            out.append(event)
            if len(out) >= limit:
                break
        return out

    def clear(self) -> None:
        with self._lock:
            self._events.clear()
            self._dropped = True

    def __len__(self) -> int:
        return len(self._events)

    def _chain_events(self, limit: int) -> tuple[list[Any], Optional[tuple[int, str]], list[str]]:
        with self._lock:
            whole = not self._dropped
            events = list(self._events)
        return events[-limit:], (0, "") if whole and len(events) <= limit else None, []


def _action_matches(action: str, wanted: str) -> bool:
    """``order.*`` matches every action under ``order.``; anything else must match exactly."""
    if wanted.endswith(".*"):
        return action.startswith(wanted[:-1])
    return action == wanted


class LoggingAuditSink:
    """Writes each event as an ``audit`` event line on the ``cheema.events`` logger (JSON with JSON logs)."""

    def __init__(self, level: int = logging.INFO):
        self.level = level

    def write(self, event: AuditEvent) -> None:
        data = event.as_dict()
        data.pop("timestamp", None)
        data["audit_id"] = data.pop("id")
        data["audit_action"] = data.pop("action")
        log_event("audit", level=self.level, message=f"audit {event.action} {event.outcome}", **data)


class JSONLinesAuditSink:
    """Appends each event as one JSON line to ``path``. Safe across threads; use one file per process.

    With ``AuditLog(chain=True)`` one file per process is needed: two processes can't see each
    other's newest event in time to continue one chain. ``SQLiteAuditSink`` can share one.
    """

    def __init__(self, path: Union[str, os.PathLike[str]]):
        self.path = os.fspath(path)
        self._lock = threading.Lock()
        self._ends_cleanly = False  # not looked at yet

    def write(self, event: AuditEvent) -> None:
        line = json.dumps(event.as_dict(), default=str, separators=(",", ":")) + "\n"
        with self._lock:
            if not self._ends_cleanly:
                line = self._after_a_cut_line() + line
            self._ends_cleanly = False
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line)
            self._ends_cleanly = True

    def _after_a_cut_line(self) -> str:
        """A new line, when the file ends in the middle of one because of a crash."""
        with contextlib.suppress(OSError), open(self.path, "rb") as fh:
            fh.seek(-1, os.SEEK_END)
            return "" if fh.read(1) == b"\n" else "\n"
        return ""

    def read(self) -> list[dict[str, Any]]:
        """Every event in the file, oldest first, as dicts (for ``verify_audit_chain()``).

        A line that isn't an event, such as one that a crash cut short, is left out and logged.
        In a chained log a lost event still shows, by its missing number.
        """
        events: list[dict[str, Any]] = []
        bad = 0
        try:
            with open(self.path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if line.strip():
                        event = _event_line(line)
                        if event is None:
                            bad += 1
                        else:
                            events.append(event)
        except FileNotFoundError:
            return []
        if bad:
            log_event("audit.unreadable_lines", level=logging.WARNING, path=self.path, lines=bad)
        return events

    def last_event(self) -> Optional[dict[str, Any]]:
        """The newest event in the file, read from its end, or ``None``."""
        try:
            with open(self.path, "rb") as fh:
                position = fh.seek(0, os.SEEK_END)
                rest: list[bytes] = []  # the pieces of a line whose start hasn't been read yet, last one first
                while position > 0:
                    size = min(65536, position)
                    position -= size
                    fh.seek(position)
                    first, *lines = fh.read(size).split(b"\n")
                    if not lines:
                        rest.append(first)
                        continue
                    lines[-1] += b"".join(reversed(rest))
                    rest = [first]
                    for raw in reversed(lines):
                        event = _event_line(raw) if raw.strip() else None
                        if event is not None:
                            return event
                return _event_line(b"".join(reversed(rest)))
        except FileNotFoundError:
            return None

    def _chain_events(self, limit: int) -> tuple[list[Any], Optional[tuple[int, str]], list[str]]:
        events = self.read()
        return events[-limit:], (0, "") if len(events) <= limit else None, []


def _event_line(raw: Union[str, bytes]) -> Optional[dict[str, Any]]:
    try:
        event = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return event if isinstance(event, dict) else None


def _chain_link(details: Any) -> Optional[tuple[int, str]]:
    """The number and hash of a chained event, from its details."""
    link = details.get(CHAIN_KEY) if isinstance(details, dict) else None
    if not isinstance(link, dict) or not isinstance(link.get("hash"), str) or type(link.get("seq")) is not int:
        return None
    return link["seq"], link["hash"]


class SQLiteAuditSink:
    """Stores events in a SQLite table (``audit_events``) that ``query()`` and the actuator read.

    Works for several worker processes sharing one file, with ``AuditLog(chain=True)`` too.
    ``prune(days)`` deletes older events. In a chained log it notes up to where, so the rest still
    verifies; with a ``chain_key``, call it on the sink that the ``AuditLog`` uses, which signs the note.
    """

    _COLUMNS = ("id", "timestamp", "action", "actor", "target", "outcome", "details", "request_id", "trace_id", "ip", "method", "path")

    def __init__(self, path: Union[str, os.PathLike[str]], *, table: str = "audit_events"):
        if not table.replace("_", "").isalnum():
            raise ValueError("table must be letters, digits and '_'")
        self.path = os.fspath(path)
        self.table = table
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._chain_key: Optional[bytes] = None  # set by the AuditLog

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            conn = sqlite3.connect(self.path, timeout=10, check_same_thread=False, isolation_level=None)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS {self.table} (id TEXT PRIMARY KEY, timestamp REAL NOT NULL, action TEXT NOT NULL, "
                "actor TEXT, target TEXT, outcome TEXT NOT NULL, details TEXT, request_id TEXT, trace_id TEXT, ip TEXT, method TEXT, path TEXT)"
            )
            conn.execute(f"CREATE INDEX IF NOT EXISTS {self.table}_ts ON {self.table}(timestamp)")
            self._conn = conn
        return self._conn

    def write(self, event: AuditEvent) -> None:
        row = (
            event.id, event.timestamp, event.action, event.actor, event.target, event.outcome,
            json.dumps(event.details, default=str), event.request_id, event.trace_id, event.ip, event.method, event.path,
        )
        with self._lock:
            self._connect().execute(f"INSERT INTO {self.table} VALUES ({', '.join('?' * len(row))})", row)

    def query(self, *, action: Optional[str] = None, actor: Optional[str] = None, outcome: Optional[str] = None, since: Any = None, limit: int = 100) -> list[AuditEvent]:
        where: list[str] = []
        params: list[Any] = []
        if action:
            if action.endswith(".*"):
                where.append("substr(action, 1, ?) = ?")
                params += [len(action) - 1, action[:-1]]
            else:
                where.append("action = ?")
                params.append(action)
        if actor:
            where.append("actor = ?")
            params.append(actor)
        if outcome:
            where.append("outcome = ?")
            params.append(outcome)
        after = _since(since)
        if after is not None:
            where.append("timestamp >= ?")
            params.append(after)
        sql = f"SELECT {', '.join(self._COLUMNS)} FROM {self.table}"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY timestamp DESC, rowid DESC LIMIT ?"
        params.append(int(limit))
        with self._lock:
            rows = self._connect().execute(sql, params).fetchall()
        return [self._event(row) for row in rows]

    def _event(self, row: tuple[Any, ...]) -> AuditEvent:
        data = dict(zip(self._COLUMNS, row))
        data["details"] = json.loads(data["details"] or "{}")
        return AuditEvent(**data)

    @contextlib.contextmanager
    def _exclusive(self) -> Iterator[sqlite3.Connection]:
        """A transaction that no other thread or process can write during."""
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

    def write_chained(self, event: AuditEvent, link: Callable[[Optional[tuple[int, str]]], None]) -> None:
        """Store ``event`` after ``link(newest)`` has chained it to the newest event here, whoever wrote that."""
        with self._exclusive() as conn:
            link(self._newest_link(conn))
            self.write(event)

    def _links(self, conn: sqlite3.Connection, where: str, params: tuple[Any, ...], order: str, limit: int) -> list[tuple[int, int, str]]:
        """``(rowid, seq, hash)`` of chained events. Rows are in the order they were written."""
        sql = f"SELECT rowid, details FROM {self.table} WHERE details LIKE ? AND {where} ORDER BY rowid {order}"
        out: list[tuple[int, int, str]] = []
        for rowid, details in conn.execute(sql, (f'%"{CHAIN_KEY}"%', *params)):
            link = _chain_link(_event_line(details))
            if link is not None:
                out.append((rowid, *link))
                if len(out) == limit:
                    break
        return out

    def _newest_link(self, conn: sqlite3.Connection) -> Optional[tuple[int, str]]:
        found = self._links(conn, "1", (), "DESC", 1)
        if found:
            return found[0][1:]
        note = self._pruned(conn)
        return note[:2] if note else None

    def _pruned(self, conn: sqlite3.Connection) -> Optional[tuple[int, str, str]]:
        """The number and hash of the last event that ``prune()`` removed, and the signature of that note."""
        try:
            return conn.execute(f"SELECT seq, hash, signature FROM {self.table}_pruned ORDER BY seq DESC LIMIT 1").fetchone()
        except sqlite3.OperationalError:  # no such table: nothing was pruned
            return None

    def _chain_events(self, limit: int) -> tuple[list[Any], Optional[tuple[int, str]], list[str]]:
        # By the order of writing, with some to spare: older versions could write two events the wrong way round.
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN")
            try:
                rows = conn.execute(f"SELECT {', '.join(self._COLUMNS)} FROM {self.table} ORDER BY rowid DESC LIMIT ?", (limit + 100,)).fetchall()
                note = self._pruned(conn)
            finally:
                conn.execute("COMMIT")
        events = [self._event(row) for row in reversed(rows)]
        if len(events) > limit:
            return _in_chain_order(events)[-limit:], None, []
        if note is None:
            return events, (0, ""), []
        if not hmac.compare_digest(str(note[2]).encode(), _sign_pruned(note[0], note[1], self._chain_key).encode()):
            return events, None, [f"the note that prune() removed the events up to {note[0]} isn't signed with this chain key"]
        return events, note[:2], []

    def prune(self, days: float) -> int:
        """Delete events older than ``days``. Returns how many were deleted."""
        cutoff = time.time() - days * 86400
        with self._exclusive() as conn:
            old = f"DELETE FROM {self.table} WHERE timestamp < ?"
            if not self._links(conn, "timestamp < ?", (cutoff,), "DESC", 1):
                return conn.execute(old, (cutoff,)).rowcount
            # A chained log loses its beginning only, up to a number that the note then names.
            first_kept = conn.execute(f"SELECT min(rowid) FROM {self.table} WHERE timestamp >= ?", (cutoff,)).fetchone()[0]
            kept = self._links(conn, "rowid >= ?", (first_kept,), "ASC", 200) if first_kept is not None else []
            lowest = min((seq for _, seq, _ in kept), default=None)
            going = self._links(conn, "1" if first_kept is None else "rowid < ?", () if first_kept is None else (first_kept,), "DESC", 200)
            stay = [rowid for rowid, seq, _ in going if lowest is not None and seq >= lowest]
            last = max(((seq, digest) for _, seq, digest in going if lowest is None or seq < lowest), default=None)
            params: list[Any] = [cutoff]
            if first_kept is not None:
                old += " AND rowid < ?"
                params.append(first_kept)
            if stay:
                old += f" AND rowid NOT IN ({', '.join('?' * len(stay))})"
                params += stay
            count = conn.execute(old, params).rowcount
            if last is not None:
                conn.execute(f"CREATE TABLE IF NOT EXISTS {self.table}_pruned (seq INTEGER NOT NULL, hash TEXT NOT NULL, signature TEXT NOT NULL)")
                conn.execute(f"DELETE FROM {self.table}_pruned")
                conn.execute(f"INSERT INTO {self.table}_pruned VALUES (?, ?, ?)", (*last, _sign_pruned(*last, self._chain_key)))
            return count

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


def _sign_pruned(seq: int, digest: str, key: Optional[bytes]) -> str:
    text = f"pruned:{seq}:{digest}".encode()
    return hmac.new(key, text, hashlib.sha256).hexdigest() if key else hashlib.sha256(text).hexdigest()


class AuditLog:
    """Records audit events to its sinks. ``app.audit`` is one; call it to record an event.

    - ``sinks``: defaults to ``[MemoryAuditSink(), LoggingAuditSink()]``.
    - ``mask``: extra words that mark a ``details`` key as secret (passwords, tokens and keys
      are always masked).
    - ``actor``: a function turning a user object into the name stored as ``actor`` (default:
      a string as it is, else ``sub``, ``username``, ``email``, ``id`` or ``name``).
    - ``chain``: make the log tamper-evident. Each event gets ``details["_chain"]`` with its
      ``seq``, the ``prev`` event's hash and its own ``hash`` (SHA-256, or HMAC-SHA256 with
      ``chain_key``, which stops someone who can edit the store from recomputing the chain).
      The chain carries on from the newest event in the sinks. Worker processes can share one
      chain in a ``SQLiteAuditSink``; give each its own ``JSONLinesAuditSink`` file. Events are
      written one at a time. Check the chain with ``verify()`` or ``verify_audit_chain()``.
    """

    def __init__(
        self,
        sinks: Optional[Iterable[Any]] = None,
        *,
        mask: Iterable[str] = (),
        actor: Optional[Callable[[Any], Optional[str]]] = None,
        chain: bool = False,
        chain_key: Union[None, str, bytes] = None,
    ):
        self.sinks: list[Any] = list(sinks) if sinks is not None else [MemoryAuditSink(), LoggingAuditSink()]
        for sink in self.sinks:
            if not callable(getattr(sink, "write", None)):
                raise TypeError(f"{sink!r} has no write(event) method")
        self.mask = tuple(mask)
        self.actor_name = actor or actor_name
        self.recorded = 0
        self.failed = 0
        self.chain = bool(chain) or chain_key is not None
        self._chain_key = chain_key.encode() if isinstance(chain_key, str) else chain_key
        # Held while an event is written, so that events are stored in the order of their numbers.
        # A sink may itself record one, such as a logging handler that does.
        self._chain_lock = threading.RLock()
        self._chain_head: Optional[tuple[int, str]] = None
        if self.chain:
            for sink in self.sinks:
                if isinstance(sink, SQLiteAuditSink):
                    sink._chain_key = self._chain_key

    def _chain_start(self) -> tuple[int, str]:
        """Carry on from the newest chained event in any sink that can tell (the furthest along wins)."""
        best = (0, "")
        for sink in self.sinks:
            query, last = getattr(sink, "query", None), getattr(sink, "last_event", None)
            try:
                found = list(query(limit=1)) if callable(query) else []
                if callable(last):
                    found.append(last())
            except Exception:  # writing to it will fail as well, and that is logged
                continue
            for event in found:
                link = _chain_link(event.details if isinstance(event, AuditEvent) else (event or {}).get("details"))
                if link is not None and link[0] > best[0]:
                    best = link
        return best

    def _link(self, event: AuditEvent, newest: Optional[tuple[int, str]] = None) -> None:
        """Chain ``event`` to the one before it: the last from here, or ``newest`` in a store that others write to."""
        if self._chain_head is None:
            self._chain_head = self._chain_start()
        head = newest if newest is not None and newest[0] >= self._chain_head[0] else self._chain_head
        seq, prev = head[0] + 1, head[1]
        event.timestamp = time.time()
        event.details.pop(CHAIN_KEY, None)
        digest = _chain_hash(event, seq, prev, self._chain_key)
        event.details[CHAIN_KEY] = {"seq": seq, "prev": prev, "hash": digest}
        self._chain_head = (seq, digest)

    def _write_chained(self, event: AuditEvent) -> None:
        event.details = _stored_details(event.details)
        with self._chain_lock:
            before = self._chain_head
            shared = next((s for s in self.sinks if isinstance(s, SQLiteAuditSink)), None)
            stored = False
            if shared is not None:
                try:
                    shared.write_chained(event, functools.partial(self._link, event))
                    stored = True
                except Exception as exc:
                    self._sink_failed(shared, event, exc)
                    self._chain_head = before
            if not stored:
                self._link(event)
            mine = self._chain_head
            for sink in self.sinks:
                if sink is not shared and self._write(sink, event) and not isinstance(sink, LoggingAuditSink):
                    stored = True
            # An event that no store took leaves its number to the next one. Log lines are no store.
            if not stored and self._chain_head == mine and any(not isinstance(s, LoggingAuditSink) for s in self.sinks):
                self._chain_head = before

    def _write(self, sink: Any, event: AuditEvent) -> bool:
        try:
            sink.write(event)
            return True
        except Exception as exc:
            self._sink_failed(sink, event, exc)
            return False

    def _sink_failed(self, sink: Any, event: AuditEvent, exc: Exception) -> None:
        self.failed += 1
        log_event("audit.sink_failed", level=logging.ERROR, sink=type(sink).__name__, action=event.action, error_kind=type(exc).__name__, error_message=str(exc)[:200])

    def verify(self, limit: int = 10_000) -> list[str]:
        """Check the chain over the newest ``limit`` events. An empty list means it holds.

        Events come from the first sink that can read them back and outlives a restart
        (``SQLiteAuditSink``, ``JSONLinesAuditSink``, or one of your own with ``query()``), or else
        from memory. Events that ``prune()`` or a full ``MemoryAuditSink`` dropped aren't missed.
        """
        # A table may be shared by processes that each have a file of their own, so it comes first.
        for sink in sorted(self.sinks, key=lambda s: 2 if isinstance(s, MemoryAuditSink) else not callable(getattr(s, "query", None))):
            if callable(getattr(sink, "_chain_events", None)):
                events, start, problems = sink._chain_events(limit)
            elif callable(getattr(sink, "query", None)):
                events = list(reversed(list(sink.query(limit=limit))))
                start, problems = (0, "") if len(events) < limit else None, []
            elif callable(getattr(sink, "read", None)):
                events = sink.read()
                start, problems = (0, "") if len(events) <= limit else None, []
                events = events[-limit:]
            else:
                continue
            return problems + _check_chain(_in_chain_order(events), self._chain_key, start)
        return ["no sink here can read events back; read them yourself and use verify_audit_chain()"]

    def record(
        self,
        action: str,
        *,
        actor: Any = None,
        target: Any = None,
        outcome: str = "success",
        details: Optional[dict[str, Any]] = None,
        request: Any = None,
    ) -> AuditEvent:
        """Record one event and return it. ``actor`` defaults to the user the last role or scope check let through."""
        if not action or not isinstance(action, str):
            raise ValueError("action must be a non-empty string")
        if outcome not in OUTCOMES:
            raise ValueError(f"outcome must be one of {', '.join(OUTCOMES)}")
        if actor is None:
            from .authz import current_principal

            actor = current_principal()
        from .logs import get_trace_context
        from .observability import get_request_id

        trace = get_trace_context()
        event = AuditEvent(
            action=_text(action),
            actor=_text(self.actor_name(actor) if not isinstance(actor, str) else actor),
            target=None if target is None else _text(str(target)),
            outcome=outcome,
            details=_mask(dict(details or {}), self.mask),
            request_id=_text(get_request_id()),
            trace_id=trace.trace_id if trace else None,
        )
        if request is not None:
            scope = getattr(request, "scope", None) or {}
            client = scope.get("client")
            event.ip = client[0] if client else None
            event.method = scope.get("method")
            event.path = _text(scope.get("path"))
        self.recorded += 1
        if self.chain:
            self._write_chained(event)
            return event
        for sink in self.sinks:
            self._write(sink, event)
        return event

    __call__ = record

    def record_nowait(self, action: str, **kwargs: Any) -> Optional[AuditEvent]:
        """``record()`` that never raises, for places where an audit problem must not change the answer."""
        try:
            return self.record(action, **kwargs)
        except Exception:
            return None

    def query(self, *, action: Optional[str] = None, actor: Optional[str] = None, outcome: Optional[str] = None, since: Any = None, limit: int = 100) -> list[AuditEvent]:
        """Events from the first sink that can be searched (memory or SQLite), newest first."""
        for sink in self.sinks:
            query = getattr(sink, "query", None)
            if callable(query):
                return list(query(action=action, actor=actor, outcome=outcome, since=since, limit=limit))
        return []

    @property
    def searchable(self) -> bool:
        return any(callable(getattr(s, "query", None)) for s in self.sinks)

    def info(self) -> dict[str, Any]:
        return {"sinks": [type(s).__name__ for s in self.sinks], "searchable": self.searchable, "recorded": self.recorded, "failed": self.failed}

    def audited(self, action: str, *, target: Union[None, str, Callable[..., Any]] = None, details: Optional[Callable[..., dict[str, Any]]] = None):
        """Decorate a handler or function so each call is recorded as ``action``.

        ``target`` is the name of a parameter (``"order_id"``) or a function of the call's
        keyword arguments. An exception records ``outcome="failure"`` (or ``"denied"`` for a
        401 or 403) with the error, then is raised as usual. So does a call that is stopped before
        it ends, such as by ``request_timeout``.
        """

        def pick_target(kwargs: dict[str, Any]) -> Any:
            if target is None:
                return None
            if callable(target):
                return target(**kwargs)
            return kwargs.get(target)

        def pick_request(kwargs: dict[str, Any]) -> Any:
            from .request import Request

            for value in kwargs.values():
                if isinstance(value, Request):
                    return value
            return None

        def finish(kwargs: dict[str, Any], exc: Optional[BaseException]) -> None:
            try:
                extra = dict(details(**kwargs)) if details else {}
            except Exception:
                extra = {}
            outcome = "success"
            if exc is not None:
                status = getattr(exc, "status", None)
                outcome = "denied" if status in (401, 403) else "failure"
                extra["error"] = f"{type(exc).__name__}: {exc}"[:300]
                if status is not None:
                    extra["status"] = status
            try:
                where = pick_target(kwargs)
            except Exception:
                where = None
            self.record_nowait(action, target=where, outcome=outcome, details=extra, request=pick_request(kwargs))

        def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
            sig = inspect.signature(fn)

            def bound(args: tuple, kwargs: dict[str, Any]) -> dict[str, Any]:
                try:
                    b = sig.bind_partial(*args, **kwargs)
                    return dict(b.arguments)
                except TypeError:
                    return dict(kwargs)

            if inspect.iscoroutinefunction(fn):
                @functools.wraps(fn)
                async def awrapper(*args: Any, **kwargs: Any) -> Any:
                    try:
                        result = await fn(*args, **kwargs)
                    except (Exception, asyncio.CancelledError) as exc:  # cancelled: by request_timeout, for one
                        finish(bound(args, kwargs), exc)
                        raise
                    finish(bound(args, kwargs), None)
                    return result

                return awrapper

            @functools.wraps(fn)
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                try:
                    result = fn(*args, **kwargs)
                except Exception as exc:
                    finish(bound(args, kwargs), exc)
                    raise
                finish(bound(args, kwargs), None)
                return result

            return wrapper

        return deco


def _chain_hash(event: AuditEvent, seq: int, prev: str, key: Optional[bytes]) -> str:
    data = asdict(event)
    details = dict(data.get("details") or {})
    details.pop(CHAIN_KEY, None)
    data["details"] = details
    data["seq"] = seq
    data["prev"] = prev
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    if key:
        return "hmac-sha256:" + hmac.new(key, canonical, hashlib.sha256).hexdigest()
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def verify_audit_chain(events: Iterable[Union[AuditEvent, dict[str, Any]]], *, key: Union[None, str, bytes] = None, from_start: bool = True) -> list[str]:
    """Check a chained audit log, oldest event first. Returns the problems found (none means it holds).

    It finds an edited event (its hash no longer matches), a removed or reordered one (a gap in
    ``seq`` or a ``prev`` that doesn't match) and events without a chain. With ``from_start``
    the first event must be number 1. Events can be ``AuditEvent`` objects or their dicts, as
    read back from a JSON-lines file. Removing the newest events leaves no gap, so keep the
    latest hash somewhere else too (a daily log line, another system) and compare.
    """
    return _check_chain(events, key.encode() if isinstance(key, str) else key, (0, "") if from_start else None)


def _in_chain_order(events: list[Any]) -> list[Any]:
    """``events`` by their numbers, which the hashes cover. One without a number stays after the one before it."""
    keyed: list[tuple[int, int, Any]] = []
    last = 0
    for i, event in enumerate(events):
        link = _chain_link(event.details if isinstance(event, AuditEvent) else event.get("details"))
        last = link[0] if link else last
        keyed.append((last, i, event))
    return [event for _, _, event in sorted(keyed, key=lambda item: item[:2])]


def _as_event(item: Any) -> tuple[Optional[AuditEvent], str]:
    """An event read back from somewhere, or what is wrong with it."""
    if isinstance(item, AuditEvent):
        return item, ""
    try:
        data = dict(item)
        event = AuditEvent(**{k: v for k, v in data.items() if k in AuditEvent.__dataclass_fields__})
        if "time" in data and data["time"] != event.time:  # the same moment as ``timestamp``, for people
            return event, f"event {event.id} ({event.action}) was changed after it was recorded: its time isn't its timestamp"
        return event, ""
    except Exception:
        name = item.get("id") if isinstance(item, dict) else None
        return None, f"event {name or '(no id)'} is damaged: parts of it are missing or of the wrong kind"


def _check_chain(events: Iterable[Any], key: Optional[bytes], start: Optional[tuple[int, str]]) -> list[str]:
    """``start`` is the number and hash that the first event must follow, if that is known."""
    problems: list[str] = []
    prev_seq: Optional[int] = None
    prev_hash: Optional[str] = None
    if start is not None and start[0] > 0:
        prev_seq, prev_hash = start
    for item in events:
        event, problem = _as_event(item)
        if problem:
            problems.append(problem)
        if event is None:
            prev_seq, prev_hash, start = None, None, None
            continue
        link = event.details.get(CHAIN_KEY) if isinstance(event.details, dict) else None
        if not isinstance(link, dict):
            problems.append(f"event {event.id} ({event.action}) has no chain link")
            prev_seq, prev_hash = None, None
            continue
        seq, prev, digest = link.get("seq"), link.get("prev"), link.get("hash")
        if not isinstance(seq, int) or not isinstance(prev, str) or not isinstance(digest, str):
            problems.append(f"event {event.id} ({event.action}) has a malformed chain link")
            continue
        if prev_seq is None and start is not None and seq != 1:
            problems.append(f"the chain starts at event {seq}, so earlier events are missing")
        if prev_seq is not None and seq != prev_seq + 1:
            problems.append(f"events {prev_seq + 1} to {seq - 1} are missing before event {event.id} ({event.action})")
        if prev_hash is not None and not hmac.compare_digest(prev.encode("utf-8", "replace"), prev_hash.encode("utf-8", "replace")):
            problems.append(f"event {seq} ({event.action}) doesn't follow the event before it")
        try:
            intact = hmac.compare_digest(_chain_hash(event, seq, prev, key).encode(), digest.encode("utf-8", "replace"))
        except Exception:  # values that no event could have been recorded with
            intact = False
        if not intact:
            problems.append(f"event {seq} ({event.action}) was changed after it was recorded")
        prev_seq, prev_hash = seq, digest
    return problems
