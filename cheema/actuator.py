"""Ops endpoints: ``app.add_actuator()``.

Everything here uses the standard library only. The endpoints reuse what the app already
knows (databases, job queues, brokers, the status payload, ``PrometheusMiddleware``) and add
what it didn't report: build and runtime info, log levels that can be changed while the app
runs, the environment with secrets masked, a thread and task dump, the route list and how
long startup took.
"""

from __future__ import annotations

import asyncio
import contextvars
import gc
import inspect
import json
import logging
import os
import platform
import re
import shutil
import sys
import threading
import time
import traceback
from typing import Any, Callable, Iterable, Optional
from urllib.parse import unquote

from .deps import Body
from .errors import HTTPError
from .gates import ask_gate, check_gate
from .request import Request
from .response import JSONResponse, Response, _server_stop_event
from .utils import call_callable, is_async_callable

ENDPOINTS = ("health", "info", "metrics", "prometheus", "loggers", "env", "threaddump", "mappings", "startup", "scheduledtasks", "circuitbreakers", "features", "auditevents", "migrations", "status", "admin")
NEVER_PUBLIC = frozenset({"loggers", "env", "threaddump", "features", "auditevents", "migrations", "admin"})
LEVELS = ("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "NOTSET")
_LEVEL_ALIASES = {"FATAL": "CRITICAL", "WARN": "WARNING", "TRACE": "DEBUG", "OFF": "CRITICAL", "ALL": "NOTSET"}
_SECRET_KEY = re.compile(r"(secret|passw|pwd|token|key|credential|auth|private|signature|cookie|session|dsn|salt|passphrase|webhook|bearer|apikey)", re.I)
# Short words that only mean a secret as a whole part of the name: GITHUB_PAT, STRIPE_SK.
_SECRET_PARTS = frozenset({"pat", "sk", "rk", "jwt", "pem", "otp", "pin", "creds", "cred", "hmac", "cert", "certificate"})
_NAME_SPLIT = re.compile(r"[^a-z0-9]+")
# Values that are secrets whatever their name: well-known token formats.
_SECRET_VALUE = re.compile(
    r"^(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|glpat-[\w-]{20,}|sk[-_](live|test|proj|ant)[-_]?\w{10,}|rk_(live|test)_\w{10,}"
    r"|xox[abposr]-[\w-]{10,}|AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16}|AIza[\w-]{30,}|npm_[A-Za-z0-9]{30,}|eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]*"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)
# ``://user:password@``, as often as a value has it. A password may hold "@", or a "/" that wasn't
# escaped; digits up to a "/" are a port, with no password in front of a later "@".
_URL_PASSWORD = re.compile(r"(://[^\s/?#:@,\[]*:)(?:[^\s/?#]*|(?!\d{1,5}(?:[/?#,]|$))[^\s@]*)@")
# The part of each word that can hold one. Looking no further keeps long text with many "://" fast.
_UP_TO_AT = re.compile(r"(?<!\S)\S+@")
# ``name=value`` after ``?``, ``&`` or ``;`` in a URL, and anywhere in a setting such as ``host=db password=x``.
_URL_PARAM = re.compile(r"([?&;]([\w.%-]+)=)[^&;#\s]*(?:;[^&;#\s=]*(?=[&;#\s]|$))*")
_SETTING = re.compile(r"((?:^|[?&;,\s])([A-Za-z_][\w.-]*)\s*=\s*)(?:\"[^\"]*\"|'[^']*'|[^;\s]+)")
MASK = "******"
_NO_STORE = [(b"cache-control", b"no-store")]


def _json(data: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(data, status=status, headers=list(_NO_STORE), encoders={})


def _names(value: Any, *, allowed: Iterable[str], what: str) -> list[str]:
    allowed = tuple(allowed)
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    out: list[str] = []
    for item in value:
        item = str(item).strip().lower()
        if item == "*":
            out.extend(allowed)
            continue
        if item not in allowed:
            raise ValueError(f"unknown actuator {what} {item!r}; choose from {', '.join(allowed)}")
        out.append(item)
    return list(dict.fromkeys(out))


def _secret_name(name: str, extra: Iterable[str] = ()) -> bool:
    lowered = name.lower()
    return bool(
        _SECRET_KEY.search(name)
        or any(word.lower() in lowered for word in extra)
        or _SECRET_PARTS.intersection(_NAME_SPLIT.split(lowered))
    )


def _mask_pairs(pattern: re.Pattern, value: str, extra: Iterable[str]) -> str:
    return pattern.sub(lambda m: m.group(1) + MASK if _secret_name(m.group(2), extra) else m.group(0), value)


def mask_value(key: str, value: str, *, extra: Iterable[str] = ()) -> str:
    """Hide a value whose key looks secret, and the passwords and secret parameters inside URLs."""
    if _secret_name(key, extra) or _SECRET_VALUE.match(value.strip()):
        return MASK if value else value
    if "://" in value:
        if "@" in value:
            value = _UP_TO_AT.sub(lambda m: _URL_PASSWORD.sub(rf"\1{MASK}@", m.group()), value)
        if "=" in value:
            value = _mask_pairs(_URL_PARAM, value, extra)
    return value


def _mask_setting(key: str, value: Any, extra: Iterable[str]) -> Any:
    """A setting as ``env`` shows it: also inside lists, tables, JSON text and ``name=value`` text."""
    if isinstance(value, str):
        shown = mask_value(key, value, extra=extra)
        if shown == MASK:
            return shown
        if value.lstrip()[:1] in ("{", "["):
            try:
                data = json.loads(value)
            except ValueError:
                pass
            else:
                masked = _mask_setting(key, data, extra)
                return shown if masked == data else json.dumps(masked, ensure_ascii=False)
        return _mask_pairs(_SETTING, shown, extra) if "=" in shown else shown
    if value is not None and _secret_name(key, extra):
        return MASK
    if isinstance(value, dict):
        return {k: _mask_setting(f"{key}.{k}", v, extra) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_mask_setting(key, v, extra) for v in value]
    return value


def _level_name(level: int) -> str:
    name = logging.getLevelName(level)
    return name if isinstance(name, str) else str(level)


def _logger_entry(logger: logging.Logger) -> dict[str, Any]:
    return {
        "configuredLevel": _level_name(logger.level) if logger.level else None,
        "effectiveLevel": _level_name(logger.getEffectiveLevel()),
    }


def _get_logger(name: str) -> logging.Logger:
    return logging.getLogger() if name.upper() == "ROOT" else logging.getLogger(name)


def process_metrics() -> dict[str, Any]:
    """CPU time, memory, threads, open files and garbage collection for this process."""
    times = os.times()
    data: dict[str, Any] = {
        "pid": os.getpid(),
        "cpu_user_seconds": round(times.user, 3),
        "cpu_system_seconds": round(times.system, 3),
        "threads": threading.active_count(),
        "gc": {"counts": list(gc.get_count()), "collections": [s.get("collections", 0) for s in gc.get_stats()]},
    }
    try:
        import resource

        maxrss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        data["max_rss_bytes"] = int(maxrss) if sys.platform == "darwin" else int(maxrss) * 1024
    except (ImportError, OSError):  # pragma: no cover - Windows
        pass
    try:
        with open("/proc/self/statm", encoding="ascii") as fh:
            pages = int(fh.read().split()[1])
        data["rss_bytes"] = pages * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, AttributeError, IndexError):  # pragma: no cover - not Linux
        pass
    try:
        data["open_fds"] = len(os.listdir("/proc/self/fd"))
    except OSError:  # pragma: no cover - not Linux
        pass
    return data


def thread_dump() -> dict[str, Any]:
    """The stack of every thread, and of every task on the running event loop."""
    frames = sys._current_frames()
    threads = []
    for thread in threading.enumerate():
        frame = frames.get(thread.ident) if thread.ident is not None else None
        threads.append({
            "name": thread.name,
            "id": thread.ident,
            "daemon": thread.daemon,
            "alive": thread.is_alive(),
            "stack": traceback.format_stack(frame) if frame is not None else [],
        })
    tasks = []
    try:
        loop_tasks = asyncio.all_tasks()
    except RuntimeError:  # pragma: no cover - no running loop
        loop_tasks = set()
    for task in loop_tasks:
        stack = []
        for frame in task.get_stack(limit=20):
            stack.extend(traceback.format_stack(frame, limit=1))
        coro = task.get_coro()
        tasks.append({
            "name": task.get_name(),
            "coro": getattr(coro, "__qualname__", type(coro).__name__),
            "done": task.done(),
            "stack": stack,
        })
    return {"threads": threads, "tasks": sorted(tasks, key=lambda t: t["name"])}


def _prometheus_process_lines(app: Any) -> list[str]:
    data = process_metrics()
    lines = [
        "# HELP process_cpu_seconds_total CPU time used by the process",
        "# TYPE process_cpu_seconds_total counter",
        f"process_cpu_seconds_total {data['cpu_user_seconds'] + data['cpu_system_seconds']}",
        "# HELP process_start_time_seconds When the process started (Unix time)",
        "# TYPE process_start_time_seconds gauge",
        f"process_start_time_seconds {app._started_at}",
        "# HELP process_threads Threads in the process",
        "# TYPE process_threads gauge",
        f"process_threads {data['threads']}",
        "# HELP cheema_inflight_requests HTTP requests being handled",
        "# TYPE cheema_inflight_requests gauge",
        f"cheema_inflight_requests {app._inflight_http}",
    ]
    if "rss_bytes" in data:
        lines += [
            "# HELP process_resident_memory_bytes Resident memory size",
            "# TYPE process_resident_memory_bytes gauge",
            f"process_resident_memory_bytes {data['rss_bytes']}",
        ]
    if "open_fds" in data:
        lines += [
            "# HELP process_open_fds Open file descriptors",
            "# TYPE process_open_fds gauge",
            f"process_open_fds {data['open_fds']}",
        ]
    jobs = [(name, job) for name, s in getattr(app, "_schedulers", {}).items() for job in s.jobs.values()]
    if jobs:
        lines += ["# HELP cheema_scheduled_runs_total Scheduled job runs in this process", "# TYPE cheema_scheduled_runs_total counter"]
        lines += [f"cheema_scheduled_runs_total{{scheduler=\"{_label(n)}\",job=\"{_label(j.name)}\"}} {j.runs}" for n, j in jobs]
        lines += ["# HELP cheema_scheduled_failures_total Scheduled job runs that failed or timed out", "# TYPE cheema_scheduled_failures_total counter"]
        lines += [f"cheema_scheduled_failures_total{{scheduler=\"{_label(n)}\",job=\"{_label(j.name)}\"}} {j.failures}" for n, j in jobs]
        lines += ["# HELP cheema_scheduled_skipped_total Scheduled runs skipped because the last run was still going or started too late", "# TYPE cheema_scheduled_skipped_total counter"]
        lines += [f"cheema_scheduled_skipped_total{{scheduler=\"{_label(n)}\",job=\"{_label(j.name)}\"}} {j.skipped}" for n, j in jobs]
    from .resilience import bulkheads, circuit_breakers

    breakers = circuit_breakers()
    if breakers:
        infos = [(n, b.info()) for n, b in breakers.items()]
        lines += ["# HELP cheema_circuit_breaker_state 1 for the state each circuit breaker is in", "# TYPE cheema_circuit_breaker_state gauge"]
        for n, info in infos:
            lines += [f"cheema_circuit_breaker_state{{name=\"{_label(n)}\",state=\"{st}\"}} {1 if info['state'] == st else 0}" for st in ("closed", "open", "half_open")]
        lines += ["# HELP cheema_circuit_breaker_calls_total Calls through each circuit breaker, by outcome", "# TYPE cheema_circuit_breaker_calls_total counter"]
        for n, info in infos:
            lines += [f"cheema_circuit_breaker_calls_total{{name=\"{_label(n)}\",outcome=\"{k}\"}} {v}" for k, v in info["calls"].items()]
    heads = bulkheads()
    if heads:
        hinfos = [(n, h.info()) for n, h in heads.items()]
        lines += ["# HELP cheema_bulkhead_active Calls running in each bulkhead now", "# TYPE cheema_bulkhead_active gauge"]
        lines += [f"cheema_bulkhead_active{{name=\"{_label(n)}\"}} {i['active']}" for n, i in hinfos]
        lines += ["# HELP cheema_bulkhead_max_concurrent Slots in each bulkhead", "# TYPE cheema_bulkhead_max_concurrent gauge"]
        lines += [f"cheema_bulkhead_max_concurrent{{name=\"{_label(n)}\"}} {i['max_concurrent']}" for n, i in hinfos]
        lines += ["# HELP cheema_bulkhead_rejected_total Calls turned away because a bulkhead was full", "# TYPE cheema_bulkhead_rejected_total counter"]
        lines += [f"cheema_bulkhead_rejected_total{{name=\"{_label(n)}\"}} {i['calls']['rejected']}" for n, i in hinfos]
    flags = getattr(app, "_features", None)
    if flags is not None and flags.names():
        lines += ["# HELP cheema_feature_enabled 1 when a feature flag is on for everyone, 0 when it is off or on for only a share of keys", "# TYPE cheema_feature_enabled gauge"]
        lines += [f"cheema_feature_enabled{{name=\"{_label(n)}\"}} {1 if i['enabled'] and (i['rollout'] is None or i['rollout'] >= 100) else 0}" for n, i in flags.info().items()]
        rollouts = [(n, i["rollout"]) for n, i in flags.info().items() if i["rollout"] is not None]
        if rollouts:
            lines += ["# HELP cheema_feature_rollout_percent Share of keys a feature flag is on for", "# TYPE cheema_feature_rollout_percent gauge"]
            lines += [f"cheema_feature_rollout_percent{{name=\"{_label(n)}\"}} {r}" for n, r in rollouts]
    return lines


def features_payload(app: Any) -> dict:
    """What ``/actuator/features`` returns: every feature flag and where its value came from."""
    flags = getattr(app, "_features", None)
    return {"features": flags.info() if flags is not None else {}}


async def audit_payload(app: Any, query: Any = None) -> dict:
    """What ``/actuator/auditevents`` returns: recent audit events, newest first, filtered by
    ``action`` (``order.*`` matches a prefix), ``actor``, ``outcome``, ``since`` and ``limit``."""
    log = getattr(app, "_audit", None)
    if log is None:
        return {"events": [], "searchable": False, "recorded": 0}
    q = query or {}
    try:
        limit = max(1, min(1000, int(q.get("limit") or 100)))
    except ValueError:
        raise HTTPError(400, "limit must be a number") from None
    outcome = q.get("outcome") or None
    if outcome not in (None, "success", "failure", "denied"):
        raise HTTPError(400, "outcome must be success, failure or denied")
    kwargs = {"action": q.get("action") or None, "actor": q.get("actor") or None, "outcome": outcome, "since": q.get("since") or None, "limit": limit}
    try:
        events = await asyncio.to_thread(log.query, **kwargs)
    except ValueError as exc:
        raise HTTPError(400, str(exc)) from None
    return {"events": [e.as_dict() for e in events], **log.info()}


async def migrations_payload(app: Any) -> dict:
    """What ``/actuator/migrations`` returns: each versioned migration and whether it has run."""
    migrations = getattr(app, "_migrations", None)
    if migrations is None:
        return {"migrations": [], "current_version": None}
    from .migrations import MigrationError

    try:
        return await migrations.info()
    except MigrationError as exc:
        return {"migrations": [], "current_version": None, "error": str(exc)}


def resilience_payload() -> dict:
    """What ``/actuator/circuitbreakers`` returns: every named breaker and bulkhead."""
    from .resilience import bulkheads, circuit_breakers

    return {
        "circuitBreakers": {n: b.info() for n, b in circuit_breakers().items()},
        "bulkheads": {n: h.info() for n, h in bulkheads().items()},
    }


def _label(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace("\"", "\\\"").replace("\n", "\\n")


# What a plain check raises when it can't run in another thread: it needs the event loop, or
# it uses an object, such as a SQLite connection, that belongs to the thread that made it.
_NEEDS_LOOP_THREAD = ("no running event loop", "no current event loop", "in that same thread")


def _in_own_thread(fn: Callable[[], Any]) -> asyncio.Future:
    """Call ``fn`` in a new thread. The pool that plain handlers run in may be busy with slow
    requests, and a probe that waited for it would call a loaded app down."""
    loop = asyncio.get_running_loop()
    future = loop.create_future()
    context = contextvars.copy_context()

    def settle(value: Any, error: Optional[BaseException]) -> None:
        if error is None:
            future.set_result(value)
        elif isinstance(error, Exception) and not isinstance(error, StopIteration):
            future.set_exception(error)
        else:  # sys.exit() in a check, or what a future can't hold
            future.set_exception(RuntimeError(type(error).__name__))

    def work() -> None:
        value = error = None
        try:
            value = context.run(fn)
        except BaseException as exc:
            error = exc
        try:
            loop.call_soon_threadsafe(settle, value, error)
        except RuntimeError:  # the server has stopped meanwhile
            pass

    future.add_done_callback(lambda f: f.cancelled() or f.exception())  # nobody may be waiting any more
    threading.Thread(target=work, name="cheema-health-check", daemon=True).start()
    return future


class _HealthChecks:
    """Runs named health checks side by side, each within a time limit.

    A plain function runs in a thread, so one that blocks can't hold up other requests. While one
    is still running, later calls wait for it instead of starting another.
    """

    def __init__(self) -> None:
        self._running: dict[str, asyncio.Future] = {}
        self._on_loop: set[str] = set()

    async def _call(self, name: str, fn: Callable[[], Any]) -> Any:
        if name in self._on_loop or is_async_callable(fn):
            value = fn()
        else:
            task = self._running.get(name)
            started = task is None or task.done() or task.get_loop() is not asyncio.get_running_loop()
            if started:
                task = self._running[name] = _in_own_thread(fn)
            assert task is not None
            await asyncio.wait([task])
            try:
                value = task.result()
            except Exception as exc:
                if not any(text in str(exc) for text in _NEEDS_LOOP_THREAD):
                    raise
                self._on_loop.add(name)
                value = fn()
            if inspect.isawaitable(value):  # such as ``lambda: client.ping()``: as good as async
                self._on_loop.add(name)
                if not started:
                    value = fn()
        return await value if inspect.isawaitable(value) else value

    async def run(self, checks: dict[str, Callable[[], Any]], timeout: Optional[float]) -> dict[str, tuple[bool, Any]]:
        """``{name: (up, what the check returned or raised)}``, in the order of ``checks``."""

        async def one(name: str, fn: Callable[[], Any]) -> tuple[bool, Any]:
            try:
                value = await asyncio.wait_for(self._call(name, fn), timeout)
            except Exception as exc:
                return False, exc
            if isinstance(value, dict):
                return not (value.get("status") == "DOWN" or value.get("ok") is False), value
            return value is not False, value

        return dict(zip(checks, await asyncio.gather(*(one(name, fn) for name, fn in checks.items()))))


class Actuator:
    """The endpoints ``app.add_actuator()`` installs. ``actuator.port`` is the bound admin port, if any."""

    def __init__(
        self,
        app: Any,
        path: str = "/actuator",
        *,
        include: Any = ("health",),
        auth: Optional[Callable[..., Any]] = None,
        public: Any = ("health", "info"),
        show_details: str = "when_authorized",
        info: Any = None,
        health_checks: Optional[dict[str, Callable[[], Any]]] = None,
        health_timeout: float = 2.0,
        disk_space_path: str = ".",
        disk_space_threshold: int = 10 * 1024 * 1024,
        env_mask: Any = (),
        port: Optional[int] = None,
        host: str = "127.0.0.1",
        name: str = "actuator",
        admin_refresh: float = 5.0,
        admin_health_ttl: float = 10.0,
    ):
        if not path.startswith("/"):
            raise ValueError("actuator path must start with /")
        if show_details not in ("when_authorized", "always", "never"):
            raise ValueError("show_details must be 'when_authorized', 'always' or 'never'")
        self.app = app
        self.path = path.rstrip("/") or ""
        self.include = _names(include, allowed=ENDPOINTS, what="endpoint")
        self.public = set(_names(public, allowed=ENDPOINTS, what="endpoint"))
        never = sorted(self.public & NEVER_PUBLIC)
        if never:
            raise ValueError(f"actuator endpoints {', '.join(never)} can't be public")
        check_gate(auth, "add_actuator(auth=)")
        self.auth = auth
        protected = [ep for ep in self.include if ep not in self.public]
        if protected and auth is None:
            raise ValueError(f"actuator endpoints {', '.join(protected)} need auth= (or list them in public=)")
        if show_details == "when_authorized" and auth is None:
            show_details = "never"
        self.show_details = show_details
        self.info = info
        self.health_checks = dict(health_checks or {})
        self.health_timeout = float(health_timeout)
        self._checks = _HealthChecks()
        self.disk_space_path = disk_space_path
        self.disk_space_threshold = int(disk_space_threshold)
        self.env_mask = [env_mask] if isinstance(env_mask, str) else list(env_mask or ())
        self.requested_port = port
        self.host = host
        self.name = name
        self.port: Optional[int] = None
        self._server: Optional[Any] = None
        self._stop_watch: Optional[asyncio.Task] = None
        self._target: Any = app
        if float(admin_refresh) < 1.0:
            raise ValueError("admin_refresh must be at least 1 second")
        self.admin_refresh = float(admin_refresh)
        self.admin_health_ttl = max(0.0, float(admin_health_ttl))
        # The dashboard keeps two small cached results and nothing else: no history, no
        # background task. One summary serves every open page for up to a second.
        self._admin_cache: Optional[tuple[float, bytes]] = None
        self._health_cache: Optional[tuple[float, str, dict[str, str]]] = None
        self._admin_lock: Optional[asyncio.Lock] = None

    # -- auth -------------------------------------------------------------------------------------
    async def _gate(self, req: Request, endpoint: str) -> Optional[Response]:
        """``None`` lets the request through; a ``Response`` (from ``auth``) is sent instead."""
        if endpoint in self.public or self.auth is None:
            return None
        result = await self._ask(req)
        if result is False:
            raise HTTPError(401, "Unauthorized actuator access")
        if isinstance(result, Response):
            return result
        return None

    async def _ask(self, req: Request) -> Any:
        # On the admin port the request belongs to a small app of its own; a gate that reads
        # ``req.app.state`` or ``req.app.databases`` means the app these endpoints are about.
        served_by = req.scope.get("app")
        req.scope["app"] = self.app
        try:
            return await ask_gate(self.auth, req)
        finally:
            req.scope["app"] = served_by

    async def _authorized(self, req: Request) -> bool:
        if self.auth is None:
            return False
        try:
            result = await self._ask(req)
        except Exception:  # public health must answer, whatever the gate does
            return False
        return result is not False and not isinstance(result, Response)

    # -- endpoints --------------------------------------------------------------------------------
    def _links(self, req: Request) -> dict[str, Any]:
        base = str(req.scope.get("root_path") or "") + self.path
        links: dict[str, Any] = {"self": {"href": base or "/"}}
        for ep in self.include:
            links[ep] = {"href": f"{base}/{ep}"}
            if ep == "health":
                links["health-liveness"] = {"href": f"{base}/health/liveness"}
                links["health-readiness"] = {"href": f"{base}/health/readiness"}
            if ep == "loggers":
                links["loggers-name"] = {"href": f"{base}/loggers/{{name}}", "templated": True}
            if ep == "features":
                links["features-name"] = {"href": f"{base}/features/{{name}}", "templated": True}
        return {"_links": links}

    async def _run_checks(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for check_name, (up, value) in (await self._checks.run(self.health_checks, self.health_timeout)).items():
            out[check_name] = {"status": "UP" if up else "DOWN"}
            if isinstance(value, Exception) and not up:
                out[check_name]["details"] = {"error": type(value).__name__}
            elif isinstance(value, dict):
                out[check_name]["details"] = value
        return out

    async def _databases(self) -> dict[str, dict[str, Any]]:
        results = await self.app.check_databases(timeout=self.health_timeout)
        return {
            db: {"status": "UP" if r.get("ok") else "DOWN", **({"details": {k: v for k, v in r.items() if k != "ok"}} if len(r) > 1 else {})}
            for db, r in results.items()
        }

    def _disk_space(self) -> dict[str, Any]:
        try:
            usage = shutil.disk_usage(self.disk_space_path)
        except OSError as exc:
            return {"status": "UNKNOWN", "details": {"error": type(exc).__name__}}
        return {
            "status": "UP" if usage.free >= self.disk_space_threshold else "DOWN",
            "details": {"total": usage.total, "free": usage.free, "threshold": self.disk_space_threshold, "path": os.path.abspath(self.disk_space_path)},
        }

    async def health(self, req: Request, group: Optional[str] = None) -> Response:
        status, components = await self._health_components(group)
        body: dict[str, Any] = {"status": status}
        if self.show_details == "always" or (self.show_details == "when_authorized" and await self._authorized(req)):
            body["components"] = components
        return _json(body, 200 if status == "UP" else 503)

    async def _health_components(self, group: Optional[str] = None) -> tuple[str, dict[str, dict[str, Any]]]:
        availability = self.app.availability
        components: dict[str, dict[str, Any]] = {}
        if group == "liveness":
            components["livenessState"] = {"status": "UP" if availability["liveness"] == "CORRECT" else "DOWN"}
        else:
            if group is None:
                components["livenessState"] = {"status": "UP" if availability["liveness"] == "CORRECT" else "DOWN"}
                components["ping"] = {"status": "UP"}
                components["diskSpace"] = self._disk_space()
            components["readinessState"] = {"status": "UP" if availability["readiness"] == "ACCEPTING_TRAFFIC" else "OUT_OF_SERVICE"}
            dbs = await self._databases()
            if dbs:
                components["db"] = {"status": "DOWN" if any(d["status"] == "DOWN" for d in dbs.values()) else "UP", "components": dbs}
            components.update(await self._run_checks())
        statuses = {c["status"] for c in components.values()}
        if "DOWN" in statuses:
            status = "DOWN"
        elif "OUT_OF_SERVICE" in statuses:
            status = "OUT_OF_SERVICE"
        else:
            status = "UP"
        return status, components

    async def info_payload(self) -> dict[str, Any]:
        from . import __version__

        data: dict[str, Any] = {
            "app": {"title": self.app._title, "version": self.app._version},
            "cheema": {"version": __version__},
            "python": {"version": platform.python_version(), "implementation": platform.python_implementation()},
            "os": {"name": platform.system(), "release": platform.release(), "arch": platform.machine()},
            "process": {"pid": os.getpid(), "started_at": self.app._started_at},
        }
        extra = self.info
        if callable(extra):
            extra = await call_callable(extra)
        if isinstance(extra, dict):
            for key, value in extra.items():
                if isinstance(value, dict) and isinstance(data.get(key), dict):
                    data[key] = {**data[key], **value}
                else:
                    data[key] = value
        return data

    def _http_metrics(self) -> dict[str, Any]:
        from .observability import PrometheusMiddleware

        out: dict[str, Any] = {"inflight": self.app._inflight_http}
        for mw in self.app.middleware._asgi_mws:
            if isinstance(mw, PrometheusMiddleware):
                with mw._lock:
                    totals = dict(mw._total)
                    counts = dict(mw._duration_count)
                    sums = dict(mw._duration_sum)
                by_status: dict[str, int] = {}
                for (_method, _route, status), n in totals.items():
                    by_status[str(status)] = by_status.get(str(status), 0) + n
                out["requests_total"] = sum(totals.values())
                out["requests_by_status"] = dict(sorted(by_status.items()))
                out["routes"] = {
                    f"{method} {route}": {"count": n, "mean_seconds": round(sums.get((method, route), 0.0) / n, 6) if n else 0.0}
                    for (method, route), n in sorted(counts.items())
                }
                break
        return out

    async def metrics_payload(self) -> dict[str, Any]:
        proc = process_metrics()
        proc["uptime_seconds"] = round(time.time() - self.app._started_at, 3)
        data: dict[str, Any] = {
            "process": proc,
            "python": {"version": platform.python_version()},
            "http": self._http_metrics(),
        }
        if self.app._databases:
            from .app import _database_info

            data["databases"] = {n: _database_info(db) for n, db in self.app._databases.items()}
        if self.app._job_queues:
            data["job_queues"] = {n: await q.stats() for n, q in self.app._job_queues.items()}
        if self.app._brokers:
            data["brokers"] = {n: b.info() for n, b in self.app._brokers.items()}
        if self.app._schedulers:
            data["schedulers"] = {n: s.info() for n, s in self.app._schedulers.items()}
        resilience = resilience_payload()
        if resilience["circuitBreakers"]:
            data["circuit_breakers"] = resilience["circuitBreakers"]
        if resilience["bulkheads"]:
            data["bulkheads"] = resilience["bulkheads"]
        features = features_payload(self.app)["features"]
        if features:
            data["features"] = features
        audit = getattr(self.app, "_audit", None)
        if audit is not None:
            data["audit"] = audit.info()
        return data

    def prometheus_text(self) -> bytes:
        from .observability import PrometheusMiddleware

        chunks: list[bytes] = []
        for mw in self.app.middleware._asgi_mws:
            if isinstance(mw, PrometheusMiddleware):
                chunks.append(mw._render().rstrip(b"\n") + b"\n")
                break
        chunks.append(("\n".join(_prometheus_process_lines(self.app)) + "\n").encode())
        return b"".join(chunks)

    def loggers_payload(self) -> dict[str, Any]:
        manager = logging.Logger.manager
        loggers: dict[str, Any] = {"ROOT": _logger_entry(logging.getLogger())}
        for logger_name in sorted(manager.loggerDict):
            obj = manager.loggerDict[logger_name]
            if isinstance(obj, logging.Logger):
                loggers[logger_name] = _logger_entry(obj)
        return {"levels": list(LEVELS), "loggers": loggers}

    def set_level(self, logger_name: str, level: Any) -> None:
        logger = _get_logger(logger_name)
        if level is None or level == "":
            if logger is logging.getLogger():
                raise ValueError("the ROOT logger's level can't be cleared")
            logger.setLevel(logging.NOTSET)
            return
        if not isinstance(level, str):
            raise ValueError("configuredLevel must be a level name or null")
        upper = _LEVEL_ALIASES.get(level.upper(), level.upper())
        if upper not in LEVELS:
            raise ValueError(f"unknown level {level!r}; use one of {', '.join(LEVELS)}")
        logger.setLevel(upper)

    def env_payload(self) -> dict[str, Any]:
        environ = {k: _mask_setting(k, v, self.env_mask) for k, v in sorted(os.environ.items())}
        config = getattr(self.app, "config", None)
        profiles = list(getattr(config, "profiles", ()) or ()) or [p for p in re.split(r"[,\s]+", os.environ.get("CHEEMA_PROFILE", "")) if p]
        data: dict[str, Any] = {"activeProfiles": profiles, "environment": environ}
        if config is not None:
            sources = getattr(config, "sources", {}) or {}
            data["configFiles"] = list(getattr(config, "files", ()) or ())
            data["config"] = {
                key: {"value": _mask_setting(key, value, self.env_mask), "source": sources.get(key)}
                for key, value in sorted(config.flat().items())
            }
        return data

    def mappings_payload(self) -> dict[str, Any]:
        routes = []
        for r in self.app._routes:
            handler = r.handler
            routes.append({
                "method": r.method,
                "path": r.path,
                "name": r.name,
                "handler": f"{getattr(handler, '__module__', '?')}.{getattr(handler, '__qualname__', repr(handler))}",
                "tags": r.tags or [],
            })
        mounts = [{"prefix": prefix or "/", "app": type(sub).__name__} for prefix, sub in self.app._subapps]
        static = [{"prefix": m.prefix or "/", "directory": m.root} for m in self.app._static_mounts]
        hosts = [{"host": pattern, "app": type(sub).__name__} for pattern, sub in self.app._host_mounts]
        return {"routes": routes, "mounts": mounts, "static": static, "hosts": hosts}

    # -- admin dashboard --------------------------------------------------------------------------
    async def _admin_health(self) -> tuple[str, dict[str, str]]:
        now = time.monotonic()
        cached = self._health_cache
        if cached is not None and now - cached[0] < self.admin_health_ttl:
            return cached[1], cached[2]
        status, components = await self._health_components()
        summary = {name: str(c.get("status", "UNKNOWN")) for name, c in components.items()}
        self._health_cache = (now, status, summary)
        return status, summary

    async def admin_data(self) -> bytes:
        """The dashboard's one summary, as JSON bytes, shared by every open page for a second."""
        cached = self._admin_cache
        if cached is not None and time.monotonic() - cached[0] < 1.0:
            return cached[1]
        if self._admin_lock is None:
            self._admin_lock = asyncio.Lock()
        async with self._admin_lock:
            cached = self._admin_cache
            if cached is not None and time.monotonic() - cached[0] < 1.0:
                return cached[1]
            body = json.dumps(await self.admin_payload(), separators=(",", ":"), default=str).encode("utf-8")
            self._admin_cache = (time.monotonic(), body)
            return body

    async def admin_payload(self) -> dict[str, Any]:
        from . import __version__

        status, components = await self._admin_health()
        http = self._http_metrics()
        routes = http.pop("routes", None) or {}
        busiest = sorted(routes.items(), key=lambda kv: kv[1]["count"], reverse=True)[:10]
        http["routes"] = [{"route": key, **value} for key, value in busiest]
        config = getattr(self.app, "config", None)
        profiles = list(getattr(config, "profiles", ()) or ()) or [p for p in re.split(r"[,\s]+", os.environ.get("CHEEMA_PROFILE", "")) if p]
        data: dict[str, Any] = {
            "time": time.time(),
            "refresh_seconds": self.admin_refresh,
            "endpoints": list(self.include),
            "app": {
                "title": self.app._title,
                "version": self.app._version,
                "cheema": __version__,
                "python": platform.python_version(),
                "pid": os.getpid(),
                "started_at": self.app._started_at,
            },
            "profiles": profiles,
            "uptime_seconds": round(time.time() - self.app._started_at, 3),
            "availability": self.app.availability,
            "status": status,
            "components": components,
            "process": process_metrics(),
            "http": http,
        }
        if self.app._databases:
            from .app import _database_info

            data["databases"] = {n: _database_info(db) for n, db in self.app._databases.items()}
        if self.app._job_queues:
            data["job_queues"] = {n: await q.stats() for n, q in self.app._job_queues.items()}
        if self.app._brokers:
            data["brokers"] = {n: b.info() for n, b in self.app._brokers.items()}
        return data

    # -- installation -----------------------------------------------------------------------------
    def install(self) -> None:
        if self.requested_port is None:
            self._target = self.app
        else:
            from .app import Cheema
            from .production import SecurityPolicy

            # The main app already warns about these for the whole deployment.
            quiet = SecurityPolicy(ignore=("no_allowed_hosts", "no_rate_limit", "debug_logging", "session_cookie_not_secure"))
            self._target = Cheema(title=f"{self.app._title} actuator", version=self.app._version, openapi_url=None, docs_url=None, redoc_url=None, production=self.app._production, security=quiet)
            self.app.on_event("startup")(self.start_server)
            self.app.on_event("shutdown")(self.stop_server)
        self._register()

    def _route(self, method: str, sub: str, endpoint: Optional[str], route_name: str, fn: Callable[..., Any], *, with_body: bool = False):
        actuator = self

        if with_body:
            async def handler(req: Request, payload: Any = Body()):
                refused = await actuator._gate(req, endpoint) if endpoint is not None else None
                return refused if refused is not None else await fn(req, payload)
        else:
            async def handler(req: Request):  # type: ignore[misc]
                refused = await actuator._gate(req, endpoint) if endpoint is not None else None
                return refused if refused is not None else await fn(req)

        handler.__name__ = handler.__qualname__ = f"{self.name}_{route_name}".replace(".", "_").replace("-", "_")
        path = (self.path + sub) or "/"
        # Each actuator handler checks access itself (see _gate), so production mode counts it as covered.
        from .production import _mark_gate

        _mark_gate(handler, "actuator")
        getattr(self._target, method)(path, name=f"{self.name}.{route_name}", include_in_schema=False, tags=["actuator"])(handler)

    def _register(self) -> None:
        include = set(self.include)

        async def index(req: Request):
            return _json(self._links(req))

        self._route("get", "", None, "index", index)
        if "health" in include:
            async def health(req: Request):
                return await self.health(req)

            async def liveness(req: Request):
                return await self.health(req, "liveness")

            async def readiness(req: Request):
                return await self.health(req, "readiness")

            self._route("get", "/health", "health", "health", health)
            self._route("get", "/health/liveness", "health", "health-liveness", liveness)
            self._route("get", "/health/readiness", "health", "health-readiness", readiness)
        if "info" in include:
            async def info(req: Request):
                return _json(await self.info_payload())

            self._route("get", "/info", "info", "info", info)
        if "metrics" in include:
            async def metrics(req: Request):
                return _json(await self.metrics_payload())

            self._route("get", "/metrics", "metrics", "metrics", metrics)
        if "prometheus" in include:
            async def prometheus(req: Request):
                return Response(200, [(b"content-type", b"text/plain; version=0.0.4; charset=utf-8"), *_NO_STORE], self.prometheus_text())

            self._route("get", "/prometheus", "prometheus", "prometheus", prometheus)
        if "loggers" in include:
            async def loggers(req: Request):
                return _json(self.loggers_payload())

            async def logger_get(req: Request):
                logger_name = unquote((req.path_params or {}).get("name", ""))
                if logger_name.upper() != "ROOT" and logger_name not in logging.Logger.manager.loggerDict:
                    raise HTTPError(404, "Unknown logger", {"name": logger_name})
                return _json(_logger_entry(_get_logger(logger_name)))

            async def logger_set(req: Request, body: Any):
                logger_name = unquote((req.path_params or {}).get("name", ""))
                if logger_name.upper() != "ROOT" and logger_name not in logging.Logger.manager.loggerDict:
                    raise HTTPError(404, "Unknown logger", {"name": logger_name})
                if not isinstance(body, dict) or "configuredLevel" not in body:
                    raise HTTPError(400, "Expected a JSON body like {\"configuredLevel\": \"DEBUG\"}")
                try:
                    self.set_level(logger_name, body["configuredLevel"])
                except ValueError as exc:
                    raise HTTPError(400, str(exc)) from None
                logging.getLogger("cheema").info("log level changed", extra={"logger_name": logger_name, "level": body["configuredLevel"]})
                return Response(204, list(_NO_STORE))

            self._route("get", "/loggers", "loggers", "loggers", loggers)
            self._route("get", "/loggers/{name}", "loggers", "loggers-name", logger_get)
            self._route("post", "/loggers/{name}", "loggers", "loggers-set", logger_set, with_body=True)
        if "env" in include:
            async def env(req: Request):
                return _json(self.env_payload())

            self._route("get", "/env", "env", "env", env)
        if "threaddump" in include:
            async def threaddump(req: Request):
                return _json(thread_dump())

            self._route("get", "/threaddump", "threaddump", "threaddump", threaddump)
        if "mappings" in include:
            async def mappings(req: Request):
                return _json(self.mappings_payload())

            self._route("get", "/mappings", "mappings", "mappings", mappings)
        if "startup" in include:
            async def startup(req: Request):
                return _json(self.app.startup_info)

            self._route("get", "/startup", "startup", "startup", startup)
        if "scheduledtasks" in include:
            async def scheduledtasks(req: Request):
                return _json({"schedulers": {name: s.info() for name, s in self.app._schedulers.items()}})

            self._route("get", "/scheduledtasks", "scheduledtasks", "scheduledtasks", scheduledtasks)
        if "circuitbreakers" in include:
            async def circuitbreakers(req: Request):
                return _json(resilience_payload())

            self._route("get", "/circuitbreakers", "circuitbreakers", "circuitbreakers", circuitbreakers)
        if "features" in include:
            async def features(req: Request):
                return _json(features_payload(self.app))

            async def feature_get(req: Request):
                feature_name = unquote((req.path_params or {}).get("name", ""))
                try:
                    return _json(self.app.features.info(feature_name))
                except KeyError:
                    raise HTTPError(404, "Unknown feature", {"name": feature_name}) from None

            async def feature_set(req: Request, body: Any):
                feature_name = unquote((req.path_params or {}).get("name", ""))
                if not isinstance(body, dict) or not ({"enabled", "rollout"} & set(body)):
                    raise HTTPError(400, "Expected a JSON body like {\"enabled\": true} or {\"rollout\": 25}; {\"enabled\": null, \"rollout\": null} clears the change")
                enabled = body.get("enabled", ...)
                rollout = body.get("rollout", ...)
                if enabled not in (..., None, True, False):
                    raise HTTPError(400, "enabled must be true, false or null")
                flags = self.app.features
                try:
                    if enabled is None and rollout in (..., None):
                        flags.clear(feature_name)
                    else:
                        kwargs: dict[str, Any] = {}
                        if enabled is not ...:
                            kwargs["enabled"] = enabled
                        if rollout is not ...:
                            kwargs["rollout"] = rollout
                        flags.set(feature_name, **kwargs)
                except (TypeError, ValueError) as exc:
                    raise HTTPError(400, str(exc)) from None
                return Response(204, list(_NO_STORE))

            self._route("get", "/features", "features", "features", features)
            self._route("get", "/features/{name}", "features", "features-name", feature_get)
            self._route("post", "/features/{name}", "features", "features-set", feature_set, with_body=True)
        if "auditevents" in include:
            async def auditevents(req: Request):
                return _json(await audit_payload(self.app, req.query_params))

            self._route("get", "/auditevents", "auditevents", "auditevents", auditevents)
        if "migrations" in include:
            async def migrations(req: Request):
                return _json(await migrations_payload(self.app))

            self._route("get", "/migrations", "migrations", "migrations", migrations)
        if "status" in include:
            async def status(req: Request):
                return _json(await self.app._status_payload())

            self._route("get", "/status", "status", "status", status)
        if "admin" in include:
            from . import _admin_page as page

            page_headers = [
                (b"content-type", b"text/html; charset=utf-8"),
                (b"cache-control", b"no-cache"),
                (b"etag", page.ETAG.encode()),
                (b"content-security-policy", page.CSP.encode()),
                (b"x-content-type-options", b"nosniff"),
                (b"referrer-policy", b"no-referrer"),
                (b"x-frame-options", b"DENY"),
            ]

            async def admin_page(req: Request):
                # The page is a fixed shell with no data in it; what it shows comes from
                # endpoints that keep their auth check.
                if req.headers.get("if-none-match") == page.ETAG:
                    return Response(304, [h for h in page_headers if h[0] != b"content-type"], b"")
                return Response(200, list(page_headers), page.HTML)

            async def admin_data(req: Request):
                return Response(200, [(b"content-type", b"application/json"), *_NO_STORE], await self.admin_data())

            self._route("get", "/admin", None, "admin", admin_page)
            self._route("get", "/admin/data", "admin", "admin-data", admin_data)

    # -- separate admin port ----------------------------------------------------------------------
    async def start_server(self) -> None:
        if self.requested_port is None or self._server is not None:
            return
        kwargs: dict[str, Any] = {"limit": 64 * 1024}
        if hasattr(os, "fork") and sys.platform != "win32":
            kwargs["reuse_port"] = True
        try:
            self._server = await asyncio.start_server(self._serve_connection, self.host, self.requested_port, **kwargs)
        except OSError as exc:
            logging.getLogger("cheema").warning(
                "actuator port not opened", extra={"host": self.host, "port": self.requested_port, "error": str(exc)}
            )
            return
        sockets: list[Any] = list(self._server.sockets or [])
        self.port = sockets[0].getsockname()[1] if sockets else self.requested_port
        self._stop_watch = asyncio.ensure_future(self._refuse_when_stopping(_server_stop_event()))

    async def _refuse_when_stopping(self, stopping: Optional[asyncio.Event]) -> None:
        # The server tells the app about a shutdown only once open requests are done, and until
        # then this port still answers the readiness probe.
        if stopping is not None:
            await stopping.wait()
            self.app.set_availability(readiness="REFUSING_TRAFFIC")

    async def stop_server(self) -> None:
        watch, self._stop_watch = self._stop_watch, None
        if watch is not None:
            watch.cancel()
        server, self._server = self._server, None
        if server is not None:
            server.close()
            try:
                await asyncio.wait_for(server.wait_closed(), 2.0)
            except (asyncio.TimeoutError, TimeoutError):  # pragma: no cover - a client held a connection open
                pass

    async def _serve_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await asyncio.wait_for(self._handle(reader, writer), 30.0)
        except (asyncio.TimeoutError, TimeoutError, ConnectionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError):
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except (ConnectionError, OSError):  # pragma: no cover
                pass

    @staticmethod
    async def _plain(writer: asyncio.StreamWriter, status: int, reason: str) -> None:
        body = reason.encode()
        writer.write(f"HTTP/1.1 {status} {reason}\r\ncontent-type: text/plain\r\ncontent-length: {len(body)}\r\nconnection: close\r\n\r\n".encode() + body)
        await writer.drain()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
            await self._plain(writer, 400, "Bad Request")
            return
        method, target, version = parts
        headers: list[tuple[bytes, bytes]] = []
        length = 0
        for line in lines[1:]:
            if not line:
                continue
            key, sep, value = line.partition(":")
            if not sep:
                await self._plain(writer, 400, "Bad Request")
                return
            key = key.strip().lower()
            value = value.strip()
            if key == "transfer-encoding":
                await self._plain(writer, 411, "Length Required")
                return
            if key == "content-length":
                if not value.isdigit():
                    await self._plain(writer, 400, "Bad Request")
                    return
                length = int(value)
            headers.append((key.encode("latin-1"), value.encode("latin-1")))
        if len(headers) > 100:
            await self._plain(writer, 431, "Request Header Fields Too Large")
            return
        if length > 1_000_000:
            await self._plain(writer, 413, "Content Too Large")
            return
        body = await reader.readexactly(length) if length else b""
        raw_path, _, query = target.partition("?")
        peer = writer.get_extra_info("peername") or ("", 0)
        sock = writer.get_extra_info("sockname") or (self.host, self.port or 0)
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": version[5:],
            "method": method.upper(),
            "scheme": "http",
            "path": unquote(raw_path),
            "raw_path": raw_path.encode("latin-1"),
            "query_string": query.encode("latin-1"),
            "root_path": "",
            "headers": headers,
            "client": (peer[0], peer[1]) if len(peer) >= 2 else None,
            "server": (sock[0], sock[1]) if len(sock) >= 2 else None,
        }
        sent_body = False

        async def receive():
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.Event().wait()  # pragma: no cover - the handler waits for a disconnect

        started = False

        async def send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                status = int(message["status"])
                out = [f"HTTP/1.1 {status} {_reason(status)}\r\n".encode()]
                for k, v in message.get("headers") or []:
                    if bytes(k).lower() in (b"connection", b"transfer-encoding"):
                        continue
                    out.append(bytes(k) + b": " + bytes(v) + b"\r\n")
                out.append(b"connection: close\r\n\r\n")
                writer.write(b"".join(out))
            elif message["type"] == "http.response.body":
                chunk = message.get("body") or b""
                if chunk and method.upper() != "HEAD":
                    writer.write(chunk)
                await writer.drain()

        await self._target(scope, receive, send)
        if not started:  # pragma: no cover - the app sent nothing
            await self._plain(writer, 500, "Internal Server Error")


def _reason(status: int) -> str:
    from http import HTTPStatus

    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return "Unknown"
