"""Runs the ``auth=`` gate of a mount, the docs pages, the status route, the actuator or an MCP endpoint.

A gate is called with the ``Request``. It may also be written like a dependency: parameters such
as ``user=Depends(current_user)``, ``token: str = Header()`` or ``Query()`` are filled in, a
``yield`` is allowed, and ``Depends(...)`` or ``Security(..., scopes=[...])`` itself can be passed.
"""
from __future__ import annotations

import inspect
from typing import Any, Optional

from .annotations import resolved_signature
from .deps import (
    DepCache,
    Depends,
    ParamSpec,
    _plan_parameter,
    resolve_dependencies,
    run_cleanups,
)
from .errors import HTTPError
from .request import Request, WebSocket
from .utils import call_callable, run_sync

_PLANS: dict[Any, Optional[list[ParamSpec]]] = {}
_PLANS_LIMIT = 256


def gate_call(gate: Any) -> Any:
    """The function behind a gate that was given as ``Depends(...)`` or ``Security(...)``."""
    return gate.call if isinstance(gate, Depends) else gate


def check_gate(gate: Any, where: str) -> None:
    """Refuse, when the app is set up, an ``auth=`` that could never work."""
    if gate is not None and not callable(gate_call(gate)):
        raise TypeError(f"{where} needs a function that takes the request, not {type(gate).__name__}")


def _plan(fn: Any) -> Optional[list[ParamSpec]]:
    """What to fill in besides the request, or ``None`` for a gate that only takes the request."""
    try:
        return _PLANS[fn]
    except KeyError:
        cacheable = True
    except TypeError:  # unhashable callable
        cacheable = False
    try:
        params = list(resolved_signature(fn).parameters.values())
    except (TypeError, ValueError):  # a builtin: nothing to look at
        return None
    specs: list[ParamSpec] = []
    marked = takes_request = False
    for p in params:
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            continue
        spec = _plan_parameter(p.name, p.annotation, p.default, request_types=(Request, WebSocket))
        if spec.kind == "auto":
            if takes_request or p.default is not inspect.Parameter.empty:
                continue  # an ordinary argument keeps its own default: a caller must not set it
            spec = ParamSpec(p.name, "request", Request, p.default)
        takes_request = takes_request or spec.kind == "request"
        marked = marked or spec.kind in ("dep", "param")
        specs.append(spec)
    plan = specs if marked else None
    if cacheable:
        if len(_PLANS) >= _PLANS_LIMIT:
            _PLANS.clear()
        _PLANS[fn] = plan
    return plan


def _is_sign_in(fn: Any) -> bool:
    """One of the built-in helpers, such as ``jwt_auth()``: its ``None`` means nobody signed in."""
    return getattr(fn, "__cheema_security_requirement__", None) is not None


async def _no_body():
    raise RuntimeError("an auth= gate can't read the request body here: the app behind it still needs it")


_NOTHING = object()


async def ask_gate(gate: Any, req: Request, *, on_loop: bool = False) -> Any:
    """Ask ``gate`` about a request.

    Returns ``False`` for a refusal, a ``Response`` to send instead, or else what the gate gave
    for the caller it let in. Raises what the gate raised. ``on_loop`` calls a plain function on
    the event loop instead of in a thread.
    """
    app = req.scope.get("app")
    overrides = getattr(app, "dependency_overrides", None) or {}
    fn = gate_call(gate)
    plan = [ParamSpec("gate", "dep", None, gate, gate)] if isinstance(gate, Depends) else _plan(fn)
    cleanups: list[Any] = []
    found = DepCache()
    failed: Optional[BaseException] = None
    try:
        if plan is None:
            value = fn(req) if on_loop else await call_callable(fn, req)
            if inspect.isawaitable(value):
                value = await value
        else:
            receive = req.scope.get("cheema.receive") or _no_body
            kwargs, cleanups = await resolve_dependencies(
                plan, req=req, receive=receive, path_param_names=set(), validate_body_fn=None,
                body_param_name=None, body_param_names=None, dep_cache=found, dependency_overrides=overrides,
            )
            value = kwargs["gate"] if isinstance(gate, Depends) else await call_callable(fn, **kwargs)
        if inspect.isasyncgen(value):
            generator = value
            cleanups.append(generator.aclose)
            value = await anext(generator, _NOTHING)
        elif inspect.isgenerator(value):
            generator = value

            async def close():
                await run_sync(generator.close)

            cleanups.append(close)
            value = await run_sync(next, generator, _NOTHING)
    except BaseException as exc:
        failed = exc
        raise
    finally:
        await run_cleanups(cleanups, failed)
    if isinstance(value, HTTPError):  # returned where it was meant to be raised
        raise value
    if value is _NOTHING:
        raise RuntimeError("an auth= gate with yield did not yield")
    if isinstance(value, Depends) or inspect.isawaitable(value):
        raise TypeError(f"an auth= gate returned {type(value).__name__}, which says nothing about the caller")
    if value is None:
        # Of two optional sign-ins, a token or an API key, one is enough.
        signed_in = [who is not None for call, who in (*found.items(), *found.uncached) if _is_sign_in(call)]
        if _is_sign_in(fn) or (signed_in and not any(signed_in)):
            return False
    return value

