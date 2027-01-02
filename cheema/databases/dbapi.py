"""Backends for any PEP 249 (DB-API) driver: MySQL, SQL Server, Oracle, DuckDB and the warehouses.

Each driver is an optional extra, imported in ``connect()``. Calls run in worker threads, so the
event loop never waits on the network or the disk. ``DBAPIDatabase`` takes any driver you pass it.
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import itertools
import re
import socket
from contextlib import asynccontextmanager
from typing import (
    Any,
    AsyncIterator,
    Callable,
    Iterable,
    Mapping,
    Optional,
    Sequence,
    Union,
)
from urllib.parse import parse_qsl, unquote, urlsplit

from .base import db_logger
from .extras import _need
from .pooled import (
    CLOSE_TIMEOUT,
    Link,
    Step,
    ThreadedConnection,
    ThreadedDatabase,
    _wait_for,
)

Params = Union[Sequence[Any], Mapping[str, Any], None]

# Driver errors that mean the connection itself is gone, so it must not go back into the pool.
_BROKEN_ERRORS = ("OperationalError", "InterfaceError")


def _rows(cur: Any, rows: Iterable[Any]) -> list[dict[str, Any]]:
    names = [d[0] for d in (cur.description or ())]
    return [dict(zip(names, row)) for row in rows]


def _execute(cur: Any, sql: str, params: Params) -> None:
    if params:
        cur.execute(sql, params)
    else:
        cur.execute(sql)


class DBAPIConnection(ThreadedConnection):
    """One pooled DB-API connection, with the same helpers as ``SQLiteConnection``.

    Rows come back as dicts keyed by column name. Placeholders are the driver's own (its
    ``paramstyle``): ``%s`` for MySQL, ``?`` for SQL Server and DuckDB, ``:name`` for Oracle and
    Databricks, ``%(name)s`` for Snowflake and BigQuery. Outside ``transaction()`` each call is
    committed as it runs. ``raw`` is the driver's connection.
    """

    __slots__ = ()

    _db: "DBAPIDatabase"

    # -- plumbing ---------------------------------------------------------------------------
    @property
    def _broken(self) -> bool:
        return self._link.broken

    @property
    def _dirty(self) -> bool:
        return self._link.dirty

    def _failed(self, exc: BaseException) -> None:
        self._db._failed(self._link, exc)

    def _query(self, sql: str, params: Params, read: Callable[[Any], Any]) -> Callable[[Link], Any]:
        db = self._db

        if db.autocommits and str(sql).lstrip()[:5].lower() in ("begin", "start"):
            self._link.dirty = True  # the caller's own transaction, which may be left open

        def run(link: Link):
            cur, close = db._cursor(link, sql)
            try:
                _execute(cur, sql, params)
                result = read(cur)
            finally:
                close()
            db._after(link)
            return result

        return run

    # -- queries ----------------------------------------------------------------------------
    async def execute(self, sql: str, params: Params = None) -> int:
        """Run one statement; returns the number of rows changed (``-1`` when the driver doesn't say)."""
        return await self._run(sql, self._query(sql, params, lambda cur: cur.rowcount))

    async def execute_returning_id(self, sql: str, params: Params = None) -> Any:
        """Run an INSERT and return the driver's ``lastrowid`` (``None`` where the driver has none)."""
        return await self._run(sql, self._query(sql, params, lambda cur: getattr(cur, "lastrowid", None)))

    async def executemany(self, sql: str, seq_of_params: Iterable[Params]) -> int:
        db, rows = self._db, list(seq_of_params)

        def run(link: Link):
            cur, close = db._cursor(link, sql)
            try:
                cur.executemany(sql, rows)
                result = cur.rowcount
            finally:
                close()
            db._after(link)
            return result

        return await self._run(sql, run)

    async def fetch_all(self, sql: str, params: Params = None) -> list[dict[str, Any]]:
        return await self._run(sql, self._query(sql, params, lambda cur: _rows(cur, cur.fetchall())))

    async def fetch_one(self, sql: str, params: Params = None) -> Optional[dict[str, Any]]:
        def read(cur):
            row = cur.fetchone()
            return _rows(cur, [row])[0] if row is not None else None

        return await self._run(sql, self._query(sql, params, read))

    async def fetch_val(self, sql: str, params: Params = None, default: Any = None) -> Any:
        def read(cur):
            row = cur.fetchone()
            return row[0] if row is not None else default

        return await self._run(sql, self._query(sql, params, read))

    # -- transactions -----------------------------------------------------------------------
    @property
    def in_transaction(self) -> bool:
        return self._link.depth > 0

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator["DBAPIConnection"]:
        """Commit when the block ends, roll back on an error.

        Nested blocks use savepoints where the backend supports them (MySQL); otherwise they join
        the outer transaction. Warehouses without transactions (Databricks SQL, BigQuery) run each
        statement as it comes, so the block only groups them.
        """
        if not self._db.transactions:
            yield self
            return
        async with self._transaction():
            yield self


class DBAPIDatabase(ThreadedDatabase):
    """A pool of connections from any PEP 249 driver.

    ``connect`` is a callable with no arguments that returns a new driver connection, for example
    ``functools.partial(pymysql.connect, host="db", user="app")``. Connections are opened as
    requests need them, up to ``pool_size``; ``min_size`` of them are opened at startup so bad
    settings show up straight away.

    - ``autocommits``: the driver commits each statement by itself (DuckDB, Snowflake), so
      ``transaction()`` starts one with ``begin``. Otherwise Cheema commits after each call.
    - ``transactions=False``: the backend has none (Databricks SQL, BigQuery).
    - ``savepoints``: nested ``transaction()`` blocks use ``SAVEPOINT``.
    """

    kind = "dbapi"

    def __init__(
        self,
        connect: Optional[Callable[[], Any]] = None,
        *,
        name: str = "main",
        pool_size: int = 5,
        min_size: int = 1,
        acquire_timeout: float = 10.0,
        ping_sql: str = "SELECT 1",
        autocommits: bool = False,
        transactions: bool = True,
        savepoints: bool = False,
        begin: Optional[str] = "BEGIN",
        slow_query_ms: Optional[float] = None,
    ):
        super().__init__(name=name, slow_query_ms=slow_query_ms)
        if pool_size < 1:
            raise ValueError("pool_size must be at least 1")
        if not 0 <= min_size <= pool_size:
            raise ValueError("min_size must be between 0 and pool_size")
        self._connect_fn = connect
        self.pool_size = int(pool_size)
        self.min_size = int(min_size)
        self.acquire_timeout = acquire_timeout
        self.ping_sql = ping_sql
        self.autocommits = bool(autocommits)
        self.transactions = bool(transactions)
        self.savepoints = bool(savepoints)
        self.begin_statement = begin
        self._idle: list[Link] = []
        self._open_count = 0
        self._slots: Any = None  # a semaphore, made when the pool opens
        self._only_copy = False  # the connection holds the database itself, so it is never replaced

    # -- driver hook ------------------------------------------------------------------------
    def _connect_raw(self) -> Any:
        """Open one driver connection. Runs in a worker thread; named backends override it."""
        if self._connect_fn is None:
            raise TypeError("DBAPIDatabase needs a connect callable")
        return self._connect_fn()

    def _prepare(self) -> None:
        """Import the driver and build shared clients. Runs in a worker thread before the pool opens."""

    def _release_shared(self) -> None:
        """Close what ``_prepare()`` built. Runs in a worker thread after the pool closes."""

    def _cursor(self, link: Link, sql: str) -> tuple[Any, Callable[[], Any]]:
        """A cursor to run ``sql`` on, and what to call when its result has been read."""
        cur = link.raw.cursor()
        return cur, cur.close

    def _is_lost(self, exc: BaseException) -> bool:
        """Whether ``exc`` says that the connection is gone."""
        return any(cls.__name__ in _BROKEN_ERRORS for cls in type(exc).__mro__)

    def _begins(self, link: Link) -> Optional[str]:
        """The statement ``transaction()`` begins with, or ``None`` when the driver always has a transaction open."""
        return self.begin_statement if self.autocommits else None

    def _rollback(self, link: Link) -> None:
        link.raw.rollback()

    def _abort(self, link: Link) -> None:
        """Make a call that nobody waits for end sooner, if the driver has a way."""

    def _tidy(self, link: Link) -> None:
        """Runs in a worker thread before the connection goes back to the pool."""

    # -- calls ------------------------------------------------------------------------------
    def _after(self, link: Link) -> None:
        """Runs in the worker thread after a call: commit it unless a transaction is open."""
        if self.transactions and not self.autocommits and link.depth == 0 and not link.stop:
            link.raw.commit()

    def _failed(self, link: Link, exc: BaseException) -> None:
        link.dirty = True
        if isinstance(exc, asyncio.CancelledError):
            if not callable(getattr(link.raw, "interrupt", None)):
                # The driver was left halfway, so this connection isn't used for another request.
                link.broken = True
            if self.transactions and not self.autocommits and link.depth == 0:
                link.undo.append(functools.partial(self._rollback, link))
        elif self._is_lost(exc):
            link.broken = True

    def _transaction_steps(self, link: Link, depth: int) -> tuple[Optional[Step], list[Step], Optional[Step]]:
        if depth == 1:
            return self._begin_step(link), [("ROLLBACK", self._ended(self._rollback))], ("COMMIT", self._ended(lambda link: link.raw.commit()))
        if not self.savepoints:
            return None, [], None
        name = f"cheema_sp_{depth}"
        begin, undo, done = (self._step(f"{verb} {name}") for verb in ("SAVEPOINT", "ROLLBACK TO SAVEPOINT", "RELEASE SAVEPOINT"))
        return begin, [undo], done

    def _step(self, statement: str) -> Step:
        def run(link: Link) -> None:
            cur, close = self._cursor(link, statement)
            try:
                cur.execute(statement)
            finally:
                close()

        return statement, run

    def _begin_step(self, link: Link) -> Optional[Step]:
        begin = self._begins(link)
        if begin:
            return self._step(begin)
        if getattr(link.raw, "autocommit", None) is not True:
            return None

        def run(link: Link) -> None:  # a connection opened with autocommit=True
            link.raw.autocommit = False
            link.switched = True

        return "BEGIN", run

    def _ended(self, end: Callable[[Link], Any]) -> Callable[[Link], None]:
        def run(link: Link) -> None:
            end(link)
            if link.switched:
                link.raw.autocommit = True
                link.switched = False

        return run

    def _reader(self, link: Link) -> Any:
        return link.raw.cursor()

    def _read_query(self, link: Link, cur: Any, sql: str, params: Params) -> None:
        _execute(cur, sql, params)

    def _next_rows(self, link: Link, cur: Any, batch_size: int) -> list[dict[str, Any]]:
        return _rows(cur, cur.fetchmany(batch_size))

    def _end_reader(self, link: Link, cur: Any, finished: bool) -> None:
        cur.close()
        if finished:
            self._after(link)

    # -- pool -------------------------------------------------------------------------------
    async def _discard(self, link: Link) -> None:
        self._open_count -= 1
        with contextlib.suppress(Exception):
            await self._call(link, link.raw.close)

    async def _open(self) -> None:
        self._start_threads(self.pool_size + 1)
        self._slots = asyncio.Semaphore(self.pool_size)
        self._idle = []
        self._open_count = 0
        try:
            await asyncio.wrap_future(self._threads.submit(self._prepare))
            for _ in range(self.min_size):
                raw = await self._connect(self._connect_raw)
                self._open_count += 1
                self._idle.append(Link(raw))
        except BaseException:
            await self._shutdown()
            raise

    async def _shutdown(self) -> None:
        idle, self._idle = self._idle, []
        self._open_count -= len(idle)
        await self._close_links(idle)
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(CLOSE_TIMEOUT):
                await asyncio.wrap_future(self._threads.submit(self._release_shared))
        await self._stop_threads()

    async def _checkout(self) -> DBAPIConnection:
        slots = self._slots
        if slots.locked():
            self.stats.waits += 1
        try:
            if slots.locked():
                async with asyncio.timeout(self.acquire_timeout):
                    await slots.acquire()
            else:
                await slots.acquire()
        except TimeoutError:
            raise self._none_free(self.acquire_timeout) from None
        if self._idle:
            link = self._idle.pop()
        else:
            try:
                call = self._threads.submit(self._connect_raw)
                link = Link(await asyncio.wrap_future(call))
            except asyncio.CancelledError:
                if self._unwanted(call):
                    slots.release()
                else:  # the thread is still connecting: its place in the pool is free when it has finished
                    self._background(self._connected_late(call, slots))
                raise
            except BaseException:
                slots.release()
                raise
            self._open_count += 1
        link.slots = slots
        return DBAPIConnection(link, self)

    async def _connected_late(self, call: Any, slots: asyncio.Semaphore) -> None:
        try:
            await _wait_for(call)
        finally:
            slots.release()

    async def _checkin(self, conn: DBAPIConnection) -> None:
        link = conn._give_up()
        if self._unread(link):  # a new connection takes less time than the rest of a large result
            link.broken = True
        if link.lent or link.busy or link.undo or link.broken or link.temp is not None or not self._connected or self._may_be_open(link):
            if link.left is not None and link.broken:
                self._abort(link)
            await self._clean_up(link, self._clean(link))
        else:
            self._keep(link)
            link.slots.release()

    def _may_be_open(self, link: Link) -> bool:
        """Whether a transaction may be open: never hand one to the next request."""
        return self.transactions and (link.depth > 0 or link.dirty or link.raw_read or bool(link.cursors))

    async def _clean(self, link: Link) -> None:
        try:
            async with link.lock:
                if link.left is not None:
                    await self._settle_call(link)
                spare = link.lent and self._open_count > self.pool_size
                if ((link.broken or spare) and not self._only_copy) or link.slots is not self._slots or not self._connected:
                    await self._discard(link)
                    return
                try:
                    await self._settle(link)
                    if self._may_be_open(link):
                        await self._call(link, functools.partial(self._ended(self._rollback), link))
                    await self._call(link, functools.partial(self._tidy, link))
                except Exception:
                    if not self._only_copy:
                        await self._discard(link)
                        return
                    db_logger.warning("rollback failed on database %s", self.name, exc_info=True)
            self._keep(link)
        finally:
            if link.lent:  # its place was given back when it was lent
                link.lent = False
            else:
                link.slots.release()

    def _keep(self, link: Link) -> None:
        link.reset()
        self._idle.append(link)

    async def _ping(self) -> bool:
        async with self.acquire() as conn:
            value = await conn.fetch_val(self.ping_sql)
        return value is not None

    def info(self) -> dict[str, Any]:
        data = super().info()
        data.update({"pool_size": self.pool_size, "open": self._open_count, "idle": len(self._idle)})
        return data


def _parse_url(url: str, scheme: str) -> dict[str, Any]:
    parts = urlsplit(url)
    if not parts.scheme.startswith(scheme):
        raise ValueError(f"expected a {scheme}:// URL, got {parts.scheme or 'none'}://")
    out: dict[str, Any] = {}
    if parts.hostname:
        out["host"] = parts.hostname
    if parts.port:
        out["port"] = parts.port
    if parts.username:
        out["user"] = unquote(parts.username)
    if parts.password:
        out["password"] = unquote(parts.password)
    path = parts.path.lstrip("/")
    if path:
        out["database"] = unquote(path)
    return out


def _flag(value: str) -> bool:
    text = value.strip().lower()
    if text not in ("1", "true", "yes", "on", "0", "false", "no", "off"):
        raise ValueError(value)
    return text in ("1", "true", "yes", "on")


# Options a MySQL URL may carry. Those that change what statements do (charset, sql_mode...) were
# never read from it, and starting now could change how a working app's data is stored.
_MYSQL_URL_OPTIONS: dict[str, Callable[[str], Any]] = {
    "connect_timeout": int,
    "read_timeout": int,
    "write_timeout": int,
    "unix_socket": str,
    "ssl_ca": str,
    "ssl_cert": str,
    "ssl_key": str,
    "ssl_disabled": _flag,
    "ssl_verify_cert": _flag,
    "ssl_verify_identity": _flag,
}


def _mysql_url_options(url: str) -> dict[str, Any]:
    options: dict[str, Any] = {}
    unused: list[str] = []
    for key, value in parse_qsl(urlsplit(url).query, keep_blank_values=True):
        if key == "charset" and value.lower() == "utf8mb4":
            continue
        try:
            options[key] = _MYSQL_URL_OPTIONS[key](value)
        except (KeyError, ValueError):
            unused.append(key)
    if unused:
        names = ", ".join(unused)
        db_logger.warning("these options in the MySQL URL have no effect: %s; pass them to MySQLDatabase() as keyword arguments", names, extra={"event": "db.url_options_ignored"})
    return options


class _Fetched:
    """The rows of a cursor that has them all."""

    def __init__(self, cur: Any):
        self.description = cur.description
        self._rows = iter(cur.fetchall())

    def fetchmany(self, size: int) -> list[Any]:
        return list(itertools.islice(self._rows, size))

    def close(self) -> None:
        self._rows = iter(())


class MySQLDatabase(DBAPIDatabase):
    """MySQL and MariaDB through PyMySQL (``pip install 'py-cheema-api[mysql]'``).

    Pass a URL (``mysql://user:password@host:3306/app``) or PyMySQL's own keyword arguments. The URL
    may end in ``?ssl_ca=...``, ``connect_timeout`` and the other TLS, timeout and socket options.
    Placeholders are ``%s`` or ``%(name)s``; nested transactions use savepoints.
    """

    kind = "mysql"

    def __init__(self, url: Optional[str] = None, *, name: str = "main", pool_size: int = 5, min_size: int = 1, acquire_timeout: float = 10.0, slow_query_ms: Optional[float] = None, **connect_kwargs: Any):
        super().__init__(name=name, pool_size=pool_size, min_size=min_size, acquire_timeout=acquire_timeout, savepoints=True, slow_query_ms=slow_query_ms)
        settings: dict[str, Any] = {"charset": "utf8mb4"}
        if url:
            settings.update(_parse_url(url, "mysql"))
            settings.update(_mysql_url_options(url))
        settings.update(connect_kwargs)
        self.connect_kwargs = settings
        self._detaches = "cursorclass" not in settings  # PyMySQL's own cursor has read all rows when the query returns

    def _connect_raw(self) -> Any:
        pymysql = _need("pymysql", "mysql", "MySQLDatabase")
        if "read_timeout" in self.connect_kwargs or "defer_connect" in self.connect_kwargs or not hasattr(pymysql, "Connection"):
            return pymysql.connect(**self.connect_kwargs)
        # PyMySQL's connect_timeout covers opening the socket only. Without a limit on the sign-in that
        # follows, a server that accepts connections and then stays silent would block this thread for good.
        raw = pymysql.connect(**self.connect_kwargs, defer_connect=True)
        raw._read_timeout = raw.connect_timeout
        raw.connect()
        raw._read_timeout = None
        return raw

    def _begins(self, link: Link) -> Optional[str]:
        # With autocommit=True (or a server that decides so) no transaction is open yet.
        autocommit = getattr(link.raw, "get_autocommit", None)
        return self.begin_statement if callable(autocommit) and autocommit() else None

    def _unread(self, link: Link) -> bool:
        return bool(getattr(getattr(link.raw, "_result", None), "unbuffered_active", False))  # an SSCursor

    def _detach(self, link: Link, cur: Any) -> Link:
        rows = _Fetched(cur)
        cur.close()
        return Link(rows)

    def _abort(self, link: Link) -> None:
        # The thread is waiting for the server. Shut the socket under it, so that it stops now.
        sock = getattr(link.raw, "_sock", None)
        if isinstance(sock, socket.socket):
            with contextlib.suppress(OSError):
                socket.socket.shutdown(sock, socket.SHUT_RDWR)


def _odbc_value(value: Any) -> str:
    text = str(value)
    if any(ch in text for ch in ";{}=") or text != text.strip():
        return "{" + text.replace("}", "}}") + "}"
    return text


class SQLServerDatabase(DBAPIDatabase):
    """Microsoft SQL Server and Azure SQL through pyodbc (``pip install 'py-cheema-api[mssql]'``).

    pyodbc needs Microsoft's ODBC driver on the machine. Pass a full ``connection_string``, or
    ``server``, ``database``, ``user`` and ``password``. Placeholders are ``?``. pyodbc has no
    ``lastrowid``: use ``OUTPUT INSERTED.id`` with ``fetch_val()`` instead.
    """

    kind = "sqlserver"

    def __init__(
        self,
        connection_string: Optional[str] = None,
        *,
        server: Optional[str] = None,
        database: Optional[str] = None,
        user: Optional[str] = None,
        password: Optional[str] = None,
        driver: str = "ODBC Driver 18 for SQL Server",
        encrypt: bool = True,
        trust_server_certificate: bool = False,
        name: str = "main",
        pool_size: int = 5,
        min_size: int = 1,
        acquire_timeout: float = 10.0,
        slow_query_ms: Optional[float] = None,
        **connect_kwargs: Any,
    ):
        super().__init__(name=name, pool_size=pool_size, min_size=min_size, acquire_timeout=acquire_timeout, slow_query_ms=slow_query_ms)
        if connection_string is None:
            if not server:
                raise ValueError("SQLServerDatabase needs connection_string or server")
            fields = {
                "DRIVER": driver,
                "SERVER": server,
                "DATABASE": database,
                "UID": user,
                "PWD": password,
                "Encrypt": "yes" if encrypt else "no",
                "TrustServerCertificate": "yes" if trust_server_certificate else "no",
            }
            parts = [f"DRIVER={{{str(driver).replace('}', '}}')}}}"]
            parts += [f"{key}={_odbc_value(value)}" for key, value in fields.items() if key != "DRIVER" and value is not None]
            connection_string = ";".join(parts)
        self.connection_string = connection_string
        self.connect_kwargs = connect_kwargs

    def _connect_raw(self) -> Any:
        return _need("pyodbc", "mssql", "SQLServerDatabase").connect(self.connection_string, **self.connect_kwargs)


class OracleDatabase(DBAPIDatabase):
    """Oracle through python-oracledb in thin mode, so no Oracle client is needed (``pip install 'py-cheema-api[oracle]'``).

    ``dsn`` is ``host:port/service`` or a TNS alias. Placeholders are ``:1`` or ``:name``.
    """

    kind = "oracle"

    def __init__(self, user: Optional[str] = None, password: Optional[str] = None, dsn: Optional[str] = None, *, name: str = "main", pool_size: int = 5, min_size: int = 1, acquire_timeout: float = 10.0, slow_query_ms: Optional[float] = None, **connect_kwargs: Any):
        super().__init__(name=name, pool_size=pool_size, min_size=min_size, acquire_timeout=acquire_timeout, ping_sql="SELECT 1 FROM DUAL", slow_query_ms=slow_query_ms)
        self.connect_kwargs = {k: v for k, v in {"user": user, "password": password, "dsn": dsn}.items() if v is not None}
        self.connect_kwargs.update(connect_kwargs)

    def _connect_raw(self) -> Any:
        return _need("oracledb", "oracle", "OracleDatabase").connect(**self.connect_kwargs)


_DUCKDB_SESSION = re.compile(r"(?i)^\s*(?:set|reset|use)\b|\btemp(?:orary)?\b")
_DUCKDB_TEMPORARY = (
    "SELECT 'TABLE', table_name FROM duckdb_tables() WHERE temporary "
    "UNION ALL SELECT 'VIEW', view_name FROM duckdb_views() WHERE temporary AND NOT internal"
)


class _WholeResult:
    """Reads a result at once. A DuckDB connection has one open result, which the next statement replaces."""

    def __init__(self, raw: Any):
        self.raw = raw
        self.rows: Any = iter(())
        self.description: Any = None

    def execute(self, sql: str, *params: Any) -> None:
        self.raw.execute(sql, *params)
        self.description = self.raw.description
        self.rows = iter(self.raw.fetchall())

    def fetchmany(self, size: int) -> list[Any]:
        return list(itertools.islice(self.rows, size))

    def close(self) -> None:
        self.rows = iter(())


class DuckDBDatabase(DBAPIDatabase):
    """DuckDB, the in-process analytics database (``pip install 'py-cheema-api[duckdb]'``).

    ``path`` is a file or ``":memory:"`` (one shared in-memory database). Placeholders are ``?``
    or ``$name``. Statements commit as they run; ``transaction()`` groups them.
    """

    kind = "duckdb"
    _lends = True

    def __init__(self, path: str = ":memory:", *, read_only: bool = False, config: Optional[Mapping[str, Any]] = None, name: str = "main", pool_size: int = 4, acquire_timeout: float = 10.0, slow_query_ms: Optional[float] = None):
        memory = path == ":memory:"
        super().__init__(name=name, pool_size=1 if memory else pool_size, min_size=1, acquire_timeout=acquire_timeout, autocommits=True, begin="BEGIN TRANSACTION", slow_query_ms=slow_query_ms)
        self.path = path
        self.read_only = read_only
        self.config = dict(config or {})
        self._only_copy = memory

    def _connect_raw(self) -> Any:
        duckdb = _need("duckdb", "duckdb", "DuckDBDatabase")
        return duckdb.connect(database=self.path, read_only=self.read_only, config=self.config)

    # A DuckDB cursor is a connection of its own. That suits single statements, but what belongs to
    # one connection (a transaction, a temporary table, a SET) has to run on ``raw`` itself.
    def _on_raw(self, link: Link, sql: Any = "") -> bool:
        if not callable(getattr(link.raw, "execute", None)):
            return False
        if link.temp is None and _DUCKDB_SESSION.search(str(sql)):
            link.temp = self._temporary(link)
        return link.depth > 0 or link.dirty or link.temp is not None

    def _cursor(self, link: Link, sql: str) -> tuple[Any, Callable[[], Any]]:
        if self._on_raw(link, sql):
            return link.raw, lambda: None
        link.target = cur = link.raw.cursor()
        return cur, cur.close

    def _step(self, statement: str) -> Step:
        def run(link: Link) -> None:
            raw = link.raw
            (raw if callable(getattr(raw, "execute", None)) else raw.cursor()).execute(statement)

        return statement, run

    def _reader(self, link: Link) -> Any:
        return _WholeResult(link.raw) if self._on_raw(link) else link.raw.cursor()

    def _all_taken(self) -> bool:
        return self._slots is not None and self._slots.locked()

    async def _lend(self, link: Link) -> None:
        if link.lent:
            return
        if self._only_copy and not self._idle:  # a file is opened again when a request needs it
            async with link.lock:
                raw = await self._call(link, link.raw.cursor)
            self._open_count += 1
            self._idle.append(Link(raw))
        link.lent = True
        link.slots.release()

    def _failed(self, link: Link, exc: BaseException) -> None:
        """An error or an interrupted call leaves the connection as good as it was."""

    def _rollback(self, link: Link) -> None:
        try:
            link.raw.rollback()
        except Exception as exc:
            if "no transaction is active" not in str(exc):
                raise

    def _temporary(self, link: Link) -> set[tuple[str, str]]:
        return set(link.raw.execute(_DUCKDB_TEMPORARY).fetchall())

    def _tidy(self, link: Link) -> None:
        if link.temp is not None:  # drop what this request made, as the next one may use the same names
            before, link.temp = link.temp, None
            for kind, name in self._temporary(link) - before:
                quoted = name.replace('"', '""')
                link.raw.execute(f'DROP {kind} IF EXISTS temp."{quoted}"')


class DatabricksSQLDatabase(DBAPIDatabase):
    """Databricks SQL warehouses through databricks-sql-connector (``pip install 'py-cheema-api[databricks]'``).

    Pass the warehouse's ``server_hostname`` and ``http_path`` and a way to sign in: an
    ``access_token``, or any other keyword argument the connector takes (such as
    ``credentials_provider`` for OAuth). Placeholders are ``:name``. Warehouses have no
    multi-statement transactions, so ``transaction()`` only groups statements. Connections open
    as requests need them (``min_size=0``), so startup doesn't wake a stopped warehouse.
    """

    kind = "databricks"

    def __init__(self, server_hostname: str, http_path: str, access_token: Optional[str] = None, *, catalog: Optional[str] = None, schema: Optional[str] = None, name: str = "main", pool_size: int = 4, min_size: int = 0, acquire_timeout: float = 30.0, slow_query_ms: Optional[float] = None, **connect_kwargs: Any):
        super().__init__(name=name, pool_size=pool_size, min_size=min_size, acquire_timeout=acquire_timeout, transactions=False, slow_query_ms=slow_query_ms)
        self.connect_kwargs: dict[str, Any] = {"server_hostname": server_hostname, "http_path": http_path}
        for key, value in (("access_token", access_token), ("catalog", catalog), ("schema", schema)):
            if value is not None:
                self.connect_kwargs[key] = value
        self.connect_kwargs.update(connect_kwargs)

    def _is_lost(self, exc: BaseException) -> bool:
        # An expired session is a plain DatabaseError, and there is no rollback that would notice it.
        return super()._is_lost(exc) or "SessionHandle" in str(exc)

    def _connect_raw(self) -> Any:
        return _need("databricks.sql", "databricks", "DatabricksSQLDatabase").connect(**self.connect_kwargs)


class SnowflakeDatabase(DBAPIDatabase):
    """Snowflake through snowflake-connector-python (``pip install 'py-cheema-api[snowflake]'``).

    Takes the connector's own keyword arguments: ``account``, ``user`` and a way to sign in
    (``password``, ``private_key``, ``authenticator``...), plus ``warehouse``, ``database``,
    ``schema`` and ``role``. Placeholders are ``%s`` or ``%(name)s``. Connections open as
    requests need them (``min_size=0``), so startup doesn't resume a suspended warehouse.
    """

    kind = "snowflake"

    def __init__(self, *, name: str = "main", pool_size: int = 4, min_size: int = 0, acquire_timeout: float = 30.0, slow_query_ms: Optional[float] = None, **connect_kwargs: Any):
        super().__init__(name=name, pool_size=pool_size, min_size=min_size, acquire_timeout=acquire_timeout, autocommits=True, begin="BEGIN", slow_query_ms=slow_query_ms)
        if "account" not in connect_kwargs:
            raise ValueError("SnowflakeDatabase needs account=")
        if connect_kwargs.get("autocommit") is False:  # then a transaction is always open, as with MySQL
            self.autocommits = False
        self.connect_kwargs = connect_kwargs

    def _connect_raw(self) -> Any:
        return _need("snowflake.connector", "snowflake", "SnowflakeDatabase").connect(**self.connect_kwargs)


class BigQueryDatabase(DBAPIDatabase):
    """Google BigQuery through google-cloud-bigquery's DB-API (``pip install 'py-cheema-api[bigquery]'``).

    Uses Application Default Credentials unless you pass ``credentials``. Placeholders are
    ``%(name)s``. BigQuery runs each statement as it comes, so ``transaction()`` only groups them.
    ``client`` is the shared ``bigquery.Client`` once connected.
    """

    kind = "bigquery"

    def __init__(self, project: Optional[str] = None, *, location: Optional[str] = None, credentials: Any = None, name: str = "main", pool_size: int = 4, min_size: int = 0, acquire_timeout: float = 30.0, slow_query_ms: Optional[float] = None, **client_kwargs: Any):
        super().__init__(name=name, pool_size=pool_size, min_size=min_size, acquire_timeout=acquire_timeout, transactions=False, slow_query_ms=slow_query_ms)
        self.client_kwargs = {k: v for k, v in {"project": project, "location": location, "credentials": credentials}.items() if v is not None}
        self.client_kwargs.update(client_kwargs)
        self.client: Any = None

    def _prepare(self) -> None:
        bigquery = _need("google.cloud.bigquery", "bigquery", "BigQueryDatabase")
        self.client = bigquery.Client(**self.client_kwargs)

    def _release_shared(self) -> None:
        client, self.client = self.client, None
        if client is not None and callable(getattr(client, "close", None)):
            client.close()

    def _connect_raw(self) -> Any:
        dbapi = _need("google.cloud.bigquery.dbapi", "bigquery", "BigQueryDatabase")
        return dbapi.connect(self.client)
