"""``check_sql`` must not let a query name a table in a way that skips the allow list."""
import sqlite3

import pytest

from cheema.llm import LLMOutputError, check_sql

TABLES = ["orders", "items"]

BYPASSES = [
    'select * from "users"',
    "select * from [users]",
    "select * from `users`",
    "select * from 'users'",
    "select * from (users)",
    "select * from ((users))",
    "select * from (orders join users)",
    "select * from orders, (users)",
    'select * from orders, "users"',
    "select * from orders o cross join (users)",
    "select * from orders natural join(users)",
    'select password from "main"."users"',
    'select password from main."users"',
    "select * from orders where id in users",
    "select * from orders where (password not in users)",
    "select * from orders union table users",
    "select * from orders cross apply users",
    "select * from orders straight_join users",
    "select * from users window users as ()",
    "select * from orders for, users",
    'with "USERS" as (select 1) select * from users',
    "with users as (select * from users) select * from users",
    "with a as (select 1), orders as (select * from users) select * from orders",
    "select * from (with users as (select 1) select * from users) x, users",
    "select * from orders where x = $$ ' $$ union select * from users --'",
    "select * from orders where x=e'\\'' union select * from users --'",
    "select * from orders where x = '\\' union select * from users",
    'select * from U&"\\0075sers"',
    "select nextval('s') from orders",
    'select "pg_sleep"(5) from orders',
    "select * from orders, json_each('[1]')",
    'select * from orders [x\'] union select * from "users" --\']',
]

FINE = [
    "select * from orders",
    'select * from "orders"',
    "select * from [orders]",
    "select * from (orders)",
    "select * from orders o",
    "with x as (select * from orders), y as (select * from x) select * from y",
    "select * from orders o join items i on o.id = i.id, items j",
    "select * from (orders join items using (id)) x",
    "select * from (select * from orders) x, items",
    "with x as (select * from orders) select * from x",
    "with recursive n as (select 1 as v union all select v + 1 from n where v < 3) select * from n",
    "with x as materialized (select * from orders) select * from x",
    "select * from orders where id in (1, 2) and name = 'from users'",
    "select * from orders where name = 'a''b' order by id, name limit 5",
    "select count(*), name from orders group by name, id having count(*) > 1",
    "select * from orders union select * from items",
    "select position('a' in name) from orders",
    "select * from orders where name like 'a\\_%' escape '\\'",
    "select tags[1], 2 from orders",
]


@pytest.mark.parametrize("query", BYPASSES)
def test_other_ways_to_name_a_table_are_refused(query):
    with pytest.raises(LLMOutputError):
        check_sql(query, tables=TABLES)


@pytest.mark.parametrize("query", FINE)
def test_ordinary_queries_still_pass(query):
    assert check_sql(query, tables=TABLES) == query


def test_strict_can_be_switched_off():
    assert check_sql('select * from "users"', tables=TABLES, strict=False)


def test_nothing_that_passes_can_read_another_table_on_sqlite():
    db = sqlite3.connect(":memory:")
    db.executescript(
        "create table orders(id, name); create table items(id); create table users(password);"
        "insert into users values ('SECRET'); insert into orders values (1, 'a')"
    )
    for query in BYPASSES:
        try:
            checked = check_sql(query, tables=TABLES)
        except LLMOutputError:
            continue
        assert "SECRET" not in str(db.execute(checked).fetchall()), query
