"""Database connection and schema management for HarvestShield (SQLite + PostgreSQL)."""

from harvestshield.db.connection import (
    DatabaseConnection,
    DatabaseHealthStatus,
    check_database_health,
    execute_backend_sql,
    insert_returning_id_any,
    is_postgres_connection,
    open_postgres_connection,
    open_sqlite_connection,
    redact_database_url,
    sql_for_backend,
)
from harvestshield.db.schema import (
    EXPECTED_TABLES,
    get_connection,
    initialize_database,
    initialize_database_for_config,
    migrate_database,
)

__all__ = [
    "DatabaseConnection",
    "DatabaseHealthStatus",
    "EXPECTED_TABLES",
    "check_database_health",
    "execute_backend_sql",
    "get_connection",
    "initialize_database",
    "initialize_database_for_config",
    "insert_returning_id_any",
    "is_postgres_connection",
    "migrate_database",
    "open_postgres_connection",
    "open_sqlite_connection",
    "redact_database_url",
    "sql_for_backend",
]
