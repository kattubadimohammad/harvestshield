"""Interactive CLI bootstrap for provisioning the initial HarvestShield administrator."""

from __future__ import annotations

import argparse
import getpass
import sys
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from argon2 import PasswordHasher

from harvestshield.auth.models import User
from harvestshield.auth.passwords import DEFAULT_MIN_PASSWORD_LENGTH, hash_password
from harvestshield.auth.service import _record_auth_event, get_user_by_id
from harvestshield.config import AppConfig
from harvestshield.db import initialize_database_for_config
from harvestshield.db.connection import execute_backend_sql, is_postgres_connection
from harvestshield.db.postgres_schema import POSTGRES_MIGRATION_LOCK_KEY


def bootstrap_initial_admin(
    conn: Any,
    *,
    username: str,
    display_name: str,
    password: str,
    now_utc: datetime | None = None,
    hasher: PasswordHasher | None = None,
) -> User:
    """Provision the first administrator only when the users table is empty."""
    clean_username = username.strip().lower()
    clean_display = display_name.strip()
    if len(clean_username) < 2:
        raise ValueError("Admin username must be at least 2 characters.")
    if not clean_display:
        raise ValueError("Admin display name cannot be empty.")

    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    pw_hash = hash_password(password, hasher=hasher, min_length=DEFAULT_MIN_PASSWORD_LENGTH)
    user_id = str(uuid4())

    with conn:
        if is_postgres_connection(conn):
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (POSTGRES_MIGRATION_LOCK_KEY,))
        count_row = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
        existing_count = int(count_row["cnt"]) if count_row is not None else 0
        if existing_count > 0:
            raise RuntimeError(
                "Cannot bootstrap initial administrator: users table already contains accounts."
            )
        execute_backend_sql(
            conn,
            sqlite_sql="""
            INSERT INTO users (
                user_id, username, display_name, password_hash,
                is_active, is_admin, failed_login_attempts, created_at
            ) VALUES (?, ?, ?, ?, 1, 1, 0, ?)
            """,
            postgres_sql="""
            INSERT INTO users (
                user_id, username, display_name, password_hash,
                is_active, is_admin, failed_login_attempts, created_at
            ) VALUES (%s, %s, %s, %s, 1, 1, 0, %s)
            """,
            params=(user_id, clean_username, clean_display, pw_hash, now.isoformat()),
        )
        _record_auth_event(
            conn,
            user_id=user_id,
            username_attempted=clean_username,
            event_type="admin_bootstrapped",
            created_at=now,
        )

    admin = get_user_by_id(conn, user_id)
    assert admin is not None
    return admin


def main(argv: list[str] | None = None) -> int:
    """Run interactive initial-admin provisioning without default credentials."""
    parser = argparse.ArgumentParser(
        description="Provision the initial HarvestShield administrator (empty users table only)."
    )
    parser.add_argument("--username", required=True, help="Initial administrator username")
    parser.add_argument("--display-name", required=True, help="Administrator display name")
    args = parser.parse_args(argv)

    pw1 = getpass.getpass("Initial administrator password: ")
    pw2 = getpass.getpass("Confirm administrator password: ")
    if pw1 != pw2:
        print("Error: Passwords do not match.", file=sys.stderr)
        return 1

    cfg = AppConfig.from_env()
    conn = initialize_database_for_config(cfg)
    try:
        admin = bootstrap_initial_admin(
            conn,
            username=args.username,
            display_name=args.display_name,
            password=pw1,
        )
    except Exception as exc:
        print(f"Bootstrap failed ({type(exc).__name__}): {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()

    print(f"Provisioned initial administrator '{admin.username}' (user_id={admin.user_id}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
