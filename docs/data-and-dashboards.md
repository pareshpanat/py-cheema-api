# Data and dashboards

New in 1.1.0. Two things data teams ask an API for: getting rows out quickly in the format the client wants, and putting a dashboard next to the API behind the same login. Everything on this page uses only the standard library, except Streamlit itself, which is the optional `[streamlit]` extra.

| You want to | Use |
|---|---|
| Stream rows as CSV or NDJSON | `CSVResponse`, `NDJSONResponse` |
| Stream rows as one JSON array | `JSONArrayResponse` |
| Let `?format=` or `Accept` pick the format | `table_response(request, rows)` |
| Return a DataFrame, Arrow table, DuckDB result or cursor | return it from the handler |
| Put a login in front of a mounted app | `app.mount(..., auth=login_required(...))` |
| Serve a Streamlit dashboard under your API | `mount_streamlit(app, "/dash", "dash.py")` |

## Streaming rows

`CSVResponse`, `NDJSONResponse` and `JSONArrayResponse` take rows from a list, a generator or an async generator and write them a batch at a time, so a million-row export never sits in memory.

```python
from cheema import Cheema, CSVResponse, NDJSONResponse

app = Cheema()


@app.get("/orders.csv")
async def orders_csv():
    async def rows():
        async for order in fetch_orders():          # your own async generator
            yield {"id": order.id, "total": order.total, "placed": order.placed_at}

    return CSVResponse(rows(), filename="orders.csv")


@app.get("/orders.ndjson")
def orders_ndjson():
    return NDJSONResponse(({"id": i} for i in range(1_000_000)))
```

- Rows can be dicts, tuples or lists, dataclasses or models.
- `columns=[...]` sets the CSV header and the column order. Without it the header comes from the first dict row, and tuple rows go out with no header. For a table (DataFrame, Arrow table, cursor, DuckDB relation) `columns` picks columns by name, in every format; if it has a name the table doesn't, the names are put over the table's columns in order. For other rows, NDJSON and JSON use `columns` only to turn tuple rows into objects: dict rows are sent whole, so leave private keys out of them yourself.
- CSV cells: `None` is empty, `True`/`False` are `true`/`false`, dates and times are ISO 8601, enums give their value, and lists or dicts are written as JSON. `header=False` and `delimiter=";"` are there when you need them. `encoders=` given to `CSVResponse` also applies to text, numbers and dates; the app's own encoders don't.
- Missing values of a DataFrame or Arrow table (NaN, NaT, `pd.NA`) are empty in CSV and `null` in JSON.
- `filename=` adds a `Content-Disposition: attachment` header so browsers save the file.
- Text cells and column names that start with `=`, `+`, `-`, `@`, a tab or a carriage return get a `'` in front, so Excel and Google Sheets show them as text instead of running them as formulas. Numbers are not escaped. This is on by default. `escape_formulas=False` turns it off, for files no spreadsheet opens whose cells must stay exactly as they are; `table_response()` takes the same setting.
- `batch_size=` (default 1,000) sets how many rows go out per chunk.
- A plain generator that you pass to a response class runs on the event loop, as in `orders_ndjson` above. That is fine for quick work; if it waits (a database, a file), use an async generator, or `yield` from the handler itself.

## Letting the client choose

`table_response(request, rows)` picks JSON, CSV or NDJSON for you:

```python
from cheema import Request, table_response


@app.get("/orders")
async def orders(req: Request):
    return table_response(req, load_orders(), filename="orders")
```

| Request | Gets |
|---|---|
| `GET /orders` | a JSON array |
| `GET /orders?format=csv` | CSV, saved as `orders.csv` |
| `GET /orders?format=ndjson` (or `jsonl`) | NDJSON |
| `Accept: text/csv` | CSV |
| `Accept: application/x-ndjson` | NDJSON |
| `?format=xml` | 400 |
| `Accept: text/html` only | 406 |

`formats=("csv", "ndjson")` limits the choice, `default="csv"` changes what a plain request gets, `format="csv"` forces one, and `query_param=None` turns the `?format=` switch off (or name another parameter).

## Returning tables

A handler can return a table as it is. Cheema spots these by their methods, so it never imports the library, and you keep whichever one you already use:

| Returned value | Read with |
|---|---|
| pandas `DataFrame` | `itertuples()` |
| polars `DataFrame` | `iter_rows()` |
| pyarrow `Table` or `RecordBatchReader` | `to_batches()` / `read_next_batch()` |
| DuckDB relation (`con.sql(...)`) | `fetchmany()` (DuckDB 1.x) or `iter_rows()` (2.x) |
| DB-API cursor (sqlite3, psycopg, PyMySQL, ...) or an async cursor | `fetchmany()` |

```python
import duckdb

con = duckdb.connect("sales.duckdb")


@app.get("/sales")
async def sales():
    return con.sql("select region, sum(amount) as total from sales group by region")
```

The response is a JSON array of objects. A client that sends `Accept: text/csv` or `Accept: application/x-ndjson` gets CSV or NDJSON instead. Returned tables don't read `?format=`, because your handler may have a `format` parameter of its own; use `table_response()` for that. Rows are read in batches of 1,000.

Two things to know:

- A sync DB-API cursor is read on the event loop, a batch at a time, so a slow fetch holds up other requests; an async driver avoids that. Return sqlite3 cursors from `async def` handlers: sync handlers run on worker threads, and sqlite3 refuses a cursor made on another thread.
- A polars `LazyFrame` isn't a table yet; return `lf.collect()`.

`is_table(data)` tells you whether Cheema will treat a value as a table, and `iter_rows(data)` iterates any of the above (or a list or async generator) in your own code.

## What Cheema can do with data

- Stream a table of any size out of an API as CSV, NDJSON or one JSON array, from a list, a generator, an async generator or a table, without holding it in memory. Memory stays flat as rows grow.
- Let the client pick the format with `?format=` or `Accept`, and write spreadsheet-safe CSV (formula escaping on by default).
- Accept the result of pandas, polars, pyarrow, DuckDB or a DB-API cursor straight from a handler, without importing any of them, so a service that only passes data through installs none of them.
- Put a login-protected dashboard (Streamlit, or any mounted ASGI app) next to the API under one session.
- Run on the standard library alone: about 1.2 MB installed, no required dependencies.

Cheema moves and serves rows. It does not filter, group, join or compute on them, and it has no DataFrame or array type. Keep pandas, polars or DuckDB for that work, and let Cheema stream what they return.

### Streaming export compared with pandas

Exporting 1,000,000 rows of four columns (int, string, float, bool) from a Python generator, Python 3.13, the middle of five sets of runs on one shared VM, written to a null sink. Reproduce with `python benchmarks/bench_data_export.py`.

| | Cheema | pandas 3.1 (build DataFrame, then write) |
|---|---:|---:|
| CSV | 4.4 s | 3.4 s |
| NDJSON | 9.2 s | 2.7 s |
| Peak memory | 34 MB | 810 MB |
| Installed size | about 1.2 MB, no dependencies | about 96 MB for pandas and numpy |

- Memory is the difference: Cheema's peak stayed at about 34 MB however many rows it wrote, while pandas needs the whole table in memory first.
- pandas is faster at CSV, by about 1.2x to 1.5x between runs. It is about 3.4x faster at NDJSON, and faster whenever the data is already in a DataFrame.
- Cheema's CSV uses `\r\n` line endings, so the same rows are about 3% larger than pandas's output.
- This measures export only, on one machine and schema. It is not a comparison of compute.

## A login gate for mounted apps

ASGI middleware added with `app.use_asgi()` runs in front of mounted apps. Middleware added with `app.use()` and route dependencies cover only the app's own HTTP routes. `mount(..., auth=...)` fills that gap: the gate runs before every HTTP request and WebSocket connection reaches the mounted app.

```python
from cheema import Cheema, Request, SessionMiddleware, login_required

app = Cheema()
app.use_asgi(SessionMiddleware(secret_key=SECRET))


@app.post("/login")
async def login(req: Request):
    ...                                   # check the password
    req.set_session_value("user", {"name": "ann", "role": "analyst"})
    return {"ok": True}


app.mount("/admin", admin_app, auth=login_required(login_url="/login"))
```

`login_required(key="user", *, login_url=None, next_param="next", check=None)`:

- Lets the request through when `request.session["user"]` is set, and passes that value to the mounted app as `scope["cheema.mount_auth"]`.
- Sends signed-out page requests (`GET`, `HEAD`) to `login_url`, with the page they asked for in `?next=`. `login_url` must be a path on your own site. Without it, and for every other method, the answer is 401.
- `check=lambda user: user["role"] == "admin"` adds a test; when it fails the answer is 403. It may be async.
- Refused WebSockets are closed with code 1008.

Any function works as a gate, plain or async. It gets the `Request`, may have `Depends()` or `Security()` parameters or `yield`, and:

- returns `False`, or raises `HTTPError`, to refuse (401 for `False`);
- returns a `Response`, such as a redirect, to answer itself;
- returns anything else, `None` included, to let the request through.

A built-in sign-in helper such as `jwt_auth(...)` refuses when it finds nobody. See [Gates](access-control.md#gates-auth).

`mount_host(..., auth=...)` works the same way.

`SessionMiddleware` now loads the session for WebSocket connections too, read-only, so gates and WebSocket handlers can see who is signed in (`websocket.session`).

## Streamlit dashboards

```bash
pip install "py-cheema-api[streamlit]"
```

```python
from cheema import Cheema, SessionMiddleware, login_required, mount_streamlit

app = Cheema()
app.use_asgi(SessionMiddleware(secret_key=SECRET))

mount_streamlit(app, "/dash", "dash.py", name="dash", auth=login_required(login_url="/login"))
```

`mount_streamlit(app, prefix, script, *, name=None, auth=None, **app_kwargs)` builds Streamlit's ASGI app (`st.App`, Streamlit 1.68 or newer) and mounts it:

- Streamlit's runtime starts and stops with your app's startup and shutdown, through `st.App.lifespan()`, so hooks you pass as `lifespan=` run too.
- Requests reach Streamlit with the full path and `root_path` it expects, so its pages, assets and WebSocket work under the prefix.
- `name` lets you link to it: `app.url_path_for("dash")` is `/dash/`, and `path=` adds a page.
- `auth` gates every page and the WebSocket, as above.
- Other keyword arguments (`secrets=`, `lifespan=`, `routes=`, `middleware=`) go to `st.App`. You can also pass an `st.App` you built yourself instead of a script path.

Run the whole thing as usual with `cheema run app:app` or `uvicorn app:app`. Streamlit reads `.streamlit/config.toml` next to the script, and it keeps some settings process-wide, so mount one Streamlit app per process.

The same `auth=` gate works for NiceGUI, Gradio or any other ASGI app you mount.
