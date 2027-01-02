"""Small helpers shared by everything that runs app-written handlers: jobs, brokers, events and the scheduler."""
from __future__ import annotations

import asyncio
from dataclasses import fields, is_dataclass
from typing import Any, Awaitable, Callable

from .annotations import resolve_name
from .pydantic_compat import dump_pydantic_model, is_pydantic_model_instance

CANCELLED_INSIDE = "the handler ended in CancelledError: something it waited for was cancelled"


async def run_handler(call: Awaitable[Any]) -> Any:
    """Await a handler's call. A ``CancelledError`` that isn't meant for this task is an ordinary failure.

    A handler that waits for a task somebody cancelled raises ``CancelledError`` too. Left alone, the
    worker running it would take that for its own stop signal and end.
    """
    try:
        return await call
    except asyncio.CancelledError as exc:
        task = asyncio.current_task()
        if task is None or task.cancelling():
            raise
        raise RuntimeError(CANCELLED_INSIDE) from exc


def annotated_as(fn: Callable[..., Any], annotation: Any, cls: type) -> bool:
    """True if a parameter of ``fn`` is annotated with ``cls``, also when the annotation is still text."""
    if annotation is cls:
        return True
    text = annotation if isinstance(annotation, str) else getattr(annotation, "__forward_arg__", None)
    if not isinstance(text, str):
        return False
    text = text.strip("'\"")  # quoted in a module that postpones annotations as well
    if text == cls.__name__:
        return True
    resolved = resolve_name(annotation, fn)
    if isinstance(resolved, type):
        return resolved is cls
    # A name imported under TYPE_CHECKING only: go by how it is written.
    package, _, name = text.rpartition(".")
    return name == cls.__name__ and package.split(".")[0] == "cheema"


def json_default(value: Any) -> Any:
    """``default=`` for ``json.dumps``: dataclasses and pydantic models as objects, anything else as its text."""
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: getattr(value, f.name) for f in fields(value)}
    if is_pydantic_model_instance(value):
        return dump_pydantic_model(value)
    return str(value)
