"""Shared pytest fixtures for Milestone 1 foundation tests."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from harvestshield.db.schema import initialize_database
from harvestshield.domain.crop_registry import CropRegistry


@pytest.fixture()
def db_conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """Fresh SQLite database initialized with all 9 tables and FK enforcement."""
    db_file = tmp_path / "test_harvestshield.db"
    conn = initialize_database(db_file)
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture()
def seeded_conn(db_conn: sqlite3.Connection) -> sqlite3.Connection:
    """Database pre-seeded with Milestone 1 illustrative crop profiles and parameters."""
    CropRegistry.seed_defaults(db_conn)
    return db_conn
