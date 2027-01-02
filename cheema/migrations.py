"""Versioned SQL migrations.

Put numbered files in a folder::

    migrations/
        V001__create_users.sql
        V002__add_email_index.sql
        V003__backfill_names.py     # async def up(conn) / async def down(conn)
        U002__add_email_index.sql   # optional undo for V002

Each ``V`` file runs once, in order, inside a transaction, and is recorded in a
``schema_migrations`` table with a checksum. A ``.sql`` file may also hold its undo after a
``-- cheema:down`` line. ``-- cheema:no-transaction`` on the first lines runs it without a
transaction (for ``CREATE INDEX CONCURRENTLY`` and the like).

Works with ``SQLiteDatabase``, ``PostgresDatabase`` and the DB-API databases. Standard library only.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import inspect
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional, Union

from .logs import log_event

__all__ = ["Migration", "MigrationError", "Migrations", "split_statements"]

_FILE = re.compile(r"^(?P<kind>[VU])(?P<version>\d+)__(?P<name>[A-Za-z0-9_]+)\.(?P<ext>sql|py)$")
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")
_DOWN = re.compile(r"(?im)^\s*--\s*cheema:down\s*$")
_NO_TX = re.compile(r"(?im)^\s*--\s*cheema:no-transaction\s*$")
_DOLLAR = re.compile(r"\$(?:[^\W\d]\w*)?\$")
_TRIGGER = re.compile(r"(?i)^\s*CREATE\s+(?:TEMP\s+|TEMPORARY\s+)?TRIGGER\b.*(?<!\.)\bBEGIN\b(?!\s*=)", re.S)  # not a column named "begin"
# A fixed key so every app process using pg_advisory_lock agrees on the lock.
_LOCK_NAME = "cheema_migrations"
_PG_LOCK_KEY = 7253810441


class MigrationError(RuntimeError):
    """A migration failed, or the files and the database disagree."""


def split_statements(sql: str, kind: str = "") -> list[str]:
    """Split a script on ``;``, leaving alone quotes, comments and ``$tag$ ... $tag$`` bodies.

    The body of a SQLite or MySQL trigger (``BEGIN ...; END``) stays whole too. ``kind`` is the
    database's (``"mysql"``, ``"sqlite"``...): MySQL has backslashes in strings, ``#`` comments and
    ``/*! ... */`` comments that it runs.
    """
    mysql = kind == "mysql"
    out: list[str] = []
    buf: list[str] = []
    code: list[str] = []  # the statement without its comments and quoted text
    i, n = 0, len(sql)

    def end_statement() -> None:
        if "".join(code).strip():
            out.append("".join(buf).strip())
        buf.clear()
        code.clear()

    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        end = 0  # where a comment ends
        if (ch == "-" and nxt == "-") or (mysql and ch == "#"):
            end = sql.find("\n", i)
            end = n if end == -1 else end
        elif ch == "/" and nxt == "*":
            end = sql.find("*/", i + 2)
            end = n if end == -1 else end + 2
            if mysql and sql.startswith(("/*!", "/*M!"), i):
                code.append("!")
        elif ch in ("'", '"', "`"):
            # Postgres has backslashes in E'...' only.
            escapes = (mysql and ch != "`") or (ch == "'" and not mysql and sql[i - 1 : i] in ("E", "e") and not _word(sql[i - 2 : i - 1]))
            j = i + 1
            while j < n:
                if escapes and sql[j] == "\\":
                    j += 2
                    continue
                if sql[j] == ch:
                    if j + 1 < n and sql[j + 1] == ch:
                        j += 2
                        continue
                    break
                j += 1
            end = j + 1
            code.append("''")
        elif ch == "$" and (m := _DOLLAR.match(sql, i)) and (m.group(0) == "$$" or not _word(sql[i - 1 : i])):
            tag = m.group(0)
            end = sql.find(tag, m.end())
            end = n if end == -1 else end + len(tag)
            code.append("$")
        if end:
            buf.append(sql[i:end])
            i = end
            continue
        if ch == ";" and _is_whole("".join(code), kind):
            end_statement()
            i += 1
            continue
        buf.append(ch)
        code.append(ch)
        i += 1
    end_statement()
    return out


def _is_whole(code: str, kind: str) -> bool:
    """Whether a statement ends at this ``;``, or it belongs to the body of a trigger."""
    if kind not in ("", "sqlite", "mysql") or not _TRIGGER.match(code):
        return True
    if not kind and re.search(r"(?i)\bAS\s+BEGIN\b", code):
        return True  # SQL Server's, whose body may have no ";"
    return sqlite3.complete_statement(code + ";")


def _word(ch: str) -> bool:
    return bool(ch) and (ch.isalnum() or ch in "_$")


@dataclass
class Migration:
    """One ``V`` file, with its optional undo."""

    version: int
    name: str
    path: str
    checksum: str
    kind: str = "sql"  # "sql" or "python"
    up_sql: str = ""
    down_sql: Optional[str] = None
    undo_path: Optional[str] = None
    transactional: bool = True
    _module: Any = field(default=None, repr=False)
    undo_transactional: Optional[bool] = None  # None: as ``transactional``

    @property
    def description(self) -> str:
        return self.name.replace("_", " ")

    @property
    def reversible(self) -> bool:
        if self.kind == "python":
            return callable(getattr(self._load(), "down", None))
        return self.down_sql is not None

    @property
    def _undo_in_transaction(self) -> bool:
        # The line at the top of a V file is about the whole file, and its U file has always followed it.
        return self.transactional and self.undo_transactional is not False

    def _load(self) -> Any:
        if self._module is None:
            spec = importlib.util.spec_from_file_location(f"cheema_migration_{self.version}", self.path)
            if spec is None or spec.loader is None:  # pragma: no cover - defensive
                raise MigrationError(f"can't load {self.path}")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            if not callable(getattr(module, "up", None)):
                raise MigrationError(f"{os.path.basename(self.path)} has no up(conn) function")
            self._module = module
        return self._module

    async def run_up(self, conn: Any) -> None:
        if self.kind == "python":
            await _call(self._load().up, conn)
        else:
            for statement in split_statements(self.up_sql, _kind_of(conn)):
                await conn.execute(statement)

    async def run_down(self, conn: Any) -> None:
        if self.kind == "python":
            down = getattr(self._load(), "down", None)
            if not callable(down):
                raise MigrationError(f"V{self.version} has no down(conn) function")
            await _call(down, conn)
            return
        if self.down_sql is None:
            raise MigrationError(f"V{self.version} has no undo: add U{self.version:03d}__{self.name}.sql or a '-- cheema:down' section")
        for statement in split_statements(self.down_sql, _kind_of(conn)):
            await conn.execute(statement)


def _kind_of(conn: Any) -> str:
    return str(getattr(getattr(conn, "_db", None), "kind", "") or "")


async def _call(fn: Callable[..., Any], conn: Any) -> None:
    result = fn(conn)
    if inspect.isawaitable(result):
        await result


def _version_type(conn: Any) -> str:
    """Versions may be timestamps (``V20270101120000__...``), which need more than 32 bits."""
    driver = type(getattr(conn, "raw", None)).__module__
    if _kind_of(conn) in ("sqlite", "oracle", "") or driver.startswith(("oracledb", "cx_Oracle")):
        return "INTEGER"  # has room enough there, and Oracle has no BIGINT
    return "BIGINT"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _lower(row: dict[str, Any]) -> dict[str, Any]:
    return {str(k).lower(): v for k, v in row.items()}


class Migrations:
    """Versioned migrations for one database.

    - ``directory``: the folder of ``V<n>__<name>.sql`` / ``.py`` files.
    - ``database``: a database backend, or the name given to ``app.add_database`` (default ``"main"``).
    - ``table``: where applied versions are recorded.
    """

    def __init__(
        self,
        directory: Union[str, os.PathLike[str]] = "migrations",
        *,
        database: Any = "main",
        table: str = "schema_migrations",
    ):
        if not _IDENT.match(table):
            raise ValueError(f"invalid table name: {table!r}")
        self.directory = os.fspath(directory)
        self.database = database
        self.table = table
        self._app: Any = None
        self.last_run: Optional[dict[str, Any]] = None

    # -- files ---------------------------------------------------------------------------
    def discover(self) -> list[Migration]:
        """Every ``V`` file in version order, with its undo. Raises ``MigrationError`` on a clash."""
        if not os.path.isdir(self.directory):
            raise MigrationError(f"migrations folder not found: {self.directory}")
        found: dict[int, Migration] = {}
        undos: dict[int, str] = {}
        for entry in sorted(os.listdir(self.directory)):
            path = os.path.join(self.directory, entry)
            if not os.path.isfile(path):
                continue
            m = _FILE.match(entry)
            if not m:
                if entry.endswith((".sql", ".py")) and not entry.startswith(("_", ".")):
                    log_event("migration.ignored", level=30, file=entry, reason="name is not V<number>__<name>.sql")
                continue
            version = int(m.group("version"))
            if m.group("kind") == "U":
                if m.group("ext") != "sql":
                    raise MigrationError(f"{entry}: undo files must be .sql")
                if version in undos:
                    raise MigrationError(f"two undo files for version {version}")
                undos[version] = path
                continue
            if version in found:
                raise MigrationError(f"two migrations share version {version}: {os.path.basename(found[version].path)} and {entry}")
            with open(path, "rb") as fh:
                raw = fh.read()
            checksum = hashlib.sha256(raw).hexdigest()
            text = raw.decode("utf-8-sig")  # some editors on Windows start a file with a byte order mark
            if m.group("ext") == "py":
                found[version] = Migration(version, m.group("name"), path, checksum, kind="python", transactional=not _NO_TX.search(text))
                continue
            parts = _DOWN.split(text, maxsplit=1)
            found[version] = Migration(
                version,
                m.group("name"),
                path,
                checksum,
                up_sql=parts[0],
                down_sql=parts[1] if len(parts) > 1 else None,
                transactional=not _NO_TX.search(parts[0]),
                undo_transactional=not _NO_TX.search(parts[1]) if len(parts) > 1 else None,
            )
        for version, path in undos.items():
            if version not in found:
                raise MigrationError(f"{os.path.basename(path)} has no matching V{version} file")
            mig = found[version]
            if mig.kind == "python" or mig.down_sql is not None:
                raise MigrationError(f"V{version} has its undo both in the file and in {os.path.basename(path)}")
            with open(path, encoding="utf-8-sig") as fh:
                mig.down_sql = fh.read()
            mig.undo_transactional = not _NO_TX.search(mig.down_sql)
            mig.undo_path = path
        return [found[v] for v in sorted(found)]

    # -- database ------------------------------------------------------------------------
    def bind(self, app: Any) -> "Migrations":
        self._app = app
        return self

    def _backend(self) -> Any:
        db = self.database
        if isinstance(db, str):
            app = self._app
            if app is None or db not in getattr(app, "databases", {}):
                raise MigrationError(f"no database named {db!r}: call app.add_database() first, or pass the database itself")
            db = app.databases[db]
        kind = getattr(db, "kind", "")
        if kind in ("redis", "mongodb") or kind.startswith(("dynamodb", "cosmos", "firestore")):
            raise MigrationError(f"migrations need a SQL database, not {kind}")
        return db

    async def _ensure_table(self, conn: Any) -> None:
        try:
            await conn.fetch_all(f"SELECT version FROM {self.table} WHERE 1 = 0")
            return
        except Exception:
            pass
        await conn.execute(
            f"CREATE TABLE {self.table} ("
            f"version {_version_type(conn)} NOT NULL PRIMARY KEY, "
            "name VARCHAR(200) NOT NULL, "
            "checksum VARCHAR(64) NOT NULL, "
            "applied_at VARCHAR(40) NOT NULL, "
            "duration_ms INTEGER NOT NULL)"
        )

    async def _applied(self, conn: Any) -> dict[int, dict[str, Any]]:
        rows = await conn.fetch_all(f"SELECT version, name, checksum, applied_at, duration_ms FROM {self.table} ORDER BY version")
        return {int(r["version"]): r for r in map(_lower, rows)}

    async def _record(self, conn: Any, mig: Migration, duration_ms: int) -> None:
        await conn.execute(
            f"INSERT INTO {self.table} (version, name, checksum, applied_at, duration_ms) "
            f"VALUES ({int(mig.version)}, '{mig.name}', '{mig.checksum}', '{_now()}', {int(duration_ms)})"
        )

    async def _forget(self, conn: Any, version: int) -> None:
        await conn.execute(f"DELETE FROM {self.table} WHERE version = {int(version)}")

    async def _with_connection(self, fn: Callable[[Any], Any]) -> Any:
        db = self._backend()
        opened = False
        if not getattr(db, "connected", True):
            await db.connect()
            opened = True
        try:
            async with db.acquire() as conn:
                unlock = await _lock(db, conn)
                try:
                    await self._ensure_table(conn)
                    return await fn(conn)
                finally:
                    await unlock()
        finally:
            if opened:
                await db.close()

    # -- commands ------------------------------------------------------------------------
    async def status(self) -> list[dict[str, Any]]:
        """Each migration with its state: ``applied``, ``pending``, ``changed`` (the file was edited
        after it ran) or ``missing`` (recorded but its file is gone)."""
        files = {m.version: m for m in self.discover()}

        async def run(conn: Any) -> list[dict[str, Any]]:
            applied = await self._applied(conn)
            out = []
            for version in sorted(set(files) | set(applied)):
                mig, row = files.get(version), applied.get(version)
                if row is None:
                    state = "pending"
                elif mig is None:
                    state = "missing"
                elif row["checksum"] != mig.checksum:
                    state = "changed"
                else:
                    state = "applied"
                out.append(
                    {
                        "version": version,
                        "name": mig.name if mig is not None else (row or {}).get("name", ""),
                        "state": state,
                        "applied_at": row["applied_at"] if row else None,
                        "duration_ms": row["duration_ms"] if row else None,
                        "reversible": mig.reversible if mig else False,
                    }
                )
            return out

        return await self._with_connection(run)

    async def validate(self) -> None:
        """Raise ``MigrationError`` when an applied file changed or went missing."""
        problems = [f"V{r['version']} {r['name']} is {r['state']}" for r in await self.status() if r["state"] in ("changed", "missing")]
        if problems:
            raise MigrationError("migrations don't match the database: " + "; ".join(problems) + " (run repair() once you're sure the database is right)")

    async def migrate(self, to: Optional[int] = None) -> list[int]:
        """Apply pending migrations up to ``to`` (all by default). Returns the versions applied."""
        files = self.discover()

        async def run(conn: Any) -> list[int]:
            applied = await self._applied(conn)
            by_version = {m.version: m for m in files}
            problems = [f"V{v} changed" for v, row in applied.items() if v in by_version and row["checksum"] != by_version[v].checksum]
            if problems:
                raise MigrationError("applied migrations were edited: " + ", ".join(problems) + "; run validate() for details")
            done: list[int] = []
            highest = max(applied) if applied else 0
            for mig in files:
                if mig.version in applied or (to is not None and mig.version > to):
                    continue
                if mig.version < highest:
                    log_event("migration.out_of_order", level=30, version=mig.version, highest_applied=highest)
                started = time.perf_counter()
                try:
                    if mig.transactional:
                        async with conn.transaction():
                            if int(mig.version) in await self._applied(conn):
                                continue  # another process got there first
                            await mig.run_up(conn)
                            await self._record(conn, mig, round((time.perf_counter() - started) * 1000))
                    else:
                        await mig.run_up(conn)
                        await self._record(conn, mig, round((time.perf_counter() - started) * 1000))
                except MigrationError:
                    raise
                except Exception as exc:
                    log_event("migration.failed", level=40, version=mig.version, migration=mig.name, error=f"{type(exc).__name__}: {exc}")
                    raise MigrationError(f"V{mig.version} {mig.name} failed: {exc}") from exc
                ms = round((time.perf_counter() - started) * 1000)
                log_event("migration.applied", version=mig.version, migration=mig.name, duration_ms=ms)
                done.append(mig.version)
            return done

        result = await self._with_connection(run)
        self.last_run = {"action": "migrate", "versions": result, "at": _now()}
        return result

    async def rollback(self, to: Optional[int] = None, *, steps: int = 1) -> list[int]:
        """Undo applied migrations, newest first: down to (not including) ``to``, or the last ``steps``.
        Returns the versions undone."""
        files = {m.version: m for m in self.discover()}

        async def run(conn: Any) -> list[int]:
            applied = sorted(await self._applied(conn), reverse=True)
            targets = [v for v in applied if v > to] if to is not None else applied[: max(0, steps)]
            missing = [v for v in targets if v not in files or not files[v].reversible]
            if missing:
                raise MigrationError("can't undo " + ", ".join(f"V{v}" for v in missing) + ": no undo file or down() function")
            undone: list[int] = []
            for version in targets:
                mig = files[version]
                try:
                    if mig._undo_in_transaction:
                        async with conn.transaction():
                            await mig.run_down(conn)
                            await self._forget(conn, version)
                    else:
                        await mig.run_down(conn)
                        await self._forget(conn, version)
                except MigrationError:
                    raise
                except Exception as exc:
                    log_event("migration.failed", level=40, version=version, migration=mig.name, error=f"{type(exc).__name__}: {exc}", action="rollback")
                    raise MigrationError(f"undoing V{version} {mig.name} failed: {exc}") from exc
                log_event("migration.rolled_back", version=version, migration=mig.name)
                undone.append(version)
            return undone

        result = await self._with_connection(run)
        self.last_run = {"action": "rollback", "versions": result, "at": _now()}
        return result

    async def repair(self) -> dict[str, list[int]]:
        """Make the record match the files: store new checksums for edited files and forget
        versions whose files are gone. It changes no tables of yours."""
        files = {m.version: m for m in self.discover()}

        async def run(conn: Any) -> dict[str, list[int]]:
            applied = await self._applied(conn)
            fixed, forgotten = [], []
            async with conn.transaction():
                for version, row in applied.items():
                    mig = files.get(version)
                    if mig is None:
                        await self._forget(conn, version)
                        forgotten.append(version)
                    elif row["checksum"] != mig.checksum:
                        await conn.execute(f"UPDATE {self.table} SET checksum = '{mig.checksum}' WHERE version = {int(version)}")
                        fixed.append(version)
            return {"checksums_updated": fixed, "forgotten": forgotten}

        result = await self._with_connection(run)
        log_event("migration.repaired", **result)
        return result

    async def info(self) -> dict[str, Any]:
        rows = await self.status()
        counts: dict[str, int] = {}
        for r in rows:
            counts[r["state"]] = counts.get(r["state"], 0) + 1
        current = max((r["version"] for r in rows if r["state"] in ("applied", "changed")), default=None)
        return {
            "database": self.database if isinstance(self.database, str) else getattr(self.database, "name", "main"),
            "table": self.table,
            "current_version": current,
            "counts": counts,
            "migrations": rows,
            "last_run": self.last_run,
        }


async def _lock(db: Any, conn: Any) -> Callable[[], Any]:
    """Hold a lock that every process migrating the same database agrees on, so workers that
    run migrations at startup take turns. Returns the function that gives it back."""
    kind = getattr(db, "kind", "")
    if kind == "postgres":
        # Asking again and again, rather than waiting in pg_advisory_lock(): a statement that waits has a
        # snapshot, which CREATE INDEX CONCURRENTLY in the migration we wait for would in turn wait for.
        await _ask_for_lock(conn, f"SELECT pg_try_advisory_lock({_PG_LOCK_KEY}) AS got", lambda got: got)
        return lambda: conn.execute(f"SELECT pg_advisory_unlock({_PG_LOCK_KEY})")
    if kind == "mysql":
        await _ask_for_lock(conn, f"SELECT GET_LOCK('{_LOCK_NAME}', 0) AS got", lambda got: got == 1, limit=600.0)
        return lambda: conn.fetch_one(f"SELECT RELEASE_LOCK('{_LOCK_NAME}')")
    if kind == "sqlserver":
        ask = f"SET NOCOUNT ON; DECLARE @got int; EXEC @got = sp_getapplock @Resource = '{_LOCK_NAME}', @LockMode = 'Exclusive', @LockOwner = 'Session', @LockTimeout = 0; SELECT @got AS got"
        await _ask_for_lock(conn, ask, lambda got: got is not None and got >= 0, limit=600.0)
        return lambda: conn.execute(f"EXEC sp_releaseapplock @Resource = '{_LOCK_NAME}', @LockOwner = 'Session'")
    path = str(getattr(db, "path", "") or "") if kind == "sqlite" else ""
    if path and not getattr(db, "memory", False) and path != ":memory:" and not path.startswith("file::memory:"):
        handle = await asyncio.to_thread(_file_lock, path + ".migrate.lock")

        async def release() -> None:
            await asyncio.to_thread(_file_unlock, handle)

        return release

    async def nothing() -> None:
        return None

    return nothing


async def _ask_for_lock(conn: Any, sql: str, granted: Callable[[Any], Any], *, limit: Optional[float] = None) -> None:
    deadline = None if limit is None else time.monotonic() + limit
    pause = 0.05
    while True:
        row = await conn.fetch_one(sql)
        if row and granted(next(iter(row.values()))):
            return
        if deadline is not None and time.monotonic() >= deadline:
            raise MigrationError(f"another process has held the migration lock for {limit:.0f} seconds; nothing was migrated")
        await asyncio.sleep(pause)
        pause = min(pause * 1.5, 1.0)


def _file_lock(path: str) -> Any:
    handle = open(path, "a+b")  # noqa: SIM115 - kept open while the lock is held
    try:
        if sys.platform == "win32":  # pragma: no cover - Windows
            import msvcrt

            handle.seek(0)
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    continue
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    except BaseException:
        handle.close()
        raise
    return handle


def _file_unlock(handle: Any) -> None:
    try:
        if sys.platform == "win32":  # pragma: no cover - Windows
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()
