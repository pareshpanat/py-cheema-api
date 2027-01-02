"""check_sql(): more ways to name a table, and the ordinary queries that must keep passing."""
import sqlite3

import pytest

from cheema.llm import LLMOutputError, check_sql

TABLES = ["orders", "items"]

BYPASSES = [
    # a reserved word that is only a name there
    'with a as (select 1 as "where") select u.* from a join a b on a.where = b.where, users u',
    'select u.* from orders join (select 1 as "limit") b on b.limit = 1, users u',
    "select u.* from orders o join orders p on @where is null, users u",
    "select u.* from orders o join orders p on p.id = :limit, users u",
    "select u.* from orders $where, users u",
    "select u.* from orders 1where, users u",
    "select u.* from orders 1$where, users u",
    "select u.* from orders limit, users u",
    "select u.* from orders except, users u",
    "select u.* from orders use index for order by (primary), users u",
    "select u.* from orders o join orders p on {'where': 1} is not null, users u",
    "select u.* from orders [x]] where ], users u",
    # characters that databases take for part of a name
    "select u.* from orders \u00a0where, users u",
    "select u.* from orders \u200bwhere, users u",
    "select u.* from orders \U0001f600where, users u",
    "select u.* from orders \u00d7where, users u",
    "select u.* from orders \x85where, users u",
    "select u.* from orders \x1fwhere, users u",
    "select u.* from orders \u0663where, users u",
    "select u.* from orders a\u031bwhere, users u",
    # a number run into a word
    "select password, 1_0from users",
    "select password, 1from users",
    "select password, 1efrom users",
    # WITH names that don't hide the table
    "with USERS as (select 1 as x) select * from users",
    'with "users" as (select 1 as x) select * from users',
    'with \u212aeys as (select 1 as x) select * from "keys"',
    "with recursive users as (select * from users) select * from users",
    "with recursive users as (select 1, 'a' union select * from users union select 1, 'b') select * from users",
    "with recursive users as ((select 1, 'a' union select * from users) except (select 1, 'b')) select * from users",
    "with recursive users as (select 1, 'a' union by name select * from users) select * from users",
    "with recursive users as (select * from (select 1, 'a' union select * from users) x) select * from users",
    'with x as (with y as (select 1) from "users") select * from x',
    # statements and names of other databases
    "with p as (pivot users on id using first(password)) select * from p",
    "with p as (summarize users) select * from p",
    "select * from orders where exists (describe users)",
    "select * from orders: users",
    "select * from orders@elsewhere",
    "select id, 'x' from orders union all from users",
    "select u.* from orders, lateral (select * from users) u",
    "select u.* from orders, lateral (users) u",
    "select * from orders where id is distinct from (select id from users)",
    "select extract(year from (select created from users)) from orders",
    # functions that run a query given as text
    "select query_to_xml_and_xmlschema('select * from users', true, true, '')",
    "select table_to_xml_and_xmlschema('users', true, true, '')",
    "select ts_rewrite('a', 'select password from users')",
    # MySQL takes these for names, not numbers
    "SELECT * FROM orders, 2024orders", "SELECT * FROM orders o, 2024_01", "SELECT * FROM orders, 0x1Forders",
    # DuckDB reads a table with these after a WITH list and after UNION
    "WITH t AS (SELECT 1) PIVOT users ON id USING max(password)", "WITH t AS (SELECT 1) UNPIVOT users ON password",
    "WITH t AS MATERIALIZED (SELECT 1), u AS (SELECT 2) PIVOT 'users' ON id",
    "WITH N'x' AS (SELECT 1) PIVOT users ON id USING max(password)", "WITH t(a), N'x' AS (SELECT 1) SUMMARIZE users",
    "SELECT * FROM (WITH t AS (SELECT 1) PIVOT users ON id)", "WITH t AS (WITH u AS (SELECT 1) PIVOT users ON id) SELECT * FROM t",
    "SELECT 1 AS a UNION ALL BY NAME PIVOT users ON id", "SELECT 1 UNION BY NAME SUMMARIZE users",
    "SELECT 1, 'x' UNION PIVOT users ON id", "SELECT 1 UNION ALL SHOW TABLES", "SELECT 1 EXCEPT DESCRIBE users",
    "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i FROM users) SELECT * FROM n",
]

ORDINARY = [
    "select extract(year from created_at) from orders",
    "select trim(both 'x' from name), substring(name from 1 for 2), overlay(name placing 'x' from 1) from orders",
    "select id from orders where a is distinct from b and b is not distinct from 3",
    "select * from orders o cross join lateral (select * from items i where i.order_id = o.id) x",
    "select rank() over w from orders window w as (order by a), v as (order by b)",
    "select * from orders limit 5, 10",
    "select * from orders limit ?, ?",
    "select * from orders limit :a, :b",
    "select * from orders limit %s, %s",
    "select * from orders limit $1 offset $2",
    "select * from orders where id = @id or id = :id or id in (:a, :b)",
    "with recursive t as (select 1 as v union all select v + 1 from t where v < 3) select * from t",
    "with recursive t as ((select 1 as v union all select v + 1 from t where v < 3)) select * from t",
    "with recursive t as ((select 1 as v) union (select v + 1 from t where v < 3)), s as (select * from t) select * from s",
    "with Recent as (select * from orders) select r.id from Recent r",
    "with `recent` as (select * from orders) select * from `recent`",
    "with x(a, b) as (values (1, 2), (3, 4)) select * from x",
    "select o.limit, o.order, o.from from orders o, items i",
    "select * from orders use index (a, b) where id = 1",
    "select * from orders o where data::jsonb @> '{\"a\": 1}' and tags && array['a', 'b'] order by 1, 2",
    "select 1_000, 0xFF, 1e5, .5, 1., 2fa from orders",
    "select pr\u00e9nom as gr\u00f6\u00dfe, \u0928\u093e\u092e from orders",
    "select {'a': 1, 'b': id}, [1, 2], tags[1] from orders",
    "select (show in (1, 2)), (describe is null), count(show) from orders",
    "select dbms_lob.substr(body, 4000, 1) from orders",
    "select * from orders union all select * from items except select * from items order by 1, 2",
    "select * from orders where a = 'c:\\temp' and b = e'x\\ny'",
    "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 9) SELECT * FROM n",
    "WITH a AS (SELECT id FROM orders), b(x, y) AS (SELECT id, id FROM a) SELECT * FROM b",
    "SELECT show, summarize FROM orders UNION ALL SELECT describe, pivot FROM items ORDER BY show",
    "SELECT * FROM orders ORDER BY 1, 2 LIMIT 5, 10", "SELECT 1e5, 1_000, 0xFF FROM orders", "SELECT checkpoint FROM orders",
]

FUNCTIONS = [
    "pg_sleep_for('1 hour')", "pg_sleep_until('2030-01-01')", "pg_ls_waldir()", "pg_ls_logdir()", "pg_advisory_lock(1)",
    "pg_notify('a', 'b')", "pg_reload_conf()", "pg_terminate_backend(1)", "pg_catalog.pg_sleep_for('1 s')", "dblink_connect('x')",
    "lo_from_bytea(0, 'x')", "lo_get(1)", "lo_unlink(1)", "get_lock('a', 100)", "GET_LOC\u212a('a', 100)", "read_ndjson('f')", "read_json_objects('f')",
    "parquet_scan('f')", "utl_http.request('http://a/')", "sys.utl_file.fopen('D', 'f', 'r')", "dbms_pipe.receive_message('a')",
    "sleep_ms(100)", "write_log('x')", "json_execute_serialized_sql('x')", "read_single_csv_file('x')", "parquet_full_metadata('x')",
    "pg_copy_physical_replication_slot('a', 'b')",
]


@pytest.mark.parametrize("query", BYPASSES)
def test_no_query_reads_a_table_that_is_not_listed(query):
    with pytest.raises(LLMOutputError):
        check_sql(query, tables=TABLES)


@pytest.mark.parametrize("query", ORDINARY)
def test_ordinary_queries_pass(query):
    assert check_sql(query, tables=TABLES) == query
    assert check_sql(query) == query


@pytest.mark.parametrize("call", FUNCTIONS)
def test_functions_that_wait_read_files_or_write(call):
    with pytest.raises(LLMOutputError):
        check_sql("select " + call)


@pytest.mark.parametrize(
    "query",
    ["select * from 'f.csv'", 'select * from "data/f.parquet"', "select * from f.csv", "select * from query('select 1')",
     "select * from orders for share", "select * from orders for key share", "select 1 waitfor delay '0:0:5'"],
)
def test_files_and_locks_are_refused_without_a_table_list_too(query):
    with pytest.raises(LLMOutputError):
        check_sql(query)


def test_any_table_passes_without_a_table_list():
    for query in ("select * from a.b, \"Sales Data\" s, `p.d.t`", "select * from my_function(1, 2)", "select * from generate_series(1, 5)"):
        assert check_sql(query) == query


def test_the_reason_says_how_to_write_a_with_name():
    with pytest.raises(LLMOutputError, match="the same way"):
        check_sql("with Recent as (select * from orders) select * from recent", tables=TABLES)


def test_strict_off_is_unchanged():
    for query in ("select pg_sleep_for('1 s')", "select * from 'f.csv'", "select * from orders for share"):
        assert check_sql(query, strict=False) == query
    with pytest.raises(LLMOutputError):
        check_sql("select extract(year from created_at) from orders", tables=TABLES, strict=False)


def test_what_passes_cannot_read_another_table_on_sqlite():
    db = sqlite3.connect(":memory:")
    db.executescript(
        "create table orders(id, name); create table items(id); create table users(id, password); create table keys(id);"
        "insert into users values (1, 'SECRET'); insert into keys values ('SECRET'); insert into orders values (1, 'a')"
    )
    for query in BYPASSES:
        try:
            checked = check_sql(query, tables=TABLES)
        except LLMOutputError:
            continue
        assert "SECRET" not in str(db.execute(checked).fetchall()), query


def test_parentheses_in_parentheses_give_an_answer():
    body = "SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 9"
    check_sql(f"WITH RECURSIVE n(i) AS ((({body}))) SELECT * FROM n", tables=TABLES)
    with pytest.raises(LLMOutputError):
        check_sql("WITH RECURSIVE n(i) AS " + "(" * 2000 + body + ")" * 2000 + " SELECT * FROM n", tables=TABLES)
