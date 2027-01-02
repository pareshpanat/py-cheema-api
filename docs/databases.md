# Databases

New in 1.1.0. py-cheema-api opens your database when the app starts, gives each request a connection, checks that the database is up and counts queries. It doesn't come with an ORM or a query builder: you write SQL, or use SQLAlchemy.

| Backend | Install | Connection you get |
|---|---|---|
| `SQLiteDatabase` | nothing (standard library) | `SQLiteConnection` |
| `PostgresDatabase` | `pip install "py-cheema-api[postgres]"` (asyncpg) | `PostgresConnection` |
| `RedisDatabase` | `pip install "py-cheema-api[redis]"` (redis-py) | the `redis.asyncio` client |
| `MongoDatabase` | `pip install "py-cheema-api[mongodb]"` (PyMongo 4.13+) | the PyMongo async database |
| `MySQLDatabase` | `pip install "py-cheema-api[mysql]"` (PyMySQL) | `DBAPIConnection` |
| `SQLServerDatabase` | `pip install "py-cheema-api[mssql]"` (pyodbc) | `DBAPIConnection` |
| `OracleDatabase` | `pip install "py-cheema-api[oracle]"` (python-oracledb) | `DBAPIConnection` |
| `DuckDBDatabase` | `pip install "py-cheema-api[duckdb]"` | `DBAPIConnection` |
| `DatabricksSQLDatabase` | `pip install "py-cheema-api[databricks]"` (databricks-sql-connector) | `DBAPIConnection` |
| `SnowflakeDatabase` | `pip install "py-cheema-api[snowflake]"` (snowflake-connector-python) | `DBAPIConnection` |
| `BigQueryDatabase` | `pip install "py-cheema-api[bigquery]"` (google-cloud-bigquery) | `DBAPIConnection` |
| `DynamoDBDatabase` | `pip install "py-cheema-api[dynamodb]"` (aioboto3) | the async DynamoDB client |
| `CosmosDatabase` | `pip install "py-cheema-api[cosmos]"` (azure-cosmos) | the Cosmos database client |
| `FirestoreDatabase` | `pip install "py-cheema-api[firestore]"` (google-cloud-firestore) | the Firestore `AsyncClient` |
| `DBAPIDatabase` | the driver you pass it | `DBAPIConnection` |

Every driver is an optional extra, so the core still installs with no dependencies.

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

`add_database()` connects at startup and closes at shutdown. If something fails at startup, the databases already opened are closed again. Each request that asks for `use_database()` gets one connection from the pool, and it goes back when the handler returns. A streamed reply or a background task can go on using `conn`: each call then borrows a connection again. For `conn.raw` inside a stream, set `Cheema(dependency_cleanup=True)`, which keeps the connection until the reply has been sent.

Everything in one request that uses the same alias (`Conn` above) shares one connection. Each `use_database()` written out separately takes a connection of its own from the pool, with a transaction of its own, so give the pool room for it or use the alias. When every connection of a server database belongs to a request that waits for another one, one of those requests gets a 408 at once.

Several databases can sit side by side. Each has a name (`"main"` for the SQL backends and warehouses; `"redis"`, `"mongodb"`, `"dynamodb"`, `"cosmos"` and `"firestore"` for the others; or `name=`):

```python
from cheema import PostgresDatabase, RedisDatabase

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

With `transaction=True` the work is committed when the handler returns and rolled back when it raises, `HTTPException` included, or when another dependency or a parameter refuses the request. Inside a handler, `async with conn.transaction():` does the same for one block, and nested blocks use savepoints. A transaction that a request leaves open is rolled back before the connection is reused. That includes what you wrote through `conn.raw` without a commit. A request that times out is rolled back too.

## Connection helpers

`SQLiteConnection`, `PostgresConnection` and `DBAPIConnection` (MySQL, SQL Server, Oracle, DuckDB and the warehouses) have the same methods. Rows come back as dicts.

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

SQLite and the DB-API backends: `execute_returning_id()` (the driver's `lastrowid`). SQLite only: `executescript()`.

- `fetch_val(default=...)` returns the default when there is no row; on Postgres also when the value is NULL.
- Postgres takes `params=()` rather than `None`.
- `execute()` can't count the rows of `INSERT ... RETURNING` on SQLite (0) and DuckDB (-1); use `fetch_all()` for those.
- Queries run at once on one connection take turns.

Placeholders are the driver's own: `?` or `:name` for SQLite, `$1`, `$2` for Postgres, `%s` for MySQL, `?` for SQL Server and DuckDB, `:name` for Oracle and Databricks SQL, `%(name)s` for Snowflake and BigQuery.

## SQLite

`SQLiteDatabase(path=":memory:", *, pool_size=5, acquire_timeout=10.0, pragmas=None, begin="BEGIN", timeout=5.0, slow_query_ms=None, on_connect=None)`

- Every call runs in a worker thread, so a slow disk never holds up other requests.
- A file database keeps a pool of `pool_size` connections in WAL mode, with foreign keys on; `timeout=` (5 seconds) is how long a write waits for another one. Pass `pragmas=` to choose your own.
- `":memory:"` keeps one connection, because each connection to `:memory:` would be a separate empty database.
- `begin="BEGIN IMMEDIATE"` takes the write lock at the start of a transaction, which avoids "database is locked" errors when several requests write at once.
- Connections use autocommit outside `transaction()` blocks.

## Postgres

`PostgresDatabase(url, *, min_size=1, max_size=10, slow_query_ms=None, **pool_kwargs)` uses an asyncpg pool. Extra keyword arguments go to `asyncpg.create_pool()`, for example `command_timeout=5` or `ssl="require"`.

## Redis and MongoDB

`RedisDatabase(url="redis://localhost:6379/0", *, max_connections=None, decode_responses=True, **client_kwargs)`. The client keeps its own pool, so `use_database("redis")` hands every request the same client. The same client works for the job queue: `RedisQueueAdapter(app.databases["redis"].client)`.

`MongoDatabase(url="mongodb://localhost:27017", *, database=None, **client_kwargs)` hands out the database object: `client[database]`, or the database named in the URL.

## MySQL, SQL Server and Oracle

These use the drivers' standard (DB-API) interface. Calls run in worker threads, like SQLite, and connections are pooled: `min_size` open at startup, more as requests need them, up to `pool_size`. Outside `transaction()` each call is committed as it runs. A connection whose driver reports it lost (`OperationalError`, `InterfaceError`) is closed instead of going back to the pool. So is one whose call was cut off by a timeout.

```python
from cheema import MySQLDatabase, OracleDatabase, SQLServerDatabase

app.add_database(MySQLDatabase("mysql://app:secret@db:3306/shop", pool_size=10))
app.add_database(SQLServerDatabase(server="sql.example.net", database="shop", user="app", password="..."))
app.add_database(OracleDatabase("app", "secret", "db.example.com:1521/FREEPDB1"))
```

- `MySQLDatabase(url=None, *, pool_size=5, min_size=1, acquire_timeout=10.0, slow_query_ms=None, **connect_kwargs)` works with MySQL and MariaDB. Pass a URL or PyMySQL's own keyword arguments (`host`, `user`, `ssl`...). Nested `transaction()` blocks use savepoints.
  - A URL may carry `ssl_ca`, `ssl_cert`, `ssl_key`, `ssl_disabled`, `ssl_verify_cert`, `ssl_verify_identity`, `connect_timeout`, `read_timeout`, `write_timeout` and `unix_socket`. Other options are ignored with a warning, so pass `charset=` and the like as keyword arguments.
  - `iterate()` reads the whole result into memory first, because PyMySQL does. For very large results use `LIMIT` or a key range. Each running export holds its whole result, also while its client reads slowly, so put `@bulkhead` or a sign-in on large ones.
- `SQLServerDatabase(connection_string=None, *, server=None, database=None, user=None, password=None, driver="ODBC Driver 18 for SQL Server", encrypt=True, trust_server_certificate=False, ...)` works with SQL Server and Azure SQL. pyodbc needs Microsoft's ODBC driver installed on the machine. pyodbc has no `lastrowid`, so use `OUTPUT INSERTED.id` with `fetch_val()`.
- `OracleDatabase(user=None, password=None, dsn=None, ...)` uses python-oracledb in thin mode, so no Oracle client is needed. The health check runs `SELECT 1 FROM DUAL`.

## Warehouses: Databricks SQL, Snowflake, BigQuery and DuckDB

Warehouses suit reporting endpoints more than every request. Their connections open as requests need them (`min_size=0`), so starting the app doesn't wake a stopped warehouse. Set `min_size=1` to check the settings at startup, and `add_database(..., readiness=False)` if the readiness route shouldn't wake the warehouse either.

```python
import os

from cheema import DatabricksSQLDatabase
from cheema.databases import DBAPIConnection

app.add_database(DatabricksSQLDatabase(
    server_hostname="adb-1234567890.12.azuredatabricks.net",
    http_path="/sql/1.0/warehouses/abc123",
    access_token=os.environ["DATABRICKS_TOKEN"],
    catalog="main", schema="sales",
), name="warehouse", readiness=False)

Warehouse = Annotated[DBAPIConnection, use_database("warehouse")]

@app.get("/reports/sales")
async def sales(conn: Warehouse, region: str):
    return await conn.fetch_all("SELECT day, sum(amount) AS total FROM orders WHERE region = :region GROUP BY day", {"region": region})
```

- `DatabricksSQLDatabase(server_hostname, http_path, access_token=None, *, catalog=None, schema=None, pool_size=4, min_size=0, ...)`. Any other keyword argument goes to `databricks.sql.connect()`, for example `credentials_provider=` for OAuth or a service principal. Warehouses have no multi-statement transactions, so `transaction()` only groups statements.
- `SnowflakeDatabase(*, account, user, password / private_key / authenticator, warehouse, database, schema, role, ...)` passes its keyword arguments to `snowflake.connector.connect()`. `transaction()` starts a real transaction.
- `BigQueryDatabase(project=None, *, location=None, credentials=None, ...)` uses Application Default Credentials unless you pass `credentials`, and shares one `bigquery.Client` (`db.client`). Like Databricks, `transaction()` only groups statements.
- `DuckDBDatabase(path=":memory:", *, read_only=False, config=None, pool_size=4)` runs the DuckDB analytics engine inside your app, on a file, Parquet or CSV data, or in memory. Temporary tables and `SET` last until the request gives the connection back.

For large results, `async for row in conn.iterate(sql)` reads in batches instead of loading everything at once (not on MySQL, nor inside a DuckDB transaction).

## Cloud NoSQL: DynamoDB, Cosmos DB and Firestore

These hold the cloud SDK's async client, opened at startup and closed at shutdown, and `use_database()` hands it to the route so you use the SDK's own API:

```python
from cheema import DynamoDBDatabase

app.add_database(DynamoDBDatabase("eu-west-1"))

@app.get("/orders/{order_id}")
async def order(order_id: str, dynamodb=use_database("dynamodb")):
    item = await dynamodb.get_item(TableName="orders", Key={"id": {"S": order_id}})
    return item.get("Item")
```

- `DynamoDBDatabase(region_name=None, *, endpoint_url=None, resource=False, session_kwargs=None, **client_kwargs)` hands out the aioboto3 client (or the resource with `resource=True`). Credentials come from the usual AWS places. `endpoint_url="http://localhost:8000"` points at DynamoDB Local.
- `CosmosDatabase(url, credential, database, **client_kwargs)` hands out the database client; `db.get_container_client("orders")` reads and writes items. `credential` is an account key or an `azure.identity.aio` credential.
- `FirestoreDatabase(project=None, *, database=None, credentials=None, **client_kwargs)` hands out the `AsyncClient`. Set `FIRESTORE_EMULATOR_HOST` to use the emulator in tests.

## Any other DB-API driver

`DBAPIDatabase` takes any driver that follows Python's DB-API (PEP 249). Give it a function that opens a connection:

```python
import functools
import psycopg  # or any other DB-API driver

from cheema import DBAPIDatabase

app.add_database(DBAPIDatabase(functools.partial(psycopg.connect, "postgresql://app@db/app"), pool_size=10))
```

`DBAPIDatabase(connect, *, pool_size=5, min_size=1, acquire_timeout=10.0, ping_sql="SELECT 1", autocommits=False, transactions=True, savepoints=False, begin="BEGIN", slow_query_ms=None)`. Set `autocommits=True` for drivers that commit each statement themselves (then `transaction()` runs `begin` first), `transactions=False` for backends without transactions, and `savepoints=True` when nested transactions should use `SAVEPOINT`.

## Health checks

```python
app.add_readiness_route("/ready")
```

The route pings every database at once and answers `200` when all are up and `503` when one is not, with the time each ping took:

```json
{"databases": {"main": {"ok": true, "latency_ms": 0.41}, "redis": {"ok": false, "latency_ms": 2000.3, "error": "timeout"}}, "status": "unavailable"}
```

Pass `extra_checks={"disk": fn}` to add your own checks (a check is down when it returns `False`, or a dict with `"ok": False` or `"status": "DOWN"`, raises or times out), and `timeout=` to change the 2-second limit per ping. `add_database(..., readiness=False)` leaves a database out, for example one that is only used by reports. `await app.check_databases()` gives the same results in code.

## Query stats and slow queries

Each backend counts queries, errors, total and slowest time, connections handed out and requests that had to wait for a free connection. `db.info()` returns them, and `app.add_status_route()` includes them under `databases`.

```python
db = SQLiteDatabase("app.db", slow_query_ms=200)

@db.on_query
def record(database_name, statement, duration_ms, error):
    ...  # send to your metrics system
```

Queries slower than `slow_query_ms` are logged on the `cheema.db` logger with `event="db.slow_query"`. Redis, MongoDB and the cloud NoSQL backends count connections handed out, not single commands.

When no connection is free within `acquire_timeout`, the request gets a 408 and the log a `db.pool_exhausted` warning.

## SQLAlchemy

`register_sqlalchemy()` now takes async URLs. An async driver in the URL (`postgresql+asyncpg://`, `sqlite+aiosqlite://`, `mysql+asyncmy://`...) or `async_=True` creates an `AsyncEngine` and an `async_sessionmaker`, and `make_sqlalchemy_session_dependency()` then hands out `AsyncSession` objects:

```python
from sqlalchemy import select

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

See [migrations](migrations.md) for versioned SQL files that run once, in order. With SQLAlchemy you can also use [Alembic](https://alembic.sqlalchemy.org/).

## Your own backend

Any object with async `connect()`, `close()` and `ping()`, and an `acquire()` that returns an async context manager, can be added with `app.add_database()` (the `Database` protocol). `cheema.databases.BaseDatabase` adds the stats, hooks and slow-query log if you subclass it.
