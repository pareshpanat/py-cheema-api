# Versioned SQL migrations

Change the database schema in numbered steps that run once, in order, and are recorded in the
database. Works with `SQLiteDatabase`, `PostgresDatabase` and the DB-API databases (MySQL, SQL
Server, Oracle, DuckDB and the warehouses). Standard library only.

```
migrations/
    V001__create_users.sql
    V002__add_email.sql
    U002__add_email.sql        # undo for V002 (optional)
    V003__backfill_names.py
```

- `V<number>__<name>.sql` runs the SQL in it. Statements are split on `;`, leaving alone quotes,
  comments, `$tag$ ... $tag$` bodies, and the bodies of SQLite and MySQL triggers. Stored procedures
  with a `BEGIN ... END` body need a `.py` step.
- `U<number>__<name>.sql` undoes the matching `V` file. The undo can instead follow a
  `-- cheema:down` line in the `V` file itself.
- `V<number>__<name>.py` has `up(conn)` and, to be undoable, `down(conn)`, sync or async. `conn`
  is the same connection routes get, with `execute`, `fetch_all` and friends.

```sql
-- V001__create_users.sql
CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL);

-- cheema:down
DROP TABLE users;
```

## Running them

```python
from cheema import Cheema
from cheema.databases import SQLiteDatabase

app = Cheema()
app.add_database(SQLiteDatabase("app.db"))
app.add_migrations("migrations")
```

```bash
cheema migrate                 # apply everything pending
cheema migrate status          # list them: applied, pending, changed or missing
cheema migrate down            # undo the last one (--steps 3, or --to 5 to undo everything above V5)
cheema migrate validate        # fail if an applied file was edited or removed
cheema migrate repair          # accept the files as they are now
```

`cheema migrate` opens the database without starting the app. With no `add_migrations()`, pass
`--dir` and `--database`. `app.add_migrations("migrations", run_at_startup=True)` applies pending
migrations at startup instead, right after the databases open and before anything else starts.

The same commands are methods: `await app.migrations.migrate(to=3)`, `status()`, `rollback()`,
`validate()` and `repair()`.

## What's recorded

Each applied migration is a row in `schema_migrations` (change it with `table=`): version, name,
the file's SHA-256, when it ran and how long it took. A file edited after it ran shows as
`changed`, and `migrate` refuses to go on until you put it back or run `repair`.

## Transactions

Each migration runs in its own transaction with its record, so a failure leaves neither half of it
behind. Put `-- cheema:no-transaction` at the top of a file that can't run in one, such as Postgres
`CREATE INDEX CONCURRENTLY`. An undo file or `-- cheema:down` section can have its own. MySQL and
Oracle commit DDL on their own, so a failed migration there can leave earlier statements applied;
keep each file to one change.

## Several processes

Processes that migrate the same database at the same time take turns. Postgres uses an advisory
lock, MySQL `GET_LOCK`, SQL Server `sp_getapplock`, and a SQLite file a lock file beside it
(`app.db.migrate.lock`), so `cheema run --workers 4` with `run_at_startup=True` applies each
migration once. MySQL and SQL Server give up after waiting 10 minutes, and then nothing is migrated.
Other databases have no such lock: each migration only checks again inside its transaction that it
hasn't run, and the version is the table's primary key. For those, run `cheema migrate up` once in
your deploy step, before the app starts.

## Seeing them

With the actuator, `GET /actuator/migrations` lists every migration and its state, and the admin
dashboard has a Migrations tab. That endpoint needs the actuator's `auth`.
