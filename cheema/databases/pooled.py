"""What the pooled connections share: worker threads, clean-up after a cancelled call, and handles
that stay safe to use once their connection has gone back to the pool.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import contextvars
import functools
import queue
import threading
import time
import weakref
from typing import Any, AsyncGenerator, AsyncIterator, Callable, Coroutine, Optional

from .base import BaseDatabase, db_logger

# How long a cancelled call may take to stop before its caller goes on without it.
_GRACE = 0.5
# How long shutdown waits for connections that are still busy.
CLOSE_TIMEOUT = 5.0

_CUT = "a call in this transaction was cancelled, which rolled the transaction back"

Step = tuple[str, Callable[[Any], Any]]


class WorkerThreads:
    """A few threads that belong to one database.

    With its own threads a database never waits for the rest of the app to free one, and a server
    that doesn't answer blocks nobody else. They are daemon threads, so a call stuck on such a
    server can't hold up the end of the process.
    """

    def __init__(self, size: int, name: str):
        self._size = size
        self._name = name
        self._queue: queue.SimpleQueue[Any] = queue.SimpleQueue()
        self._idle = threading.Semaphore(0)
        self._lock = threading.Lock()
        self._started = 0
        self._closed = False
        # A database that is dropped without close() takes its threads along.
        weakref.finalize(self, self._queue.put, None).atexit = False

    def submit(self, fn: Callable[..., Any], *args: Any) -> concurrent.futures.Future[Any]:
        """Run ``fn`` in a thread, in a copy of the caller's context."""
        call: concurrent.futures.Future[Any] = concurrent.futures.Future()
        job = (call, contextvars.copy_context(), fn, args)
        with self._lock:
            if self._closed:  # a request that outlived the database still has to close its connection
                threading.Thread(target=_do, args=job, daemon=True).start()
                return call
            self._queue.put(job)
            if not self._idle.acquire(blocking=False) and self._started < self._size:
                self._started += 1
                threading.Thread(target=_work, args=(self._queue, self._idle), name=f"cheema-db-{self._name}-{self._started}", daemon=True).start()
        return call

    def close(self) -> None:
        """Let the threads end once they have finished what was asked of them."""
        with self._lock:
            if not self._closed:
                self._closed = True
                self._queue.put(None)


def _work(jobs: queue.SimpleQueue[Any], idle: threading.Semaphore) -> None:
    while True:
        job = jobs.get()
        if job is None:
            jobs.put(None)  # for the next thread
            return
        _do(*job)
        del job
        idle.release()


def _do(call: concurrent.futures.Future[Any], context: contextvars.Context, fn: Callable[..., Any], args: tuple[Any, ...]) -> None:
    if call.set_running_or_notify_cancel():
        try:
            result = context.run(fn, *args)
        except BaseException as exc:
            call.set_exception(exc)
        else:
            call.set_result(result)


async def _wait_for(call: concurrent.futures.Future[Any], timeout: Optional[float] = None) -> None:
    """Wait until ``call`` has ended, however it ended."""
    loop = asyncio.get_running_loop()
    done = loop.create_future()

    def end() -> None:
        if not done.done():
            done.set_result(None)

    def tell(_call: Any) -> None:
        with contextlib.suppress(RuntimeError):  # the loop is gone
            loop.call_soon_threadsafe(end)

    call.add_done_callback(tell)
    await asyncio.wait([done], timeout=timeout)


def _close_unused(call: concurrent.futures.Future[Any]) -> None:
    with contextlib.suppress(Exception):  # it may have failed
        call.result().close()


class Link:
    """A driver connection with what the pool knows about it. One handle holds it at a time."""

    __slots__ = ("raw", "lock", "turn", "target", "depth", "raw_read", "raw_seen", "left", "undo", "stop", "cut", "cursors", "broken", "dirty", "slots", "temp", "switched", "lent")

    def __init__(self, raw: Any):
        self.raw = raw
        self.lock = asyncio.Lock()  # one call at a time
        self.turn = 0  # goes up each time the connection goes back to the pool
        self.target: Any = None  # the cursor the running call uses, where the driver interrupts cursors
        self.left: Optional[concurrent.futures.Future[Any]] = None  # a cancelled call still in its thread
        self.undo: list[Callable[[], Any]] = []  # what to do when that call ends
        self.stop = False
        self.broken = False
        self.slots: Any = None
        self.temp: Any = None
        self.switched = False  # transaction() turned the driver's own autocommit off
        self.lent = False  # a streamed reply has it, and another one took its place in the pool
        self.raw_read = self.raw_seen = False
        self.reset()

    def reset(self) -> None:
        self.depth = 0  # transaction() blocks open
        self.dirty = False  # a call failed before its commit, so a transaction may be open
        self.cut = False  # the open transaction() block lost its transaction to a cancelled call
        self.raw_seen = self.raw_seen or self.raw_read  # some request had ``raw``, and may have left a cursor open
        self.raw_read = False
        self.cursors: list[Any] = []  # of iterate() loops that haven't ended, so neither has their transaction

    @property
    def busy(self) -> bool:
        return self.left is not None or self.lock.locked()


class PooledConnection:
    """The handle a route gets. ``_link`` is the connection behind it.

    A handle may outlive its request: a streamed reply or a background task still has it after
    the connection went back. Its calls then borrow a connection from the pool, so they can't touch
    the one that now serves another request.
    """

    __slots__ = ("_link", "_db", "_returned", "_blocks", "_reads", "_loan", "_loans", "_loan_lock", "_kept", "_let_go")

    def __init__(self, link: Any, db: Any):
        self._link = link
        self._db = db
        self._returned = False
        self._kept = False  # the one who keeps it gives it back, not acquire()
        self._let_go: Optional[Callable[[], Coroutine[Any, Any, None]]] = None  # gives a kept one back early
        self._blocks = 0
        self._reads: list[Any] = []
        self._loan: Any = None
        self._loans = 0
        self._loan_lock: Optional[asyncio.Lock] = None

    @property
    def raw(self) -> Any:
        """The driver's own connection."""
        self._link.raw_read = True
        return self._link.raw

    def _give_up(self) -> Any:
        """The connection is going back to the pool: take it from this handle."""
        self._returned = True
        self._link.turn += 1
        return self._link

    def _in_loop(self) -> bool:
        """Whether someone still has an ``iterate()`` that hasn't ended."""
        return any(getattr(ref(), "ag_frame", None) is not None for ref in self._reads)

    async def _end_loops(self) -> None:
        """End the loops of a reply that was cut off, before the connection they read goes back."""
        for ref in self._reads:
            rows = ref()
            if rows is not None:
                with contextlib.suppress(Exception):  # it may be ending already
                    await rows.aclose()
            rows = None

    @contextlib.asynccontextmanager
    async def _on_loan(self) -> AsyncIterator[None]:
        if self._blocks and not self._loans:
            raise RuntimeError("the connection went back to the pool while its transaction was open, which rolled it back")
        if self._loan_lock is None:
            self._loan_lock = asyncio.Lock()
        async with self._loan_lock:
            if not self._loans:
                loan = self._db.acquire()
                self._link = (await loan.__aenter__())._link
                self._loan = loan
            self._loans += 1
        try:
            yield
        finally:
            self._loans -= 1
            if not self._loans:
                loan, self._loan = self._loan, None
                await loan.__aexit__(None, None, None)

    def _remember(self, rows: Any) -> Any:
        """Keep a weak reference to an ``iterate()`` generator, to know whether anyone still has it."""
        self._reads = [ref for ref in self._reads if ref() is not None]
        self._reads.append(weakref.ref(rows))
        return rows


class ThreadedConnection(PooledConnection):
    """A connection whose driver blocks, so each call runs in one of the database's threads."""

    __slots__ = ()

    _db: "ThreadedDatabase"

    def __init__(self, raw: Any, db: "ThreadedDatabase"):
        super().__init__(raw if isinstance(raw, Link) else Link(raw), db)

    async def _run(self, statement: str, fn: Callable[[Link], Any], *, undo: bool = False) -> Any:
        """Run ``fn(link)`` in a thread and count it as a query."""
        if not self._returned:
            link, turn = self._link, self._link.turn
            async with link.lock:
                if link.turn == turn:
                    return await self._run_on(link, statement, fn, undo)
        async with self._on_loan():
            async with self._link.lock:
                return await self._run_on(self._link, statement, fn, undo)

    async def _run_on(self, link: Link, statement: str, fn: Callable[[Link], Any], undo: bool) -> Any:
        db = self._db
        if link.left is not None or link.undo:
            await db._settle(link)
        if link.cut and not undo:
            raise RuntimeError(_CUT)
        if link.cursors and not self._in_loop():
            await db._close_left(link)
        started = time.perf_counter()
        error: Optional[BaseException] = None
        try:
            return await db._call(link, functools.partial(fn, link))
        except BaseException as exc:
            error = exc
            db._failed(link, exc)
            raise
        finally:
            db._record(statement, started, error)

    # -- reading in batches -----------------------------------------------------------------
    def iterate(self, sql: str, params: Any = None, *, batch_size: int = 500) -> AsyncIterator[dict[str, Any]]:
        """Yield rows in batches, so a large result never sits in memory at once."""
        return self._remember(self._rows(sql, params, batch_size))

    async def _rows(self, sql: str, params: Any, batch_size: int) -> AsyncIterator[dict[str, Any]]:
        # For a streamed reply, whose client may read slowly or not at all: it mustn't empty the pool.
        for_reply = self._returned or self._let_go is not None
        if for_reply and self._db._detaches:
            async with contextlib.aclosing(self._detached_rows(sql, params, batch_size)) as rows:
                async for row in rows:
                    yield row
            return
        async with self._on_loan() if self._returned else contextlib.nullcontext():
            if for_reply:
                await self._db._lend(self._link)
            db, link, turn = self._db, self._link, self._link.turn
            spent = 0.0  # without the time the reader takes between rows
            error: Optional[BaseException] = None
            cur: Any = None

            async def step(fn: Callable[..., Any], *args: Any) -> Any:
                nonlocal spent
                async with link.lock:
                    if link.left is not None or link.undo:
                        await db._settle(link)
                    if link.cut and fn is not db._end_reader:
                        raise RuntimeError(_CUT)
                    started = time.perf_counter()
                    try:
                        return await db._call(link, functools.partial(fn, link, *args), target=cur)
                    except BaseException as exc:
                        db._failed(link, exc)
                        raise
                    finally:
                        spent += time.perf_counter() - started

            finished = False
            try:
                cur = await step(db._reader)
                link.cursors.append(cur)
                await step(db._read_query, cur, sql, params)
                while True:
                    batch = await step(db._next_rows, cur, batch_size)
                    if not batch:
                        break
                    for row in batch:
                        yield row
                finished = True
            except GeneratorExit:  # the loop was left early, which is no error
                raise
            except BaseException as exc:
                error = exc
                raise
            finally:
                if cur is not None:
                    finished = finished and link.turn == turn
                    if link.left is not None:
                        link.undo.append(functools.partial(db._end_reader, link, cur, finished))
                    else:
                        await step(db._end_reader, cur, finished)
                if cur in link.cursors:  # not if the connection went back meanwhile
                    link.cursors.remove(cur)
                    link.dirty = link.dirty or not finished
                db._record(sql, time.perf_counter() - spent, error)

    async def _detached_rows(self, sql: str, params: Any, batch_size: int) -> AsyncGenerator[dict[str, Any], None]:
        """Run the query, give the connection back, and read the result without it."""
        db = self._db

        def start(link: Link) -> Link:
            cur = db._reader(link)
            try:
                db._read_query(link, cur, sql, params)
                reader = db._detach(link, cur)
            except BaseException:
                cur.close()
                raise
            db._after(link)
            return reader

        reader = await self._run(sql, start)
        try:
            if self._let_go is not None:
                await self._let_go()
            while True:
                async with reader.lock:
                    batch = await db._call(reader, functools.partial(db._next_rows, reader, reader.raw, batch_size))
                if not batch:
                    break
                for row in batch:
                    yield row
        finally:
            await db._close_links([reader])

    # -- transactions -----------------------------------------------------------------------
    @contextlib.asynccontextmanager
    async def _transaction(self) -> AsyncIterator[Any]:
        if self._returned:
            async with self._on_loan():
                async with self._block():
                    yield self
        else:
            async with self._block():
                yield self

    @contextlib.asynccontextmanager
    async def _block(self) -> AsyncIterator[None]:
        link, turn = self._link, self._link.turn
        depth = link.depth + 1
        begin, undo, done = self._db._transaction_steps(link, depth)
        link.depth = depth  # from here on: a block entered while this one begins is nested in it
        self._blocks += 1
        try:
            if begin is not None:
                try:
                    await self._run(*begin)
                except asyncio.CancelledError as exc:  # it may have begun all the same
                    await self._unwind(link, turn, undo, exc)
                    raise
            try:
                yield
            except BaseException as exc:
                await self._unwind(link, turn, undo, exc)
                raise
            if link.turn != turn:
                raise RuntimeError("the connection went back to the pool while its transaction was open, which rolled it back")
            if done is not None:
                try:
                    await self._run(*done)
                except BaseException as exc:
                    await self._unwind(link, turn, undo, exc)
                    raise
        finally:
            self._blocks -= 1
            if link.turn == turn:
                link.depth -= 1  # blocks of parallel tasks may end in any order
                if not link.depth:
                    link.cut = False

    async def _unwind(self, link: Link, turn: int, steps: list[Step], exc: BaseException) -> None:
        """Undo a block that failed. The error that ended it is the one the caller sees."""
        if link.turn != turn:  # rolled back when it went back to the pool
            return
        for i, (statement, fn) in enumerate(steps):
            # After a cancelled call the thread may still be at work, and the connection may be on its way
            # out. Don't keep the caller waiting: it is undone when the call ends or the connection closes.
            if link.left is not None or (link.broken and isinstance(exc, asyncio.CancelledError)):
                link.undo.append(functools.partial(fn, link))
                continue
            try:
                await self._run(statement, fn, undo=True)
            except asyncio.CancelledError:
                link.undo.extend(functools.partial(f, link) for _s, f in steps[i:])
                raise
            except Exception:
                db_logger.warning("%s failed on database %s", statement, self._db.name, exc_info=True)
                self._db._undo_failed(link)


class ThreadedDatabase(BaseDatabase):
    """A database whose driver blocks: its threads, and the care of connections that were cut off."""

    _threads: WorkerThreads

    def _start_threads(self, size: int) -> None:
        self._threads = WorkerThreads(size, self.name)
        self._tasks: set[asyncio.Task[Any]] = set()
        self._readers: weakref.WeakSet[Any] = weakref.WeakSet()  # what replies read while the connection is back in the pool

    # -- what each backend fills in ---------------------------------------------------------
    def _transaction_steps(self, link: Link, depth: int) -> tuple[Optional[Step], list[Step], Optional[Step]]:
        """What begins, undoes and ends a ``transaction()`` block, as ``(statement, fn(link))`` pairs."""
        raise NotImplementedError

    def _failed(self, link: Link, exc: BaseException) -> None:
        """A call failed or was cancelled."""

    def _undo_failed(self, link: Link) -> None:
        link.broken = True

    def _after(self, link: Link) -> None:
        """Runs in the worker thread after a call."""

    def _reader(self, link: Link) -> Any:
        raise NotImplementedError

    def _read_query(self, link: Link, cur: Any, sql: str, params: Any) -> None:
        raise NotImplementedError

    def _next_rows(self, link: Link, cur: Any, batch_size: int) -> list[dict[str, Any]]:
        raise NotImplementedError

    def _detach(self, link: Link, cur: Any) -> Link:
        """What goes on reading ``cur`` when ``link`` is back in the pool."""
        raise NotImplementedError

    async def _close_left(self, link: Link) -> None:
        """Called before the next statement when ``iterate()`` loops were left early."""

    def _end_reader(self, link: Link, cur: Any, finished: bool) -> None:
        cur.close()

    # -- calls ------------------------------------------------------------------------------
    async def _connect(self, connect: Callable[[], Any]) -> Any:
        """Open a driver connection in a thread."""
        call = self._threads.submit(connect)
        try:
            return await asyncio.wrap_future(call)
        except asyncio.CancelledError:
            self._unwanted(call)
            raise

    def _unwanted(self, call: concurrent.futures.Future[Any]) -> bool:
        """Nobody waits for this connection any more: close it when it is there. False if that is still to come."""
        if call.cancel():
            return True
        call.add_done_callback(lambda call: self._threads.submit(_close_unused, call))
        return call.done()

    async def _call(self, link: Link, fn: Callable[[], Any], *, target: Any = None) -> Any:
        """Run ``fn`` in a thread; the caller holds ``link.lock``.

        A cancelled caller doesn't stop the thread. The call is then interrupted if the driver can
        do that, and ``link.left`` keeps it if it is still running, so nobody uses the connection
        before it has ended.
        """
        link.stop = False
        link.target = target
        call = self._threads.submit(fn)
        link.left = call
        try:
            result = await asyncio.wrap_future(call)
        except asyncio.CancelledError:
            link.stop = True
            if not call.cancel() and self._can_interrupt(link):
                await self._interrupt(link, call, _GRACE)
            if call.done():
                link.left = None
                self._cut_off(link)
            raise
        except BaseException:
            link.left = None
            raise
        link.left = None
        return result

    def _cut_off(self, link: Link) -> None:
        """A cancelled call has ended."""

    def _can_interrupt(self, link: Link) -> bool:
        """Whether the driver can stop a call that is running, and only that."""
        return callable(getattr(link.raw, "interrupt", None))

    async def _interrupt(self, link: Link, call: concurrent.futures.Future[Any], limit: Optional[float] = None) -> None:
        deadline = None if limit is None else time.monotonic() + limit
        pause = 0.002
        while not call.done() and (deadline is None or time.monotonic() < deadline):
            # Again and again: it only stops a statement that is running at that moment.
            for running in (link.target, link.raw):
                with contextlib.suppress(Exception):  # not every cursor has it
                    running.interrupt()
            await _wait_for(call, pause)
            pause = min(pause * 2, 0.05)

    async def _settle(self, link: Link) -> None:
        """Wait for a call that was left behind and undo what it was part of; the caller holds ``link.lock``."""
        await self._settle_call(link)
        while link.undo:
            try:
                await self._call(link, link.undo[0])
            except Exception:
                db_logger.warning("clean-up failed on database %s", self.name, exc_info=True)
                self._undo_failed(link)
            link.undo.pop(0)

    async def _settle_call(self, link: Link) -> None:
        call = link.left
        if call is None:
            return
        if self._can_interrupt(link):
            await self._interrupt(link, call)
        elif not call.done():
            await _wait_for(call)
        link.left = None
        self._cut_off(link)

    # -- clean-up that a cancelled request can't cut short ----------------------------------
    def _background(self, work: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.get_running_loop().create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _clean_up(self, link: Link, work: Coroutine[Any, Any, None]) -> None:
        """Do ``work`` in a task of its own, and wait for it unless a thread still has the connection."""
        busy = link.busy
        task = self._background(work)
        if not busy:
            await asyncio.wait([task])

    async def _close_links(self, links: list[Link]) -> None:
        async def close(link: Link) -> None:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(CLOSE_TIMEOUT):
                    async with link.lock:
                        if link.left is not None:
                            await self._settle(link)
                        await self._call(link, link.raw.close)

        await asyncio.gather(*(close(link) for link in links))

    async def _stop_threads(self) -> None:
        if self._tasks:
            await asyncio.wait(list(self._tasks), timeout=CLOSE_TIMEOUT)
            for task in list(self._tasks):
                task.cancel()
        self._threads.close()
