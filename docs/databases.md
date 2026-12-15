# Databases

New in 1.1.0. py-cheema-api opens your database when the app starts, gives each request a connection, checks that the database is up and counts queries. It doesn't come with an ORM or a query builder: you write SQL, or use SQLAlchemy.

| Backend | Install | Connection you get |
|---|---|---|
| `SQLiteDatabase` | nothing (standard library) | `SQLiteConnection` |
| `PostgresDatabase` | `pip install "py-cheema-api[postgres]"` (asyncpg) | `PostgresConnection` |
| `RedisDatabase` | `pip install "py-cheema-api[redis]"` (redis-py) | the `redis.asyncio` client |
| `MongoDatabase` | `pip install "py-cheema-api[mongodb]"` (PyMongo 4.13+) | the PyMongo async database |

## Add a database

```python
from typing import Annotated

from cheema import Cheema, SQLiteConnection, SQLiteDatabase, use_database

app = Cheema()
db = app.add_database(SQLiteDatabase("app.db"))

Conn = Annotated[SQLiteConnection, use_database()]


@app.on_event("startup")
async def create_tables():
    async with db.acquire() as conn:
        await conn.executescript("CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, body TEXT)")


@app.get("/notes")
async def list_notes(conn: Conn):
    return await conn.fetch_all("SELECT id, body FROM notes ORDER BY id")
```

`add_database()` connects at startup and closes at shutdown. If something fails at startup, the databases already opened are closed again. Each request that asks for `use_database()` gets one connection from the pool, and the connection goes back when the response is done.

Several databases can sit side by side. Each has a name (`"main"` for the SQL backends, `"redis"` and `"mongodb"` for the others, or `name=`):

```python
app.add_database(PostgresDatabase("postgresql://app@db/app"))
app.add_database(RedisDatabase("redis://cache:6379/0"))

@app.get("/users/{user_id}")
async def user(user_id: int, conn=use_database(), cache=use_database("redis")):
    ...
```

`app.databases` returns them by name, so code outside a request can use `app.databases["main"].acquire()`.

## Transactions

```python
Tx = Annotated[SQLiteConnection, use_database(transaction=True)]

@app.post("/transfers")
async def transfer(conn: Tx, amount: int):
    await conn.execute("UPDATE accounts SET balance = balance - ? WHERE id = 1", (amount,))
    await conn.execute("UPDATE accounts SET balance = balance + ? WHERE id = 2", (amount,))
    return {"ok": True}
```

With `transaction=True` the work is committed when the handler returns and rolled back when it raises, `HTTPException` included. Inside a handler, `async with conn.transaction():` does the same for one block, and nested blocks use savepoints. A transaction that a request leaves open is rolled back before the connection is reused.

## Connection helpers

`SQLiteConnection` and `PostgresConnection` have the same methods. Rows come back as dicts.

| Method | Returns |
|---|---|
| `await conn.fetch_all(sql, params)` | list of rows |
| `await conn.fetch_one(sql, params)` | one row or `None` |
| `await conn.fetch_val(sql, params, default=None)` | the first column of the first row |
| `await conn.execute(sql, params)` | number of rows changed |
| `await conn.executemany(sql, rows)` | |
| `async for row in conn.iterate(sql, params)` | rows in batches, for large results |
| `async with conn.transaction():` | |
| `conn.raw` | the driver's own connection |

SQLite only: `execute_returning_id()` (the new row's id) and `executescript()`.

Placeholders are the driver's own: `?` or `:name` for SQLite, `$1`, `$2` for Postgres.

## SQLite

`SQLiteDatabase(path=":memory:", *, pool_size=5, acquire_timeout=10.0, pragmas=None, begin="BEGIN", timeout=5.0, slow_query_ms=None, on_connect=None)`

- Every call runs in a worker thread, so a slow disk never holds up other requests.
- A file database keeps a pool of `pool_size` connections in WAL mode, with foreign keys on and a 5-second busy timeout. Pass `pragmas=` to choose your own.
- `":memory:"` keeps one connection, because each connection to `:memory:` would be a separate empty database.
- `begin="BEGIN IMMEDIATE"` takes the write lock at the start of a transaction, which avoids "database is locked" errors when several requests write at once.
- Connections use autocommit outside `transaction()` blocks.

## Postgres

`PostgresDatabase(url, *, min_size=1, max_size=10, slow_query_ms=None, **pool_kwargs)` uses an asyncpg pool. Extra keyword arguments go to `asyncpg.create_pool()`, for example `command_timeout=5` or `ssl="require"`.

## Redis and MongoDB

`RedisDatabase(url="redis://localhost:6379/0", *, max_connections=None, decode_responses=True, **client_kwargs)`. The client keeps its own pool, so `use_database("redis")` hands every request the same client. The same client works for the job queue: `RedisQueueAdapter(app.databases["redis"].client)`.

`MongoDatabase(url="mongodb://localhost:27017", *, database=None, **client_kwargs)` hands out the database object: `client[database]`, or the database named in the URL.

## Health checks

```python
app.add_readiness_route("/ready")
```

The route pings every database at once and answers `200` when all are up and `503` when one is not, with the time each ping took:

```json
{"databases": {"main": {"ok": true, "latency_ms": 0.41}, "redis": {"ok": false, "latency_ms": 2000.3, "error": "timeout"}}, "status": "unavailable"}
```

Pass `extra_checks={"disk": fn}` to add your own checks, and `timeout=` to change the 2-second limit per ping. `add_database(..., readiness=False)` leaves a database out, for example one that is only used by reports. `await app.check_databases()` gives the same results in code.

## Query stats and slow queries

Each backend counts queries, errors, total and slowest time, connections handed out and requests that had to wait for a free connection. `db.info()` returns them, and `app.add_status_route()` includes them under `databases`.

```python
db = SQLiteDatabase("app.db", slow_query_ms=200)

@db.on_query
def record(database_name, statement, duration_ms, error):
    ...  # send to your metrics system
```

Queries slower than `slow_query_ms` are logged on the `cheema.db` logger with `event="db.slow_query"`. Redis and MongoDB count connections handed out, not single commands.

## SQLAlchemy

`register_sqlalchemy()` now takes async URLs. An async driver in the URL (`postgresql+asyncpg://`, `sqlite+aiosqlite://`, `mysql+asyncmy://`...) or `async_=True` creates an `AsyncEngine` and an `async_sessionmaker`, and `make_sqlalchemy_session_dependency()` then hands out `AsyncSession` objects:

```python
from cheema.integrations import make_sqlalchemy_session_dependency, register_sqlalchemy

register_sqlalchemy(app, "postgresql+asyncpg://app@db/app", pool_size=10)
Session = make_sqlalchemy_session_dependency(commit_on_exit=True)

@app.get("/users")
async def users(session=Session):
    result = await session.execute(select(User))
    return [u.name for u in result.scalars()]
```

Async sessions are created with `expire_on_commit=False`, so objects can still be read after the commit. Change it, or pass other session options, with `session_kwargs=`.

## Migrations

py-cheema-api doesn't run migrations. Use [Alembic](https://alembic.sqlalchemy.org/) with SQLAlchemy, or your own SQL files run from a startup handler.

## Your own backend

Any object with async `connect()`, `close()` and `ping()`, and an `acquire()` that returns an async context manager, can be added with `app.add_database()` (the `Database` protocol). `cheema.databases.BaseDatabase` adds the stats, hooks and slow-query log if you subclass it.
