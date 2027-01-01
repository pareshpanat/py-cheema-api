"""Ops, scheduled job and command tools for the MCP endpoint.

``mcp.add_ops()`` turns actuator endpoints into read-only tools that call the actuator's own
routes, so the actuator's ``auth`` still decides who may read them. ``mcp.add_jobs()`` lists
scheduled jobs and job queues, and can offer a tool that runs a job now. ``mcp.add_commands()``
offers ``@app.command()`` functions as tools.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import pathlib
import typing
from typing import Any, Callable, Iterable, Optional

from ..deps import Body, Depends
from ..errors import HTTPError
from ..logs import log_event
from ..response import JSONResponse

# endpoint -> (tool name, sub-path, description, query parameters)
OPS_TOOLS: dict[str, tuple[str, str, str, dict[str, Any]]] = {
    "health": ("get_health", "/health", "The app's health: overall status and each health check (database, disk space and your own checks).", {}),
    "info": ("get_info", "/info", "Build and app information: name, version, profiles and anything set with info=.", {}),
    "metrics": ("get_metrics", "/metrics", "Request metrics per route (count, errors, latency percentiles) plus process numbers such as memory and uptime.", {}),
    "circuitbreakers": ("get_circuit_breakers", "/circuitbreakers", "Every circuit breaker and retry policy, with its state (closed, open or half-open) and recent failures.", {}),
    "scheduledtasks": ("get_scheduled_tasks", "/scheduledtasks", "Scheduled jobs per scheduler: trigger, next and last run, last status and error.", {}),
    "startup": ("get_startup", "/startup", "How long app startup took, step by step.", {}),
    "features": ("get_features", "/features", "Feature flags and whether each is on.", {}),
    "migrations": ("get_migrations", "/migrations", "Database migrations: which are applied and which are pending.", {}),
    "mappings": ("get_mappings", "/mappings", "Every route the app serves: method, path, name and tags.", {}),
    "status": ("get_status", "/status", "One status summary: health, uptime, databases, job queues and brokers.", {}),
    "auditevents": (
        "get_audit_events",
        "/auditevents",
        "Recent audit events, newest first. Filter by action (order.* matches a prefix), actor, outcome and since.",
        {
            "action": {"type": "string", "description": "Action name, or a prefix ending in .*"},
            "actor": {"type": "string", "description": "Who did it"},
            "outcome": {"type": "string", "enum": ["success", "failure", "denied"]},
            "since": {"type": "string", "description": "ISO 8601 time; only events after it"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "description": "Most events to return (default 100)"},
        },
    ),
}
DEFAULT_OPS = ("health", "info", "metrics", "circuitbreakers")
# Actuator endpoints that never become tools: they show secrets, change state or repeat others.
NEVER_OPS = frozenset({"env", "threaddump", "loggers", "prometheus", "admin"})


def ops_tools(actuator: Any, include: Iterable[str]) -> list[Any]:
    """The tools for ``add_ops()``: one read-only tool per actuator endpoint in ``include``."""
    from .server import MCPTool

    names = [include] if isinstance(include, str) else list(include)
    if names == ["*"]:
        names = [ep for ep in OPS_TOOLS if ep in actuator.include]
    if getattr(actuator, "requested_port", None) is not None:
        raise ValueError("add_ops() needs the actuator on the app's own port; this actuator has port= set")
    tools = []
    for ep in dict.fromkeys(names):
        if ep in NEVER_OPS:
            raise ValueError(f"add_ops() never offers the {ep!r} endpoint as a tool")
        if ep not in OPS_TOOLS:
            raise ValueError(f"add_ops() doesn't know the endpoint {ep!r}; choose from {', '.join(OPS_TOOLS)}")
        if ep not in actuator.include:
            raise ValueError(f"add_ops() names {ep!r}, but the actuator doesn't include it; add it to add_actuator(include=...)")
        tool_name, sub, description, query = OPS_TOOLS[ep]
        schema: dict[str, Any] = {"type": "object", "properties": dict(query)}
        tools.append(
            MCPTool(
                name=tool_name,
                method="GET",
                path=(actuator.path + sub) or "/",
                route_name=f"{actuator.name}.{ep}",
                title=None,
                description=description,
                input_schema=schema,
                output_schema=None,
                path_params=(),
                query_params=tuple(query),
                body_key=None,
                read_only=True,
                own_auth=True,
            )
        )
    return tools


def _scheduler_list(app: Any, name: Optional[str], only: Optional[str] = None) -> dict[str, Any]:
    """The schedulers, or the one called ``name``. ``only`` is the one the tools are limited to."""
    schedulers = dict(getattr(app, "_schedulers", {}))
    if only is not None:
        name = name or only
        if name != only or name not in schedulers:
            raise HTTPError(404, f"no scheduler named {name!r}; these tools are for {only!r}")
    if name is None:
        return schedulers
    if name not in schedulers:
        raise HTTPError(404, f"no scheduler named {name!r}; there are: {', '.join(schedulers) or 'none'}")
    return {name: schedulers[name]}


def add_jobs(server: Any, *, scheduler: Optional[str], allow_run: bool) -> None:
    """Register the hidden routes and tools for ``mcp.add_jobs()``."""
    app = server.app
    if allow_run and not server.allow_writes:
        raise ValueError("add_jobs(allow_run=True) offers a tool that runs jobs; pass allow_writes=True to add_mcp() as well")

    async def list_scheduled_jobs():
        """Every scheduled job: its trigger, whether it is paused or running, next and last run, last status and error."""
        found = _scheduler_list(app, None, only=scheduler)
        return {name: s.info() for name, s in found.items()}

    async def get_job_queues():
        """Each durable job queue: its store, workers and how many jobs are waiting, running, done and failed."""
        return {name: await q.stats() for name, q in getattr(app, "_job_queues", {}).items()}

    server.tool(name="list_scheduled_jobs", title="Scheduled jobs")(list_scheduled_jobs)
    server.tool(name="get_job_queues", title="Job queues")(get_job_queues)
    server._tool_conditions["list_scheduled_jobs"] = lambda: bool(getattr(app, "_schedulers", {}))
    server._tool_conditions["get_job_queues"] = lambda: bool(getattr(app, "_job_queues", {}))

    if allow_run:

        async def run_scheduled_job(job: str, scheduler_name: Optional[str] = None):
            """Run one scheduled job now, outside its schedule, and wait for it to finish. A job
            already running isn't started twice unless it allows overlap. Returns its status,
            which is "running" for a job that goes on after this call stops waiting."""
            found = _scheduler_list(app, scheduler_name or None, only=scheduler)
            owners = [(n, s) for n, s in found.items() if job in s.jobs]
            if not owners:
                raise HTTPError(404, f"no scheduled job named {job!r}")
            if len(owners) > 1:
                raise HTTPError(400, f"more than one scheduler has a job named {job!r}; pass scheduler_name ({', '.join(n for n, _ in owners)})")
            sched_name, sched = owners[0]
            # In a task of its own: the call ending must not stop the job halfway.
            # The scheduler waits for it at shutdown, as for the runs it starts itself.
            run = asyncio.get_running_loop().create_task(_run_job(sched, job), name=f"cheema-scheduled:{job}")
            sched._runs.add(run)
            run.add_done_callback(sched._runs.discard)
            done, _ = await asyncio.wait({run}, timeout=server.timeout - min(1.0, server.timeout / 10))
            return {"scheduler": sched_name, "job": job, "status": run.result() if done else "running"}

        server.tool(name="run_scheduled_job", title="Run a scheduled job", read_only=False)(run_scheduled_job)
        server._tool_conditions["run_scheduled_job"] = lambda: bool(getattr(app, "_schedulers", {}))


async def _run_job(sched: Any, job: str) -> str:
    try:
        return await sched.run_now(job)
    except asyncio.CancelledError:
        raise
    except BaseException as exc:  # SystemExit out of a task would stop the server
        log_event("scheduler.failed", level=40, job=job, error=repr(exc))
        return "failed"


def _command_schema(cmd: Any) -> tuple[dict[str, Any], list[str]]:
    from ..commands import _converter

    try:
        hints = typing.get_type_hints(cmd.fn)
    except Exception:
        hints = {}
    properties: dict[str, Any] = {}
    required: list[str] = []
    for param in cmd._params():
        if param.name == "app":
            continue
        annotation = hints.get(param.name, param.annotation)
        convert, many = _converter(annotation)
        kind = "integer" if convert is int else "number" if convert is float else "string"
        if annotation is bool or isinstance(param.default, bool):
            kind = "boolean"
        schema: dict[str, Any] = {"type": "array", "items": {"type": kind}} if many else {"type": kind}
        if param.default is inspect.Parameter.empty:
            required.append(param.name)
        elif param.default is not None and isinstance(param.default, (int, float, str, bool)):
            schema["default"] = param.default
        properties[param.name] = schema
    return properties, required


def _command_value(value: Any, annotation: Any, name: str, default: Any = None) -> Any:
    from ..commands import _converter, _to_bool

    convert, many = _converter(annotation)
    if isinstance(default, bool) and convert is str:  # no annotation, and the schema says boolean
        convert = _to_bool

    def one(v: Any) -> Any:
        if convert is pathlib.Path:
            return pathlib.Path(str(v))
        if isinstance(v, bool) or convert in (str, int, float) and isinstance(v, convert):
            return v
        try:
            return convert(str(v))
        except (TypeError, ValueError, argparse.ArgumentTypeError):
            wanted = "true or false" if convert is _to_bool else getattr(convert, "__name__", "a value")
            raise HTTPError(400, f"{name} must be {wanted}") from None

    if many:
        if not isinstance(value, list):
            raise HTTPError(400, f"{name} must be a list")
        return [one(v) for v in value]
    return one(value)


def add_commands(server: Any, names: Iterable[str]) -> None:
    """Register a hidden route and a tool for each command in ``names``."""
    from .server import _TOOL_NAME, _only_from_mcp

    app = server.app
    wanted = [names] if isinstance(names, str) else list(names)
    if not wanted:
        raise ValueError("add_commands() needs the names of the commands to offer")
    if not server.allow_writes:
        raise ValueError("commands can change data, so add_commands() needs allow_writes=True on add_mcp()")
    commands = app.commands
    for cmd_name in wanted:
        cmd = commands.get(cmd_name)
        if cmd is None:
            raise ValueError(f"add_commands() names a command that doesn't exist: {cmd_name!r}; add it with @app.command() first")
        tool_name = cmd_name.replace("-", "_")
        if not _TOOL_NAME.match(tool_name):
            raise ValueError(f"command {cmd_name!r} doesn't make a valid MCP tool name")
        if not cmd.help.strip():
            raise ValueError(f"command {cmd_name!r} needs a docstring or help= to be an MCP tool")
        properties, required = _command_schema(cmd)
        hidden = f"{server._hidden_prefix}command/{tool_name}"

        def make_handler(command: Any) -> Callable[..., Any]:
            async def handler(payload: Any = Body(default=None)):
                args = payload if payload is not None else {}
                if not isinstance(args, dict):
                    raise HTTPError(400, "the arguments must be a JSON object")
                try:
                    hints = typing.get_type_hints(command.fn)
                except Exception:
                    hints = {}
                kwargs: dict[str, Any] = {}
                for param in command._params():
                    if param.name == "app":
                        kwargs["app"] = app
                    elif param.name in args and args[param.name] is not None:
                        kwargs[param.name] = _command_value(args[param.name], hints.get(param.name, param.annotation), param.name, param.default)
                    elif param.default is inspect.Parameter.empty:
                        raise HTTPError(400, f"missing required argument: {param.name}")
                try:
                    if inspect.iscoroutinefunction(command.fn):
                        value = await command.fn(**kwargs)
                    else:
                        value = await asyncio.to_thread(command.fn, **kwargs)
                        if inspect.isawaitable(value):
                            value = await value
                except SystemExit as exc:  # sys.exit() ends a command, not the server
                    value = exc.code if isinstance(exc.code, int) else 0 if exc.code is None else 1
                    if value and not isinstance(exc.code, int):
                        return JSONResponse({"command": command.name, "exit_code": 1, "error": str(exc.code)}, status=500, encoders={})
                    value = int(value)
                if isinstance(value, bool) or not isinstance(value, int):
                    out: dict[str, Any] = {"command": command.name, "result": _jsonable(value)}
                else:
                    out = {"command": command.name, "exit_code": value}
                return JSONResponse(out, status=200 if out.get("exit_code", 0) == 0 else 500, encoders={})

            return handler

        app.route("POST", hidden, name=f"cheema_mcp_command_{tool_name}", include_in_schema=False, dependencies=[Depends(_only_from_mcp)])(make_handler(cmd))
        server._command_tools.append((tool_name, cmd, properties, required, hidden))
    server._tools = None


def _jsonable(value: Any) -> Any:
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return str(value)


def command_tool(server: Any, tool_name: str, cmd: Any, properties: dict[str, Any], required: list[str], hidden: str) -> Any:
    from .server import MCPTool

    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return MCPTool(
        name=tool_name,
        method="POST",
        path=hidden,
        route_name=f"command:{cmd.name}",
        title=None,
        description=cmd.help.strip(),
        input_schema=schema,
        output_schema=None,
        path_params=(),
        query_params=(),
        body_key=None,
        read_only=False,
        destructive=False,
        arguments_as_body=True,
    )
