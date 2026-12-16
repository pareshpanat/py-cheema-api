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
_DOLLAR = re.compile(r"\$[A-Za-z_]*\$")
# A fixed key so every app process using pg_advisory_lock agrees on the lock.
_LOCK_NAME = "cheema_migrations"
_PG_LOCK_KEY = 7253810441


class MigrationError(RuntimeError):
    """A migration failed, or the files and the database disagree."""


def split_statements(sql: str) -> list[str]:
    """Split a script on ``;``, leaving alone quotes, comments and ``$tag$ ... $tag$`` bodies."""
    out: list[str] = []
    buf: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if ch == "-" and nxt == "-":
            end = sql.find("\n", i)
            end = n if end == -1 else end
            buf.append(sql[i:end])
            i = end
        elif ch == "/" and nxt == "*":
            end = sql.find("*/", i + 2)
            end = n if end == -1 else end + 2
            buf.append(sql[i:end])
            i = end
        elif ch in ("'", '"', "`"):
            j = i + 1
            while j < n:
                if sql[j] == ch:
                    if j + 1 < n and sql[j + 1] == ch:
                        j += 2
                        continue
                    break
                j += 1
            buf.append(sql[i : j + 1])
            i = j + 1
        elif ch == "$" and (m := _DOLLAR.match(sql, i)):
            tag = m.group(0)
            end = sql.find(tag, m.end())
            end = n if end == -1 else end + len(tag)
            buf.append(sql[i:end])
            i = end
        elif ch == ";":
            out.append("".join(buf))
            buf = []
            i += 1
        else:
            buf.append(ch)
            i += 1
    out.append("".join(buf))
    return [s.strip() for s in out if _has_code(s)]


def _has_code(statement: str) -> bool:
    text = re.sub(r"--[^\n]*", "", statement)
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return bool(text.strip())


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

    @property
    def description(self) -> str:
        return self.name.replace("_", " ")

    @property
    def reversible(self) -> bool:
        if self.kind == "python":
            return callable(getattr(self._load(), "down", None))
        return self.down_sql is not None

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
            for statement in split_statements(self.up_sql):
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
        for statement in split_statements(self.down_sql):
            await conn.execute(statement)


async def _call(fn: Callable[..., Any], conn: Any) -> None:
    result = fn(conn)
    if inspect.isawaitable(result):
        await result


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
            text = raw.decode("utf-8")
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
            )
        for version, path in undos.items():
            if version not in found:
                raise MigrationError(f"{os.path.basename(path)} has no matching V{version} file")
            mig = found[version]
            if mig.kind == "python" or mig.down_sql is not None:
                raise MigrationError(f"V{version} has its undo both in the file and in {os.path.basename(path)}")
            with open(path, encoding="utf-8") as fh:
                mig.down_sql = fh.read()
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
            "version INTEGER NOT NULL PRIMARY KEY, "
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
                    if mig.transactional:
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
        await conn.execute(f"SELECT pg_advisory_lock({_PG_LOCK_KEY})")
        return lambda: conn.execute(f"SELECT pg_advisory_unlock({_PG_LOCK_KEY})")
    if kind == "mysql":
        await conn.fetch_one(f"SELECT GET_LOCK('{_LOCK_NAME}', 600)")
        return lambda: conn.fetch_one(f"SELECT RELEASE_LOCK('{_LOCK_NAME}')")
    if kind == "sqlserver":
        await conn.execute(f"EXEC sp_getapplock @Resource = '{_LOCK_NAME}', @LockMode = 'Exclusive', @LockOwner = 'Session', @LockTimeout = 600000")
        return lambda: conn.execute(f"EXEC sp_releaseapplock @Resource = '{_LOCK_NAME}', @LockOwner = 'Session'")
    path = str(getattr(db, "path", "") or "") if kind == "sqlite" else ""
    if path and path != ":memory:" and not path.startswith("file::memory:"):
        handle = await asyncio.to_thread(_file_lock, path + ".migrate.lock")

        async def release() -> None:
            await asyncio.to_thread(_file_unlock, handle)

        return release

    async def nothing() -> None:
        return None

    return nothing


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
