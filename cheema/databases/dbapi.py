"""Backends for any PEP 249 (DB-API) driver: MySQL, SQL Server, Oracle, DuckDB and the warehouses.

Each driver is an optional extra, imported in ``connect()``. Calls run in worker threads, so the
event loop never waits on the network or the disk. ``DBAPIDatabase`` takes any driver you pass it.
"""
from __future__ import annotations

import asyncio
import time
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
from urllib.parse import unquote, urlsplit

from .base import BaseDatabase
from .extras import _need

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


class DBAPIConnection:
    """One pooled DB-API connection, with the same helpers as ``SQLiteConnection``.

    Rows come back as dicts keyed by column name. Placeholders are the driver's own (its
    ``paramstyle``): ``%s`` for MySQL, ``?`` for SQL Server and DuckDB, ``:name`` for Oracle and
    Databricks, ``%(name)s`` for Snowflake and BigQuery. Outside ``transaction()`` each call is
    committed as it runs. ``raw`` is the driver's connection.
    """

    __slots__ = ("raw", "_db", "_depth", "_broken", "_dirty")

    def __init__(self, raw: Any, db: "DBAPIDatabase"):
        self.raw = raw
        self._db = db
        self._depth = 0
        self._broken = False
        self._dirty = False  # a call failed before its commit, so a transaction may be open

    # -- plumbing ---------------------------------------------------------------------------
    def _after(self) -> None:
        """Runs in the worker thread after a call: commit it unless a transaction is open."""
        db = self._db
        if db.transactions and not db.autocommits and self._depth == 0:
            self.raw.commit()

    async def _run(self, statement: str, fn: Callable[[], Any]) -> Any:
        started = time.perf_counter()
        error: Optional[BaseException] = None
        try:
            return await asyncio.to_thread(fn)
        except BaseException as exc:
            error = exc
            self._failed(exc)
            raise
        finally:
            self._db._record(statement, started, error)

    def _failed(self, exc: BaseException) -> None:
        self._dirty = True
        if type(exc).__name__ in _BROKEN_ERRORS:
            self._broken = True

    def _call(self, sql: str, params: Params, read: Callable[[Any], Any]) -> Callable[[], Any]:
        def run():
            cur = self.raw.cursor()
            try:
                _execute(cur, sql, params)
                result = read(cur)
            finally:
                cur.close()
            self._after()
            return result

        return run

    # -- queries ----------------------------------------------------------------------------
    async def execute(self, sql: str, params: Params = None) -> int:
        """Run one statement; returns the number of rows changed (``-1`` when the driver doesn't say)."""
        return await self._run(sql, self._call(sql, params, lambda cur: cur.rowcount))

    async def execute_returning_id(self, sql: str, params: Params = None) -> Any:
        """Run an INSERT and return the driver's ``lastrowid`` (``None`` where the driver has none)."""
        return await self._run(sql, self._call(sql, params, lambda cur: getattr(cur, "lastrowid", None)))

    async def executemany(self, sql: str, seq_of_params: Iterable[Params]) -> int:
        rows = list(seq_of_params)

        def run():
            cur = self.raw.cursor()
            try:
                cur.executemany(sql, rows)
                result = cur.rowcount
            finally:
                cur.close()
            self._after()
            return result

        return await self._run(sql, run)

    async def fetch_all(self, sql: str, params: Params = None) -> list[dict[str, Any]]:
        return await self._run(sql, self._call(sql, params, lambda cur: _rows(cur, cur.fetchall())))

    async def fetch_one(self, sql: str, params: Params = None) -> Optional[dict[str, Any]]:
        def read(cur):
            row = cur.fetchone()
            return _rows(cur, [row])[0] if row is not None else None

        return await self._run(sql, self._call(sql, params, read))

    async def fetch_val(self, sql: str, params: Params = None, default: Any = None) -> Any:
        def read(cur):
            row = cur.fetchone()
            return row[0] if row is not None else default

        return await self._run(sql, self._call(sql, params, read))

    async def iterate(self, sql: str, params: Params = None, *, batch_size: int = 500) -> AsyncIterator[dict[str, Any]]:
        """Yield rows in batches with ``fetchmany``, so a large result never sits in memory at once."""
        started = time.perf_counter()
        error: Optional[BaseException] = None
        cur = await asyncio.to_thread(self.raw.cursor)
        try:
            await asyncio.to_thread(_execute, cur, sql, params)
            while True:
                batch = await asyncio.to_thread(cur.fetchmany, batch_size)
                if not batch:
                    break
                for row in _rows(cur, batch):
                    yield row
        except BaseException as exc:
            error = exc
            self._failed(exc)
            raise
        finally:
            await asyncio.to_thread(cur.close)
            if error is None:
                await asyncio.to_thread(self._after)
            self._db._record(sql, started, error)

    # -- transactions -----------------------------------------------------------------------
    @property
    def in_transaction(self) -> bool:
        return self._depth > 0

    def _exec_plain(self, statement: str) -> None:
        cur = self.raw.cursor()
        try:
            cur.execute(statement)
        finally:
            cur.close()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator["DBAPIConnection"]:
        """Commit when the block ends, roll back on an error.

        Nested blocks use savepoints where the backend supports them (MySQL); otherwise they join
        the outer transaction. Warehouses without transactions (Databricks SQL, BigQuery) run each
        statement as it comes, so the block only groups them.
        """
        db = self._db
        if not db.transactions:
            yield self
            return
        self._depth += 1
        depth = self._depth
        savepoint = f"cheema_sp_{depth}" if depth > 1 and db.savepoints else None
        try:
            if depth == 1:
                begin = db.begin_statement
                if db.autocommits and begin:
                    await self._run(begin, lambda: self._exec_plain(begin))
            elif savepoint:
                await self._run(f"SAVEPOINT {savepoint}", lambda: self._exec_plain(f"SAVEPOINT {savepoint}"))
            try:
                yield self
            except BaseException:
                if depth == 1:
                    await self._run("ROLLBACK", self.raw.rollback)
                elif savepoint:
                    await self._run(f"ROLLBACK TO SAVEPOINT {savepoint}", lambda: self._exec_plain(f"ROLLBACK TO SAVEPOINT {savepoint}"))
                raise
            else:
                if depth == 1:
                    await self._run("COMMIT", self.raw.commit)
                elif savepoint:
                    await self._run(f"RELEASE SAVEPOINT {savepoint}", lambda: self._exec_plain(f"RELEASE SAVEPOINT {savepoint}"))
        finally:
            self._depth -= 1


class DBAPIDatabase(BaseDatabase):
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
        self._idle: list[DBAPIConnection] = []
        self._open_count = 0
        self._slots: Optional[asyncio.Semaphore] = None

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

    # -- pool -------------------------------------------------------------------------------
    async def _new(self) -> DBAPIConnection:
        raw = await asyncio.to_thread(self._connect_raw)
        self._open_count += 1
        return DBAPIConnection(raw, self)

    async def _discard(self, conn: DBAPIConnection) -> None:
        self._open_count -= 1
        try:
            await asyncio.to_thread(conn.raw.close)
        except Exception:
            pass

    async def _open(self) -> None:
        self._slots = asyncio.Semaphore(self.pool_size)
        self._idle = []
        self._open_count = 0
        try:
            await asyncio.to_thread(self._prepare)
            for _ in range(self.min_size):
                self._idle.append(await self._new())
        except BaseException:
            await self._shutdown()
            raise

    async def _shutdown(self) -> None:
        idle, self._idle = self._idle, []
        for conn in idle:
            await self._discard(conn)
        await asyncio.to_thread(self._release_shared)

    async def _checkout(self) -> DBAPIConnection:
        slots = self._slots
        assert slots is not None
        if slots.locked():
            self.stats.waits += 1
        try:
            await asyncio.wait_for(slots.acquire(), self.acquire_timeout)
        except asyncio.TimeoutError:
            raise TimeoutError(f"no free connection in database {self.name!r} after {self.acquire_timeout}s") from None
        try:
            if self._idle:
                return self._idle.pop()
            return await self._new()
        except BaseException:
            slots.release()
            raise

    async def _checkin(self, conn: DBAPIConnection) -> None:
        try:
            if conn._broken or not self._connected:
                await self._discard(conn)
                return
            if self.transactions and (conn._depth > 0 or conn._dirty):
                # Never hand an open transaction to the next request.
                try:
                    await asyncio.to_thread(conn.raw.rollback)
                except Exception:
                    await self._discard(conn)
                    return
            conn._depth = 0
            conn._dirty = False
            self._idle.append(conn)
        finally:
            if self._slots is not None:
                self._slots.release()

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


class MySQLDatabase(DBAPIDatabase):
    """MySQL and MariaDB through PyMySQL (``pip install 'py-cheema-api[mysql]'``).

    Pass a URL (``mysql://user:password@host:3306/app``) or PyMySQL's own keyword arguments.
    Placeholders are ``%s`` or ``%(name)s``; nested transactions use savepoints.
    """

    kind = "mysql"

    def __init__(self, url: Optional[str] = None, *, name: str = "main", pool_size: int = 5, min_size: int = 1, acquire_timeout: float = 10.0, slow_query_ms: Optional[float] = None, **connect_kwargs: Any):
        super().__init__(name=name, pool_size=pool_size, min_size=min_size, acquire_timeout=acquire_timeout, savepoints=True, slow_query_ms=slow_query_ms)
        settings: dict[str, Any] = {"charset": "utf8mb4"}
        if url:
            settings.update(_parse_url(url, "mysql"))
        settings.update(connect_kwargs)
        self.connect_kwargs = settings

    def _connect_raw(self) -> Any:
        return _need("pymysql", "mysql", "MySQLDatabase").connect(**self.connect_kwargs)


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


class DuckDBDatabase(DBAPIDatabase):
    """DuckDB, the in-process analytics database (``pip install 'py-cheema-api[duckdb]'``).

    ``path`` is a file or ``":memory:"`` (one shared in-memory database). Placeholders are ``?``
    or ``$name``. Statements commit as they run; ``transaction()`` groups them.
    """

    kind = "duckdb"

    def __init__(self, path: str = ":memory:", *, read_only: bool = False, config: Optional[Mapping[str, Any]] = None, name: str = "main", pool_size: int = 4, acquire_timeout: float = 10.0, slow_query_ms: Optional[float] = None):
        memory = path == ":memory:"
        super().__init__(name=name, pool_size=1 if memory else pool_size, min_size=1, acquire_timeout=acquire_timeout, autocommits=True, begin="BEGIN TRANSACTION", slow_query_ms=slow_query_ms)
        self.path = path
        self.read_only = read_only
        self.config = dict(config or {})

    def _connect_raw(self) -> Any:
        duckdb = _need("duckdb", "duckdb", "DuckDBDatabase")
        return duckdb.connect(database=self.path, read_only=self.read_only, config=self.config)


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
