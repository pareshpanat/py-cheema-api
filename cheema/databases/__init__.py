"""Database layer: ``app.add_database()``, per-request connections, health checks and query stats."""
from .base import BaseDatabase, Database, DatabaseStats, check_database
from .extras import MongoDatabase, PostgresConnection, PostgresDatabase, RedisDatabase
from .sqlite import SQLiteConnection, SQLiteDatabase

__all__ = [
    "BaseDatabase",
    "Database",
    "DatabaseStats",
    "check_database",
    "SQLiteDatabase",
    "SQLiteConnection",
    "PostgresDatabase",
    "PostgresConnection",
    "RedisDatabase",
    "MongoDatabase",
]
