"""Database layer: ``app.add_database()``, per-request connections, health checks and query stats."""
from .base import BaseDatabase, Database, DatabaseStats, check_database
from .cloud import CosmosDatabase, DynamoDBDatabase, FirestoreDatabase
from .dbapi import (
    BigQueryDatabase,
    DatabricksSQLDatabase,
    DBAPIConnection,
    DBAPIDatabase,
    DuckDBDatabase,
    MySQLDatabase,
    OracleDatabase,
    SnowflakeDatabase,
    SQLServerDatabase,
)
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
    "DBAPIDatabase",
    "DBAPIConnection",
    "MySQLDatabase",
    "SQLServerDatabase",
    "OracleDatabase",
    "DuckDBDatabase",
    "DatabricksSQLDatabase",
    "SnowflakeDatabase",
    "BigQueryDatabase",
    "DynamoDBDatabase",
    "CosmosDatabase",
    "FirestoreDatabase",
]
