"""Migrations: taking turns, long version numbers, splitting statements and undo files."""
import asyncio
import hashlib
import sqlite3

import pytest
from test_v153_database_cancel import run, server

from cheema import SQLiteDatabase
from cheema.migrations import (
    MigrationError,
    Migrations,
    _ask_for_lock,
    split_statements,
)


def write(folder, **files):
    for name, text in files.items():
        stem, ext = name.rsplit("_", 1)
        (folder / f"{stem}.{ext}").write_bytes(text.encode() if isinstance(text, str) else text)
    return str(folder)


async def drop(db, *names):
    await db.connect()
    async with db.acquire() as conn:
        for name in names:
            await conn.execute(f"DROP TABLE IF EXISTS {name}")
    await db.close()


# --- splitting ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kind, sql, count",
    [
        ("mysql", r"INSERT INTO t VALUES ('it\'s; ok'); SELECT 1", 2),
        ("mysql", r"""SELECT "a\";b"; SELECT 'c:\\'; SELECT 1""", 3),
        ("sqlite", r"SELECT 'C:\'; SELECT 1", 2),  # a backslash is an ordinary character elsewhere
        ("postgres", r"SELECT 'C:\'; SELECT 1", 2),
        ("postgres", r"SELECT E'it\'s; ok'; SELECT 1", 2),
        ("postgres", r"SELECT 1 WHERE 'a' LIKE'\'; SELECT 1", 2),
        ("mysql", "# don't; stop\nSELECT 1; SELECT 2", 2),
        ("postgres", "SELECT '{1}'::jsonb #> '{a}'; SELECT 2", 2),
        ("postgres", "DO $body1$ BEGIN PERFORM 1; END $body1$; SELECT 1", 2),
        ("postgres", "SELECT a$1$b; SELECT c$1$d", 2),
        ("postgres", "SELECT $$a;b$$; SELECT $x$a;b$x$", 2),
        ("mysql", "/*!40000 ALTER TABLE t DISABLE KEYS */; /* note */; SELECT 1", 2),
        ("postgres", "/*! note */; SELECT 1", 1),
        ("", "SELECT 'it''s;'; -- only; this\n;", 1),
    ],
)
def test_split_statements_by_database(kind, sql, count):
    parts = split_statements(sql, kind)
    assert len(parts) == count, parts


def test_triggers_stay_whole():
    trigger = "CREATE TEMP TRIGGER t AFTER INSERT ON a BEGIN UPDATE b SET x = CASE WHEN 1 THEN 2 END; DELETE FROM b; END"
    for kind in ("", "sqlite", "mysql"):
        assert split_statements(f"SELECT 1; {trigger}; SELECT 2;", kind) == ["SELECT 1", trigger, "SELECT 2"]
    # No body, or one without a ";" of its own.
    for kind, sql in (
        ("mysql", "CREATE TRIGGER t BEFORE INSERT ON a FOR EACH ROW SET NEW.x = 1 /* begin */"),
        ("postgres", "CREATE TRIGGER begin_t AFTER INSERT ON a EXECUTE FUNCTION f()"),
        ("sqlserver", "CREATE TRIGGER t ON a AFTER INSERT AS BEGIN SELECT 1 END"),
        ("", "CREATE TRIGGER t ON a AFTER INSERT AS BEGIN SELECT 1 END"),
    ):
        assert split_statements(f"{sql}; SELECT 2", kind) == [sql, "SELECT 2"]


def test_sqlite_trigger_and_byte_order_mark_migrate(tmp_path):
    raw = b"\xef\xbb\xbfCREATE TABLE a (x); CREATE TABLE b (x);\nCREATE TRIGGER t AFTER INSERT ON a BEGIN INSERT INTO b VALUES (new.x); INSERT INTO b VALUES (0); END;"
    folder = tmp_path / "m"
    folder.mkdir()
    write(folder, V1__a_sql=raw)
    path = str(tmp_path / "a.db")
    migrations = Migrations(str(folder), database=SQLiteDatabase(path))
    assert run(migrations.migrate()) == [1]
    db = sqlite3.connect(path)
    db.execute("INSERT INTO a VALUES (5)")
    assert db.execute("SELECT x FROM b").fetchall() == [(5,), (0,)]
    # The checksum is still that of the file as it is, so applied migrations don't count as edited.
    assert db.execute("SELECT checksum FROM schema_migrations").fetchone()[0] == hashlib.sha256(raw).hexdigest()
    db.close()


def test_mysql_statements_in_comments_and_quotes_run(tmp_path):
    db = server("mysql")
    sql = "# don't\nCREATE TABLE cheema_split (t VARCHAR(50)); /*!40000 INSERT INTO cheema_split VALUES ('a') */; INSERT INTO cheema_split VALUES ('it\\'s; ok');"
    run(drop(db, "cheema_split", "cheema_split_mig"))
    try:
        assert run(Migrations(write(tmp_path, V1__a_sql=sql), database=db, table="cheema_split_mig").migrate()) == [1]

        async def rows():
            await db.connect()
            async with db.acquire() as conn:
                out = await conn.fetch_all("SELECT t FROM cheema_split ORDER BY t")
            await db.close()
            return [r["t"] for r in out]

        assert run(rows()) == ["a", "it's; ok"]
    finally:
        run(drop(db, "cheema_split", "cheema_split_mig"))


# --- versions and undo -------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["sqlite", "mysql", "postgres"])
def test_timestamp_versions(kind, tmp_path):
    db = SQLiteDatabase(str(tmp_path / "a.db")) if kind == "sqlite" else server(kind)
    run(drop(db, "cheema_mig"))
    try:
        migrations = Migrations(write(tmp_path, V20270101120000__a_sql="SELECT 1"), database=db, table="cheema_mig")
        assert run(migrations.migrate()) == [20270101120000]
        assert [r["state"] for r in run(migrations.status())] == ["applied"]
    finally:
        run(drop(db, "cheema_mig"))


def test_undo_has_its_own_no_transaction_line(tmp_path):
    marker = "-- cheema:no-transaction\n"
    found = Migrations(
        write(
            tmp_path,
            V1__plain_sql="SELECT 1;\n-- cheema:down\nSELECT 2;",
            V2__undo_file_sql="SELECT 1",
            U2__undo_file_sql=marker + "SELECT 2",
            V3__undo_part_sql="SELECT 1;\n-- cheema:down\n" + marker + "SELECT 2;",
            V4__whole_file_sql=marker + "SELECT 1;\n-- cheema:down\nSELECT 2;",
            V5__up_file_sql=marker + "SELECT 1",
            U5__up_file_sql="SELECT 2",
        )
    ).discover()
    assert [(m.transactional, m._undo_in_transaction) for m in found] == [(True, True), (True, False), (True, False), (False, False), (False, False)]


# --- several processes -------------------------------------------------------------------------


def test_postgres_index_built_concurrently_while_another_process_waits(tmp_path):
    def db():
        return server("postgres", command_timeout=0.4)

    folder = write(
        tmp_path,
        V1__a_sql="CREATE TABLE cheema_index (n INT)",
        V2__b_py="import asyncio\n\nasync def up(conn):\n    await asyncio.sleep(0.5)\n",
        V3__i_sql="-- cheema:no-transaction\nCREATE INDEX CONCURRENTLY cheema_i ON cheema_index (n);",
        U3__i_sql="-- cheema:no-transaction\nDROP INDEX CONCURRENTLY cheema_i",
    )
    run(drop(db(), "cheema_index", "cheema_index_mig"))
    try:

        async def both():
            one, two = (Migrations(folder, database=db(), table="cheema_index_mig") for _ in range(2))
            return await asyncio.wait_for(asyncio.gather(one.migrate(), two.migrate()), 10)

        assert sorted(run(both())) == [[], [1, 2, 3]]
        assert run(Migrations(folder, database=db(), table="cheema_index_mig").rollback()) == [3]
    finally:
        run(drop(db(), "cheema_index", "cheema_index_mig"))


def test_no_migration_without_the_lock():
    class Conn:
        answers = [0, None, 1]

        async def fetch_one(self, sql, params=None):
            return {"got": self.answers.pop(0)}

    conn = Conn()
    run(_ask_for_lock(conn, "ask", lambda got: got == 1))
    assert conn.answers == []
    conn.answers = [0] * 100
    with pytest.raises(MigrationError, match="migration lock"):
        run(_ask_for_lock(conn, "ask", lambda got: got == 1, limit=0.1))
