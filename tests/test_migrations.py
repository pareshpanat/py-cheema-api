import asyncio
import sqlite3
import sys

import pytest

from cheema import Cheema, MigrationError, Migrations, TestClient
from cheema.cli import main as cli_main
from cheema.databases import SQLiteDatabase
from cheema.migrations import split_statements


def run(coro):
    return asyncio.run(coro)


def write(folder, name, text):
    (folder / name).write_text(text)


@pytest.fixture
def mig(tmp_path):
    d = tmp_path / "migrations"
    d.mkdir()
    write(d, "V001__create_users.sql", "CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT);\nINSERT INTO users (name) VALUES ('a;b'); -- a ; in a comment\n-- cheema:down\nDROP TABLE users;\n")
    write(d, "V002__add_email.sql", "ALTER TABLE users ADD COLUMN email TEXT;\n")
    write(d, "U002__add_email.sql", "ALTER TABLE users DROP COLUMN email;\n")
    write(d, "V003__seed.py", "async def up(conn):\n    await conn.execute(\"INSERT INTO users (name) VALUES ('py')\")\n\ndef down(conn):\n    return conn.execute(\"DELETE FROM users WHERE name = 'py'\")\n")
    write(d, "README.md", "not a migration")
    return d


def rows(path, sql):
    c = sqlite3.connect(path)
    try:
        return c.execute(sql).fetchall()
    finally:
        c.close()


def test_split_statements():
    sql = """
    INSERT INTO t VALUES ('a;b', "c;d"); -- x; y
    /* block ; comment */ CREATE FUNCTION f() RETURNS int AS $body$ SELECT 1; $body$ LANGUAGE sql;
    SELECT 'it''s;';
    ;
    -- only a comment
    """
    parts = split_statements(sql)
    assert len(parts) == 3
    assert parts[1].endswith("LANGUAGE sql") and "$body$ SELECT 1; $body$" in parts[1]
    assert parts[2] == "SELECT 'it''s;'"


def test_migrate_status_rollback(mig, tmp_path):
    db_path = tmp_path / "app.db"
    m = Migrations(mig, database=SQLiteDatabase(str(db_path)))
    assert [x.version for x in m.discover()] == [1, 2, 3]
    assert [r["state"] for r in run(m.status())] == ["pending"] * 3
    assert run(m.migrate(to=2)) == [1, 2]
    assert run(m.migrate()) == [3]
    assert run(m.migrate()) == []
    assert rows(db_path, "SELECT name FROM users ORDER BY id") == [("a;b",), ("py",)]
    assert rows(db_path, "SELECT version, name FROM schema_migrations ORDER BY version") == [(1, "create_users"), (2, "add_email"), (3, "seed")]
    status = run(m.status())
    assert [r["state"] for r in status] == ["applied"] * 3 and all(r["reversible"] for r in status)
    assert run(m.rollback()) == [3]
    assert run(m.rollback(to=0)) == [2, 1]
    assert rows(db_path, "SELECT count(*) FROM schema_migrations") == [(0,)]
    assert rows(db_path, "SELECT name FROM sqlite_master WHERE name = 'users'") == []
    info = run(m.info())
    assert info["current_version"] is None and info["counts"] == {"pending": 3}


def test_changed_missing_validate_repair(mig, tmp_path):
    m = Migrations(mig, database=SQLiteDatabase(str(tmp_path / "app.db")))
    run(m.migrate())
    run(m.validate())
    (mig / "V002__add_email.sql").write_text("ALTER TABLE users ADD COLUMN email TEXT; -- edited\n")
    (mig / "V003__seed.py").unlink()
    states = {r["version"]: r["state"] for r in run(m.status())}
    assert states == {1: "applied", 2: "changed", 3: "missing"}
    with pytest.raises(MigrationError):
        run(m.validate())
    with pytest.raises(MigrationError):
        run(m.migrate())
    assert run(m.repair()) == {"checksums_updated": [2], "forgotten": [3]}
    run(m.validate())


def test_failed_migration_rolls_back(mig, tmp_path):
    write(mig, "V004__broken.sql", "INSERT INTO users (name) VALUES ('half');\nINSERT INTO nowhere VALUES (1);\n")
    db_path = tmp_path / "app.db"
    m = Migrations(mig, database=SQLiteDatabase(str(db_path)))
    with pytest.raises(MigrationError, match="V4 broken failed"):
        run(m.migrate())
    assert rows(db_path, "SELECT max(version) FROM schema_migrations") == [(3,)]
    assert rows(db_path, "SELECT count(*) FROM users WHERE name = 'half'") == [(0,)]


def test_bad_folders(tmp_path):
    d = tmp_path / "m"
    d.mkdir()
    write(d, "V1__a.sql", "SELECT 1;")
    write(d, "V01__b.sql", "SELECT 1;")
    with pytest.raises(MigrationError, match="share version 1"):
        Migrations(d).discover()
    (d / "V01__b.sql").unlink()
    write(d, "U2__x.sql", "SELECT 1;")
    with pytest.raises(MigrationError, match="no matching V2"):
        Migrations(d).discover()
    with pytest.raises(MigrationError):
        Migrations(tmp_path / "missing").discover()
    with pytest.raises(ValueError):
        Migrations(d, table="x; DROP TABLE y")
    (d / "U2__x.sql").unlink()
    with pytest.raises(MigrationError, match="no undo"):
        m = Migrations(d, database=SQLiteDatabase(str(tmp_path / "x.db")))
        run(m.migrate())
        run(m.rollback())
    with pytest.raises(MigrationError, match="no database named"):
        run(Migrations(d, database="main").status())


def test_app_runs_migrations_at_startup_and_actuator(mig, tmp_path):
    db_path = tmp_path / "app.db"
    app = Cheema()
    app.add_database(SQLiteDatabase(str(db_path)))
    app.add_migrations(mig, run_at_startup=True)
    app.add_actuator(include=["migrations", "startup"], auth=lambda req: True)
    with TestClient(app) as client:
        body = client.get("/actuator/migrations").json()
        assert body["current_version"] == 3 and [r["state"] for r in body["migrations"]] == ["applied"] * 3
        steps = [s["step"] for s in client.get("/actuator/startup").json()["steps"]]
    assert rows(db_path, "SELECT count(*) FROM schema_migrations") == [(3,)]
    assert steps.index("migrations") == steps.index("state_resources") + 1


def test_cli_migrate(mig, tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "cli.db"
    (tmp_path / "main.py").write_text(
        "from cheema import Cheema\nfrom cheema.databases import SQLiteDatabase\n"
        f"app = Cheema()\napp.add_database(SQLiteDatabase({str(db_path)!r}))\napp.add_migrations({str(mig)!r})\n"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop("main", None)
    try:
        _cli_steps(mig, capsys)
    finally:
        sys.modules.pop("main", None)


def _cli_steps(mig, capsys):
    assert cli_main(["migrate", "status"]) == 0
    assert "pending" in capsys.readouterr().out
    assert cli_main(["migrate"]) == 0
    assert "applied 3 migration(s): V1, V2, V3" in capsys.readouterr().out
    assert cli_main(["migrate", "down", "--steps", "2"]) == 0
    assert "undid 2 migration(s): V3, V2" in capsys.readouterr().out
    assert cli_main(["migrate", "validate"]) == 0
    (mig / "V001__create_users.sql").write_text("CREATE TABLE users (id INTEGER);\n")
    assert cli_main(["migrate", "validate"]) == 1
    assert "changed" in capsys.readouterr().err
    assert cli_main(["migrate", "repair"]) == 0


# --- fixes found in the 1.1.0 release check ---------------------------------------------------


def test_workers_migrating_one_sqlite_file_take_turns(mig, tmp_path):
    import threading

    db_path = str(tmp_path / "shared.db")
    results, errors = [], []

    def worker():
        async def go():
            m = Migrations(mig, database=SQLiteDatabase(db_path))
            return await m.migrate()

        try:
            results.append(asyncio.run(go()))
        except Exception as exc:  # pragma: no cover - the failure being tested for
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert sorted(len(r) for r in results) == [0, 0, 0, 3]
    assert rows(db_path, "SELECT COUNT(*) FROM users WHERE name = 'py'") == [(1,)]


def test_server_databases_take_a_named_lock():
    from cheema.migrations import _lock

    class Conn:
        def __init__(self):
            self.sql = []

        async def execute(self, sql, params=None):
            self.sql.append(sql)

        async def fetch_one(self, sql, params=None):
            self.sql.append(sql)
            return {"x": 1}

    seen = {}
    for kind in ("postgres", "mysql", "sqlserver", "snowflake"):
        db = type("DB", (), {"kind": kind})()
        conn = Conn()

        async def go():
            release = await _lock(db, conn)
            await release()

        run(go())
        seen[kind] = conn.sql
    assert "pg_try_advisory_lock" in seen["postgres"][0] and "pg_advisory_unlock" in seen["postgres"][1]
    assert "GET_LOCK('cheema_migrations'" in seen["mysql"][0] and "RELEASE_LOCK" in seen["mysql"][1]
    assert "sp_getapplock" in seen["sqlserver"][0] and "sp_releaseapplock" in seen["sqlserver"][1]
    assert seen["snowflake"] == []
