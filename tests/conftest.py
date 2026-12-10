"""Shared pytest fixtures for Milestone 1 foundation tests."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from harvestshield.authz import Role
from harvestshield.db.schema import initialize_database
from harvestshield.domain.crop_registry import CropRegistry


@pytest.fixture()
def db_conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """Fresh SQLite database initialized with expected tables and FK enforcement."""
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


def issue_test_session_token(
    db_path: Path,
    *,
    username: str = "test_operator",
    display_name: str = "Test Operator",
    is_admin: bool = False,
    role: Role | None = None,
) -> str:
    """Create a test user (if absent) and return a valid opaque session token."""
    from argon2 import PasswordHasher, Type
    from harvestshield.auth import authenticate_user, create_user, get_user_by_username
    from harvestshield.authz import DEFAULT_PILOT_ORG_ID, assign_organization_role
    from authz_test_utils import create_test_admin_context

    fast_hasher = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1, type=Type.ID)
    pw = "TestSessionPass#2026"
    conn = initialize_database(db_path)
    try:
        admin_context = create_test_admin_context(conn)
        user = get_user_by_username(conn, username)
        if user is None:
            create_user(
                conn,
                actor=admin_context,
                username=username,
                display_name=display_name,
                password=pw,
                is_admin=is_admin,
                hasher=fast_hasher,
            )
            user = get_user_by_username(conn, username)
        if role is not None:
            assert user is not None
            assign_organization_role(
                conn,
                actor=admin_context,
                target_user_id=user.user_id,
                organization_id=DEFAULT_PILOT_ORG_ID,
                role=role,
            )
        auth = authenticate_user(conn, username=username, password=pw, hasher=fast_hasher)
        assert auth.succeeded and auth.raw_token is not None
        return auth.raw_token
    finally:
        conn.close()


@pytest.fixture()
def auth_token_factory():
    """Return a factory creating authenticated session tokens for AppTest pages."""
    return issue_test_session_token
