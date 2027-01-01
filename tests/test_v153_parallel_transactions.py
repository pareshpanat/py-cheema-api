"""Transactions that parallel tasks open on one connection."""
import asyncio
import sqlite3

from cheema import DBAPIDatabase, SQLiteDatabase


async def _in_parallel(conn, first, second):
    async def write(value, seconds):
        async with conn.transaction():
            await conn.execute("INSERT INTO a VALUES (?)", [value])
            await asyncio.sleep(seconds)

    return await asyncio.gather(write(1, first), write(2, second), return_exceptions=True)


def test_parallel_tasks_may_each_open_a_transaction_on_one_connection(tmp_path):
    db = SQLiteDatabase(str(tmp_path / "a.db"))

    async def main():
        await db.connect()
        async with db.acquire() as conn:
            await conn.execute("CREATE TABLE a (x)")
            assert await _in_parallel(conn, 0.06, 0.02) == [None, None]
            assert await conn.fetch_val("SELECT count(*) FROM a") == 2
        await db.close()

    asyncio.run(main())


def test_writes_after_parallel_transactions_are_kept(tmp_path):
    path = str(tmp_path / "a.db")
    db = DBAPIDatabase(lambda: sqlite3.connect(path, check_same_thread=False), pool_size=2)

    async def main():
        await db.connect()
        async with db.acquire() as conn:
            await conn.execute("CREATE TABLE a (x)")
            await _in_parallel(conn, 0.02, 0.06)  # the block that began first ends first
            await conn.execute("INSERT INTO a VALUES (3)")
        async with db.acquire() as conn:
            assert await conn.fetch_val("SELECT count(*) FROM a WHERE x = 3") == 1
        await db.close()

    asyncio.run(main())
