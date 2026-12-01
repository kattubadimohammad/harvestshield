"""SQLite database connection and schema management for HarvestShield."""

from harvestshield.db.schema import (
    EXPECTED_TABLES,
    get_connection,
    initialize_database,
    migrate_database,
)

__all__ = ["EXPECTED_TABLES", "get_connection", "initialize_database", "migrate_database"]
