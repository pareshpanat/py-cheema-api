import asyncio
import inspect
from contextlib import asynccontextmanager
from types import FunctionType


@asynccontextmanager
async def timeout(seconds: float):
    if seconds is None or seconds <= 0:
        yield
        return
    async with asyncio.timeout(seconds):
        yield

def is_async_callable(fn):
    # An ``async def`` says so on its code object, which is far cheaper to read than ``inspect``.
    if fn.__class__ is FunctionType and fn.__code__.co_flags & inspect.CO_COROUTINE:
        return True
    return inspect.iscoroutinefunction(fn) or inspect.iscoroutinefunction(getattr(fn, "__call__", None))

async def run_sync(func, *args, **kwargs):
    return await asyncio.to_thread(func, *args, **kwargs)

async def call_callable(fn, *args, **kwargs):
    if is_async_callable(fn):
        return await fn(*args, **kwargs)
    if fn.__class__ is FunctionType and fn.__code__.co_flags & (inspect.CO_ASYNC_GENERATOR | inspect.CO_GENERATOR):
        result = fn(*args, **kwargs)  # runs nothing yet, so it needs no thread, and no wait for a free one
    else:
        result = await run_sync(fn, *args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


def watch_disconnect(receive, record):
    """``receive`` that reports the code a WebSocket client closed with.

    When the client closes first the app sends no ``websocket.close``, so middleware that only
    watches what is sent can't tell a normal disconnect from a failure.
    """

    async def watched():
        message = await receive()
        if message.get("type") == "websocket.disconnect":
            record(int(message.get("code") or 1005))
        return message

    return watched
