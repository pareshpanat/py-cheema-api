"""Audit events: a record of who did what, to what, and whether it worked.

``app.audit("order.cancelled", target="order:42")`` records an ``AuditEvent`` with the user,
time, request ID, trace ID, client IP, method and path, and writes it to every sink. Sinks:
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

import collections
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
from typing import Any, Callable, Iterable, Optional, Union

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


def _mask(details: dict[str, Any], extra: Iterable[str]) -> dict[str, Any]:
    from .actuator import MASK, mask_value

    out: dict[str, Any] = {}
    for key, value in details.items():
        if isinstance(value, dict):
            out[key] = _mask(value, extra)
        elif isinstance(value, str):
            out[key] = mask_value(str(key), value, extra=extra)
        elif mask_value(str(key), "x", extra=extra) == MASK:
            out[key] = MASK
        else:
            out[key] = value
    return out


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
        self._lock = threading.Lock()

    def write(self, event: AuditEvent) -> None:
        with self._lock:
            self._events.append(event)

    def query(self, *, action: Optional[str] = None, actor: Optional[str] = None, outcome: Optional[str] = None, since: Any = None, limit: int = 100) -> list[AuditEvent]:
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

    def __len__(self) -> int:
        return len(self._events)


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
    """Appends each event as one JSON line to ``path``. Safe across threads; one file per process is simplest."""

    def __init__(self, path: Union[str, os.PathLike[str]]):
        self.path = os.fspath(path)
        self._lock = threading.Lock()

    def write(self, event: AuditEvent) -> None:
        line = json.dumps(event.as_dict(), default=str, separators=(",", ":"))
        with self._lock:
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    def read(self) -> list[dict[str, Any]]:
        """Every event in the file, oldest first, as dicts (for ``verify_audit_chain()``)."""
        try:
            with open(self.path, encoding="utf-8") as fh:
                return [json.loads(line) for line in fh if line.strip()]
        except FileNotFoundError:
            return []

    def last_event(self) -> Optional[dict[str, Any]]:
        """The newest event in the file, read from its end, or ``None``."""
        try:
            with open(self.path, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 65536))
                tail = fh.read().splitlines()
        except FileNotFoundError:
            return None
        for raw in reversed(tail):
            if raw.strip():
                try:
                    return json.loads(raw)
                except ValueError:
                    return None
        return None


class SQLiteAuditSink:
    """Stores events in a SQLite table (``audit_events``) that ``query()`` and the actuator read.

    Works for several worker processes sharing one file. ``prune(days)`` deletes older events.
    """

    _COLUMNS = ("id", "timestamp", "action", "actor", "target", "outcome", "details", "request_id", "trace_id", "ip", "method", "path")

    def __init__(self, path: Union[str, os.PathLike[str]], *, table: str = "audit_events"):
        if not table.replace("_", "").isalnum():
            raise ValueError("table must be letters, digits and '_'")
        self.path = os.fspath(path)
        self.table = table
        self._lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None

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
                where.append("action LIKE ? ESCAPE '\\'")
                params.append(action[:-1].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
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
        sql += " ORDER BY timestamp DESC LIMIT ?"
        params.append(int(limit))
        with self._lock:
            rows = self._connect().execute(sql, params).fetchall()
        out = []
        for row in rows:
            data = dict(zip(self._COLUMNS, row))
            data["details"] = json.loads(data["details"] or "{}")
            out.append(AuditEvent(**data))
        return out

    def prune(self, days: float) -> int:
        """Delete events older than ``days``. Returns how many were deleted."""
        cutoff = time.time() - days * 86400
        with self._lock:
            cur = self._connect().execute(f"DELETE FROM {self.table} WHERE timestamp < ?", (cutoff,))
            return cur.rowcount

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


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
      The chain carries on from the newest event in the first searchable sink. Check it with
      ``verify()`` or ``verify_audit_chain()``.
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
        self._chain_lock = threading.Lock()
        self._chain_head: Optional[tuple[int, str]] = None

    def _chain_start(self) -> tuple[int, str]:
        """Carry on from the newest chained event in any sink that can tell (the furthest along wins)."""
        best = (0, "")
        candidates: list[Any] = list(self.query(limit=1))
        for sink in self.sinks:
            last = getattr(sink, "last_event", None)
            if callable(last):
                candidates.append(last())
        for event in candidates:
            details = (event.details if isinstance(event, AuditEvent) else (event or {}).get("details")) or {}
            link = details.get(CHAIN_KEY) if isinstance(details, dict) else None
            if isinstance(link, dict) and isinstance(link.get("hash"), str) and int(link.get("seq", 0)) > best[0]:
                best = (int(link["seq"]), link["hash"])
        return best

    def _link(self, event: AuditEvent) -> None:
        with self._chain_lock:
            if self._chain_head is None:
                self._chain_head = self._chain_start()
            seq, prev = self._chain_head
            seq += 1
            digest = _chain_hash(event, seq, prev, self._chain_key)
            event.details[CHAIN_KEY] = {"seq": seq, "prev": prev, "hash": digest}
            self._chain_head = (seq, digest)

    def verify(self, limit: int = 10_000) -> list[str]:
        """Check the chain over the newest ``limit`` events. An empty list means it holds.

        Events come from the first searchable sink (memory or SQLite), or else from a
        ``JSONLinesAuditSink`` file.
        """
        if self.searchable:
            events: list[Any] = list(reversed(self.query(limit=limit)))
        else:
            reader = next((s for s in self.sinks if callable(getattr(s, "read", None))), None)
            if reader is None:
                return ["no sink here can read events back; read them yourself and use verify_audit_chain()"]
            events = reader.read()[-limit:]
        return verify_audit_chain(events, key=self._chain_key, from_start=len(events) < limit)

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
            action=action,
            actor=self.actor_name(actor) if not isinstance(actor, str) else actor,
            target=None if target is None else str(target),
            outcome=outcome,
            details=_mask(dict(details or {}), self.mask),
            request_id=get_request_id(),
            trace_id=trace.trace_id if trace else None,
        )
        if request is not None:
            scope = getattr(request, "scope", None) or {}
            client = scope.get("client")
            event.ip = client[0] if client else None
            event.method = scope.get("method")
            event.path = scope.get("path")
        if self.chain:
            self._link(event)
        self.recorded += 1
        for sink in self.sinks:
            try:
                sink.write(event)
            except Exception as exc:
                self.failed += 1
                log_event("audit.sink_failed", level=logging.ERROR, sink=type(sink).__name__, action=action, error_kind=type(exc).__name__, error_message=str(exc)[:200])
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
        401 or 403) with the error, then is raised as usual.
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
                    except Exception as exc:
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
    secret = key.encode() if isinstance(key, str) else key
    problems: list[str] = []
    prev_seq: Optional[int] = None
    prev_hash: Optional[str] = None
    names = {f for f in AuditEvent.__dataclass_fields__}
    for item in events:
        event = item if isinstance(item, AuditEvent) else AuditEvent(**{k: v for k, v in dict(item).items() if k in names})
        link = (event.details or {}).get(CHAIN_KEY)
        if not isinstance(link, dict):
            problems.append(f"event {event.id} ({event.action}) has no chain link")
            prev_seq, prev_hash = None, None
            continue
        seq, prev, digest = link.get("seq"), link.get("prev"), link.get("hash")
        if not isinstance(seq, int) or not isinstance(prev, str) or not isinstance(digest, str):
            problems.append(f"event {event.id} ({event.action}) has a malformed chain link")
            continue
        if prev_seq is None and from_start and seq != 1:
            problems.append(f"the chain starts at event {seq}, so earlier events are missing")
        if prev_seq is not None and seq != prev_seq + 1:
            problems.append(f"events {prev_seq + 1} to {seq - 1} are missing before event {event.id} ({event.action})")
        if prev_hash is not None and not hmac.compare_digest(prev, prev_hash):
            problems.append(f"event {seq} ({event.action}) doesn't follow the event before it")
        if not hmac.compare_digest(_chain_hash(event, seq, prev, secret), digest):
            problems.append(f"event {seq} ({event.action}) was changed after it was recorded")
        prev_seq, prev_hash = seq, digest
    return problems
