"""Authentication service: login throttling, opaque sessions, and deactivation."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from argon2 import PasswordHasher

from harvestshield.auth.models import (
    AuthenticatedSession,
    AuthenticationResult,
    PasswordResetTokenResult,
    SessionValidationResult,
    User,
)
from harvestshield.auth.passwords import (
    DEFAULT_MIN_PASSWORD_LENGTH,
    hash_password,
    needs_rehash,
    verify_password,
)
from harvestshield.db.connection import execute_backend_sql

GENERIC_LOGIN_ERROR = "Invalid username or password."


@dataclass(frozen=True, slots=True)
class AuthServiceConfig:
    """Configurable lockout, session TTL, and password policy settings."""

    max_failed_attempts: int = 5
    lockout_minutes: int = 15
    session_ttl_hours: int = 12
    idle_timeout_minutes: int = 120
    last_active_debounce_seconds: int = 60
    password_reset_ttl_minutes: int = 30
    min_password_length: int = DEFAULT_MIN_PASSWORD_LENGTH


def hash_token(raw_token: str) -> str:
    """Return the SHA-256 hex digest of an opaque session or reset token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _utc_now(now_utc: datetime | None = None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(timezone.utc)


def _parse_dt(raw: object) -> datetime | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _row_to_user(row: Any) -> User:
    return User(
        user_id=str(row["user_id"]),
        username=str(row["username"]),
        display_name=str(row["display_name"]),
        is_active=bool(int(row["is_active"])),
        is_admin=bool(int(row["is_admin"])),
        failed_login_attempts=int(row["failed_login_attempts"]),
        locked_until=_parse_dt(row["locked_until"]),
        deactivated_at=_parse_dt(row["deactivated_at"]),
        last_login_at=_parse_dt(row["last_login_at"]),
        created_at=_parse_dt(row["created_at"]) or datetime.now(timezone.utc),
    )


def _record_auth_event(
    conn: Any,
    *,
    user_id: str | None,
    username_attempted: str,
    event_type: str,
    created_at: datetime,
) -> None:
    execute_backend_sql(
        conn,
        sqlite_sql="""
        INSERT INTO auth_events (user_id, username_attempted, event_type, created_at)
        VALUES (?, ?, ?, ?)
        """,
        postgres_sql="""
        INSERT INTO auth_events (user_id, username_attempted, event_type, created_at)
        VALUES (%s, %s, %s, %s)
        """,
        params=(user_id, username_attempted, event_type, created_at.isoformat()),
    )


def get_user_by_username(conn: Any, username: str) -> User | None:
    """Look up a user by normalized username without returning password hashes."""
    clean = username.strip().lower()
    if not clean:
        return None
    row = execute_backend_sql(
        conn,
        sqlite_sql="""
        SELECT user_id, username, display_name, is_active, is_admin,
               failed_login_attempts, locked_until, deactivated_at,
               last_login_at, created_at
        FROM users
        WHERE username = ?
        """,
        postgres_sql="""
        SELECT user_id, username, display_name, is_active, is_admin,
               failed_login_attempts, locked_until, deactivated_at,
               last_login_at, created_at
        FROM users
        WHERE username = %s
        """,
        params=(clean,),
    ).fetchone()
    return _row_to_user(row) if row is not None else None


def get_user_by_id(conn: Any, user_id: str) -> User | None:
    """Look up a user by user_id without returning password hashes."""
    row = execute_backend_sql(
        conn,
        sqlite_sql="""
        SELECT user_id, username, display_name, is_active, is_admin,
               failed_login_attempts, locked_until, deactivated_at,
               last_login_at, created_at
        FROM users
        WHERE user_id = ?
        """,
        postgres_sql="""
        SELECT user_id, username, display_name, is_active, is_admin,
               failed_login_attempts, locked_until, deactivated_at,
               last_login_at, created_at
        FROM users
        WHERE user_id = %s
        """,
        params=(user_id,),
    ).fetchone()
    return _row_to_user(row) if row is not None else None


def create_user(
    conn: Any,
    *,
    actor: Any = None,
    username: str,
    display_name: str,
    password: str,
    is_admin: bool = False,
    now_utc: datetime | None = None,
    hasher: PasswordHasher | None = None,
    config: AuthServiceConfig | None = None,
) -> User:
    """Create a new active user with an Argon2id password hash."""
    from harvestshield.authz.models import Permission
    from harvestshield.authz.service import record_authorization_denial, require_permission

    authorized = require_permission(actor, Permission.USER_MANAGE, conn=conn, now_utc=now_utc)
    if is_admin:
        record_authorization_denial(conn, authorized, now_utc=now_utc)
        raise PermissionError(
            "Platform administrator accounts may only be provisioned through bootstrap."
        )
    cfg = config or AuthServiceConfig()
    clean_username = username.strip().lower()
    clean_display = display_name.strip()
    if len(clean_username) < 2:
        raise ValueError("Username must be at least 2 characters.")
    if not clean_display:
        raise ValueError("Display name cannot be empty.")

    now = _utc_now(now_utc)
    user_id = str(uuid4())
    pw_hash = hash_password(password, hasher=hasher, min_length=cfg.min_password_length)

    with conn:
        execute_backend_sql(
            conn,
            sqlite_sql="""
            INSERT INTO users (
                user_id, username, display_name, password_hash,
                is_active, is_admin, failed_login_attempts, created_at
            ) VALUES (?, ?, ?, ?, 1, ?, 0, ?)
            """,
            postgres_sql="""
            INSERT INTO users (
                user_id, username, display_name, password_hash,
                is_active, is_admin, failed_login_attempts, created_at
            ) VALUES (%s, %s, %s, %s, 1, %s, 0, %s)
            """,
            params=(
                user_id,
                clean_username,
                clean_display,
                pw_hash,
                1 if is_admin else 0,
                now.isoformat(),
            ),
        )
        if not authorized.is_platform_admin and authorized.organization_id is not None:
            execute_backend_sql(
                conn,
                sqlite_sql="""
                INSERT INTO organization_memberships (
                    membership_id, organization_id, user_id, role, status, granted_by_user_id, created_at
                ) VALUES (?, ?, ?, 'viewer', 'active', ?, ?)
                ON CONFLICT (organization_id, user_id) DO NOTHING
                """,
                postgres_sql="""
                INSERT INTO organization_memberships (
                    membership_id, organization_id, user_id, role, status, granted_by_user_id, created_at
                ) VALUES (%s, %s, %s, 'viewer', 'active', %s, %s)
                ON CONFLICT (organization_id, user_id) DO NOTHING
                """,
                params=(
                    str(uuid4()),
                    authorized.organization_id,
                    user_id,
                    authorized.user_id,
                    now.isoformat(),
                ),
            )
    created = get_user_by_id(conn, user_id)
    assert created is not None
    return created


def authenticate_user(
    conn: Any,
    *,
    username: str,
    password: str,
    now_utc: datetime | None = None,
    hasher: PasswordHasher | None = None,
    config: AuthServiceConfig | None = None,
) -> AuthenticationResult:
    """Authenticate credentials, enforce lockout/throttling, and issue a session token."""
    cfg = config or AuthServiceConfig()
    now = _utc_now(now_utc)
    clean_username = username.strip().lower()
    if not clean_username or not password:
        return AuthenticationResult(
            succeeded=False,
            failure_reason="invalid_credentials",
            public_message=GENERIC_LOGIN_ERROR,
        )

    with conn:
        row = execute_backend_sql(
            conn,
            sqlite_sql="""
            SELECT user_id, username, display_name, password_hash, is_active, is_admin,
                   failed_login_attempts, locked_until, deactivated_at,
                   last_login_at, created_at
            FROM users
            WHERE username = ?
            """,
            postgres_sql="""
            SELECT user_id, username, display_name, password_hash, is_active, is_admin,
                   failed_login_attempts, locked_until, deactivated_at,
                   last_login_at, created_at
            FROM users
            WHERE username = %s
            FOR UPDATE
            """,
            params=(clean_username,),
        ).fetchone()

        if row is None:
            _record_auth_event(
                conn,
                user_id=None,
                username_attempted=clean_username,
                event_type="login_failed",
                created_at=now,
            )
            return AuthenticationResult(
                succeeded=False,
                failure_reason="invalid_credentials",
                public_message=GENERIC_LOGIN_ERROR,
            )

        user_id = str(row["user_id"])
        if not bool(int(row["is_active"])):
            _record_auth_event(
                conn,
                user_id=user_id,
                username_attempted=clean_username,
                event_type="login_failed",
                created_at=now,
            )
            return AuthenticationResult(
                succeeded=False,
                failure_reason="account_inactive",
                public_message=GENERIC_LOGIN_ERROR,
            )

        locked_until = _parse_dt(row["locked_until"])
        if locked_until is not None and locked_until > now:
            _record_auth_event(
                conn,
                user_id=user_id,
                username_attempted=clean_username,
                event_type="login_failed",
                created_at=now,
            )
            return AuthenticationResult(
                succeeded=False,
                failure_reason="account_locked",
                locked_until=locked_until,
                public_message=GENERIC_LOGIN_ERROR,
            )

        stored_hash = str(row["password_hash"])
        if not verify_password(stored_hash, password, hasher=hasher):
            # Atomic increment inside the transaction.
            execute_backend_sql(
                conn,
                sqlite_sql="""
                UPDATE users
                SET failed_login_attempts = failed_login_attempts + 1
                WHERE user_id = ?
                """,
                postgres_sql="""
                UPDATE users
                SET failed_login_attempts = failed_login_attempts + 1
                WHERE user_id = %s
                """,
                params=(user_id,),
            )
            count_row = execute_backend_sql(
                conn,
                sqlite_sql="SELECT failed_login_attempts FROM users WHERE user_id = ?",
                postgres_sql="SELECT failed_login_attempts FROM users WHERE user_id = %s",
                params=(user_id,),
            ).fetchone()
            attempts = int(count_row["failed_login_attempts"]) if count_row is not None else 1

            new_locked_until: datetime | None = None
            event_type = "login_failed"
            failure_reason = "invalid_credentials"
            if attempts >= cfg.max_failed_attempts:
                new_locked_until = now + timedelta(minutes=cfg.lockout_minutes)
                execute_backend_sql(
                    conn,
                    sqlite_sql="UPDATE users SET locked_until = ? WHERE user_id = ?",
                    postgres_sql="UPDATE users SET locked_until = %s WHERE user_id = %s",
                    params=(new_locked_until.isoformat(), user_id),
                )
                event_type = "account_locked"
                failure_reason = "account_locked"

            _record_auth_event(
                conn,
                user_id=user_id,
                username_attempted=clean_username,
                event_type=event_type,
                created_at=now,
            )
            return AuthenticationResult(
                succeeded=False,
                failure_reason=failure_reason,
                locked_until=new_locked_until,
                public_message=GENERIC_LOGIN_ERROR,
            )

        # Valid password: reset lockout/failure counter and transparently rehash if needed.
        updated_hash = (
            hash_password(password, hasher=hasher, min_length=cfg.min_password_length)
            if needs_rehash(stored_hash, hasher=hasher)
            else stored_hash
        )
        execute_backend_sql(
            conn,
            sqlite_sql="""
            UPDATE users
            SET failed_login_attempts = 0,
                locked_until = NULL,
                last_login_at = ?,
                password_hash = ?
            WHERE user_id = ?
            """,
            postgres_sql="""
            UPDATE users
            SET failed_login_attempts = 0,
                locked_until = NULL,
                last_login_at = %s,
                password_hash = %s
            WHERE user_id = %s
            """,
            params=(now.isoformat(), updated_hash, user_id),
        )

        raw_token = secrets.token_urlsafe(32)
        session_id = str(uuid4())
        expires_at = now + timedelta(hours=cfg.session_ttl_hours)
        execute_backend_sql(
            conn,
            sqlite_sql="""
            INSERT INTO user_sessions (
                session_id, user_id, token_hash, issued_at, last_active_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            postgres_sql="""
            INSERT INTO user_sessions (
                session_id, user_id, token_hash, issued_at, last_active_at, expires_at
            ) VALUES (%s, %s, %s, %s, %s, %s)
            """,
            params=(
                session_id,
                user_id,
                hash_token(raw_token),
                now.isoformat(),
                now.isoformat(),
                expires_at.isoformat(),
            ),
        )
        _record_auth_event(
            conn,
            user_id=user_id,
            username_attempted=clean_username,
            event_type="login_success",
            created_at=now,
        )

    user = get_user_by_id(conn, user_id)
    assert user is not None
    session = AuthenticatedSession(
        session_id=session_id,
        user_id=user.user_id,
        username=user.username,
        display_name=user.display_name,
        is_admin=user.is_admin,
        issued_at=now,
        last_active_at=now,
        expires_at=expires_at,
    )
    return AuthenticationResult(
        succeeded=True,
        user=user,
        session=session,
        raw_token=raw_token,
    )


def validate_session(
    conn: Any,
    raw_token: str,
    *,
    now_utc: datetime | None = None,
    config: AuthServiceConfig | None = None,
) -> SessionValidationResult:
    """Validate an opaque session token against DB expiry, idle timeout, and active status."""
    if not isinstance(raw_token, str) or not raw_token.strip():
        return SessionValidationResult(valid=False, failure_reason="missing_token")

    cfg = config or AuthServiceConfig()
    now = _utc_now(now_utc)
    token_digest = hash_token(raw_token.strip())

    with conn:
        row = execute_backend_sql(
            conn,
            sqlite_sql="""
            SELECT s.session_id, s.issued_at, s.last_active_at, s.expires_at, s.revoked_at,
                   u.user_id, u.username, u.display_name, u.is_active, u.is_admin,
                   u.failed_login_attempts, u.locked_until, u.deactivated_at,
                   u.last_login_at, u.created_at
            FROM user_sessions s
            JOIN users u ON u.user_id = s.user_id
            WHERE s.token_hash = ?
            """,
            postgres_sql="""
            SELECT s.session_id, s.issued_at, s.last_active_at, s.expires_at, s.revoked_at,
                   u.user_id, u.username, u.display_name, u.is_active, u.is_admin,
                   u.failed_login_attempts, u.locked_until, u.deactivated_at,
                   u.last_login_at, u.created_at
            FROM user_sessions s
            JOIN users u ON u.user_id = s.user_id
            WHERE s.token_hash = %s
            """,
            params=(token_digest,),
        ).fetchone()

        if row is None:
            return SessionValidationResult(valid=False, failure_reason="invalid_session")

        user = _row_to_user(row)
        if not user.is_active:
            return SessionValidationResult(valid=False, failure_reason="account_inactive")
        if row["revoked_at"] is not None:
            return SessionValidationResult(valid=False, failure_reason="session_revoked")

        expires_at = _parse_dt(row["expires_at"])
        last_active_at = _parse_dt(row["last_active_at"])
        issued_at = _parse_dt(row["issued_at"]) or now
        idle_deadline = (
            last_active_at + timedelta(minutes=cfg.idle_timeout_minutes)
            if last_active_at is not None
            else now
        )
        if expires_at is None or expires_at <= now or idle_deadline <= now:
            execute_backend_sql(
                conn,
                sqlite_sql="UPDATE user_sessions SET revoked_at = ? WHERE session_id = ? AND revoked_at IS NULL",
                postgres_sql="UPDATE user_sessions SET revoked_at = %s WHERE session_id = %s AND revoked_at IS NULL",
                params=(now.isoformat(), str(row["session_id"])),
            )
            _record_auth_event(
                conn,
                user_id=user.user_id,
                username_attempted=user.username,
                event_type="session_expired",
                created_at=now,
            )
            return SessionValidationResult(valid=False, failure_reason="session_expired")

        should_update_activity = (
            last_active_at is None
            or (now - last_active_at).total_seconds() >= float(cfg.last_active_debounce_seconds)
        )
        effective_last_active = now if should_update_activity else last_active_at
        if should_update_activity:
            execute_backend_sql(
                conn,
                sqlite_sql="UPDATE user_sessions SET last_active_at = ? WHERE session_id = ?",
                postgres_sql="UPDATE user_sessions SET last_active_at = %s WHERE session_id = %s",
                params=(now.isoformat(), str(row["session_id"])),
            )

    session = AuthenticatedSession(
        session_id=str(row["session_id"]),
        user_id=user.user_id,
        username=user.username,
        display_name=user.display_name,
        is_admin=user.is_admin,
        issued_at=issued_at,
        last_active_at=effective_last_active,
        expires_at=expires_at,
    )
    return SessionValidationResult(valid=True, session=session, user=user)


def revoke_session(
    conn: Any,
    raw_token: str,
    *,
    now_utc: datetime | None = None,
) -> bool:
    """Revoke an active session token (logout)."""
    if not isinstance(raw_token, str) or not raw_token.strip():
        return False
    now = _utc_now(now_utc)
    token_digest = hash_token(raw_token.strip())
    with conn:
        row = execute_backend_sql(
            conn,
            sqlite_sql="""
            SELECT s.session_id, s.user_id, u.username
            FROM user_sessions s
            JOIN users u ON u.user_id = s.user_id
            WHERE s.token_hash = ? AND s.revoked_at IS NULL
            """,
            postgres_sql="""
            SELECT s.session_id, s.user_id, u.username
            FROM user_sessions s
            JOIN users u ON u.user_id = s.user_id
            WHERE s.token_hash = %s AND s.revoked_at IS NULL
            """,
            params=(token_digest,),
        ).fetchone()
        if row is None:
            return False
        execute_backend_sql(
            conn,
            sqlite_sql="UPDATE user_sessions SET revoked_at = ? WHERE session_id = ?",
            postgres_sql="UPDATE user_sessions SET revoked_at = %s WHERE session_id = %s",
            params=(now.isoformat(), str(row["session_id"])),
        )
        _record_auth_event(
            conn,
            user_id=str(row["user_id"]),
            username_attempted=str(row["username"]),
            event_type="logout",
            created_at=now,
        )
    return True


def _require_target_user_org_scope(
    conn: Any,
    *,
    authorized: Any,
    user_id: str,
) -> None:
    """Enforce that non-platform admins only manage users scoped to their organization."""
    if authorized.is_platform_admin:
        return
    if authorized.organization_id is None or authorized.organization_status != "active":
        raise PermissionError("Authorization denied: active organization membership is required.")
    in_org = execute_backend_sql(
        conn,
        sqlite_sql="""
        SELECT 1 FROM organization_memberships
        WHERE organization_id = ? AND user_id = ?
        """,
        postgres_sql="""
        SELECT 1 FROM organization_memberships
        WHERE organization_id = %s AND user_id = %s
        """,
        params=(authorized.organization_id, user_id),
    ).fetchone()
    if in_org is None:
        raise PermissionError(
            "Organization administrators can only manage users within their organization."
        )
    other_org = execute_backend_sql(
        conn,
        sqlite_sql="""
        SELECT 1 FROM organization_memberships
        WHERE user_id = ? AND organization_id != ? AND status = 'active'
        """,
        postgres_sql="""
        SELECT 1 FROM organization_memberships
        WHERE user_id = %s AND organization_id != %s AND status = 'active'
        """,
        params=(user_id, authorized.organization_id),
    ).fetchone()
    if other_org is not None:
        raise PermissionError(
            "Users belonging to multiple organizations can only be managed by a platform administrator."
        )


def deactivate_user(
    conn: Any,
    user_id: str,
    *,
    actor: Any = None,
    now_utc: datetime | None = None,
) -> None:
    """Deactivate a user account and immediately revoke all active sessions."""
    from harvestshield.authz.models import Permission
    from harvestshield.authz.service import (
        _prevent_last_active_org_admin_removal,
        record_authorization_denial,
        require_permission,
    )

    authorized = require_permission(
        actor, Permission.USER_DEACTIVATE, conn=conn, now_utc=now_utc
    )
    if authorized.user_id == user_id:
        record_authorization_denial(conn, authorized, now_utc=now_utc)
        raise PermissionError("Users cannot deactivate their own account.")
    now = _utc_now(now_utc)
    try:
        with conn:
            row = execute_backend_sql(
                conn,
                sqlite_sql="SELECT username, is_admin FROM users WHERE user_id = ?",
                postgres_sql="SELECT username, is_admin FROM users WHERE user_id = %s",
                params=(user_id,),
            ).fetchone()
            if row is None:
                raise ValueError("User not found.")
            if bool(int(row["is_admin"])) and not authorized.is_platform_admin:
                raise PermissionError(
                    "Only a platform administrator can deactivate a platform administrator account."
                )
            _require_target_user_org_scope(
                conn,
                authorized=authorized,
                user_id=user_id,
            )
            admin_memberships = execute_backend_sql(
                conn,
                sqlite_sql="""
                SELECT m.organization_id
                FROM organization_memberships m
                JOIN organizations o ON o.org_id = m.organization_id
                WHERE m.user_id = ? AND m.role = 'org_admin'
                  AND m.status = 'active' AND o.status = 'active'
                """,
                postgres_sql="""
                SELECT m.organization_id
                FROM organization_memberships m
                JOIN organizations o ON o.org_id = m.organization_id
                WHERE m.user_id = %s AND m.role = 'org_admin'
                  AND m.status = 'active' AND o.status = 'active'
                """,
                params=(user_id,),
            ).fetchall()
            for membership in admin_memberships:
                _prevent_last_active_org_admin_removal(
                    conn,
                    organization_id=str(membership["organization_id"]),
                    target_user_id=user_id,
                    actor=authorized,
                    now_utc=now_utc,
                )
            execute_backend_sql(
                conn,
                sqlite_sql="""
                UPDATE users
                SET is_active = 0, deactivated_at = ?
                WHERE user_id = ?
                """,
                postgres_sql="""
                UPDATE users
                SET is_active = 0, deactivated_at = %s
                WHERE user_id = %s
                """,
                params=(now.isoformat(), user_id),
            )
            execute_backend_sql(
                conn,
                sqlite_sql="""
                UPDATE user_sessions
                SET revoked_at = ?
                WHERE user_id = ? AND revoked_at IS NULL
                """,
                postgres_sql="""
                UPDATE user_sessions
                SET revoked_at = %s
                WHERE user_id = %s AND revoked_at IS NULL
                """,
                params=(now.isoformat(), user_id),
            )
            _record_auth_event(
                conn,
                user_id=user_id,
                username_attempted=str(row["username"]),
                event_type="account_deactivated",
                created_at=now,
            )
    except PermissionError:
        record_authorization_denial(conn, authorized, now_utc=now_utc)
        raise


def activate_user(
    conn: Any,
    user_id: str,
    *,
    actor: Any = None,
    now_utc: datetime | None = None,
) -> bool:
    """Reactivate a deactivated user without restoring any prior session."""
    from harvestshield.authz.models import Permission
    from harvestshield.authz.service import record_authorization_denial, require_permission

    authorized = require_permission(actor, Permission.USER_MANAGE, conn=conn, now_utc=now_utc)
    try:
        with conn:
            row = execute_backend_sql(
                conn,
                sqlite_sql="SELECT username, is_active, is_admin FROM users WHERE user_id = ?",
                postgres_sql="SELECT username, is_active, is_admin FROM users WHERE user_id = %s",
                params=(user_id,),
            ).fetchone()
            if row is None:
                raise ValueError("User not found.")
            if bool(int(row["is_admin"])) and not authorized.is_platform_admin:
                raise PermissionError(
                    "Only a platform administrator can reactivate a platform administrator account."
                )
            _require_target_user_org_scope(
                conn,
                authorized=authorized,
                user_id=user_id,
            )
            if bool(int(row["is_active"])):
                return False
            now = _utc_now(now_utc)
            execute_backend_sql(
                conn,
                sqlite_sql="""
                UPDATE users
                SET is_active = 1, deactivated_at = NULL,
                    failed_login_attempts = 0, locked_until = NULL
                WHERE user_id = ?
                """,
                postgres_sql="""
                UPDATE users
                SET is_active = 1, deactivated_at = NULL,
                    failed_login_attempts = 0, locked_until = NULL
                WHERE user_id = %s
                """,
                params=(user_id,),
            )
    except PermissionError:
        record_authorization_denial(conn, authorized, now_utc=now_utc)
        raise
    return True


def issue_password_reset_token(
    conn: Any,
    *,
    user_id: str,
    ttl_minutes: int | None = None,
    now_utc: datetime | None = None,
    config: AuthServiceConfig | None = None,
) -> PasswordResetTokenResult:
    """Issue a single-use password reset token, storing only its SHA-256 hash."""
    cfg = config or AuthServiceConfig()
    effective_ttl = ttl_minutes if ttl_minutes is not None else cfg.password_reset_ttl_minutes
    if effective_ttl < 1:
        raise ValueError("ttl_minutes must be >= 1.")
    now = _utc_now(now_utc)
    expires_at = now + timedelta(minutes=effective_ttl)
    raw_token = secrets.token_urlsafe(32)
    reset_id = str(uuid4())

    with conn:
        row = execute_backend_sql(
            conn,
            sqlite_sql="SELECT username, is_active FROM users WHERE user_id = ?",
            postgres_sql="SELECT username, is_active FROM users WHERE user_id = %s FOR UPDATE",
            params=(user_id,),
        ).fetchone()
        if row is None or not bool(int(row["is_active"])):
            raise ValueError("Active user not found for password reset.")

        # Invalidate any previously issued unused reset tokens for this user.
        execute_backend_sql(
            conn,
            sqlite_sql="UPDATE password_reset_tokens SET used_at = ? WHERE user_id = ? AND used_at IS NULL",
            postgres_sql="UPDATE password_reset_tokens SET used_at = %s WHERE user_id = %s AND used_at IS NULL",
            params=(now.isoformat(), user_id),
        )
        execute_backend_sql(
            conn,
            sqlite_sql="""
            INSERT INTO password_reset_tokens (
                reset_id, user_id, token_hash, issued_at, expires_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            postgres_sql="""
            INSERT INTO password_reset_tokens (
                reset_id, user_id, token_hash, issued_at, expires_at
            ) VALUES (%s, %s, %s, %s, %s)
            """,
            params=(reset_id, user_id, hash_token(raw_token), now.isoformat(), expires_at.isoformat()),
        )
        _record_auth_event(
            conn,
            user_id=user_id,
            username_attempted=str(row["username"]),
            event_type="password_reset_requested",
            created_at=now,
        )

    return PasswordResetTokenResult(
        issued=True,
        reset_id=reset_id,
        raw_token=raw_token,
        expires_at=expires_at,
    )


def consume_password_reset_token(
    conn: Any,
    *,
    raw_token: str,
    new_password: str,
    now_utc: datetime | None = None,
    hasher: PasswordHasher | None = None,
    config: AuthServiceConfig | None = None,
) -> bool:
    """Atomically validate and consume a single-use password reset token."""
    if not isinstance(raw_token, str) or not raw_token.strip():
        return False

    cfg = config or AuthServiceConfig()
    now = _utc_now(now_utc)
    new_hash = hash_password(new_password, hasher=hasher, min_length=cfg.min_password_length)
    token_digest = hash_token(raw_token.strip())

    with conn:
        row = execute_backend_sql(
            conn,
            sqlite_sql="""
            SELECT pr.reset_id, pr.user_id, pr.expires_at, pr.used_at,
                   u.username, u.is_active
            FROM password_reset_tokens pr
            JOIN users u ON u.user_id = pr.user_id
            WHERE pr.token_hash = ?
            """,
            postgres_sql="""
            SELECT pr.reset_id, pr.user_id, pr.expires_at, pr.used_at,
                   u.username, u.is_active
            FROM password_reset_tokens pr
            JOIN users u ON u.user_id = pr.user_id
            WHERE pr.token_hash = %s
            FOR UPDATE OF pr
            """,
            params=(token_digest,),
        ).fetchone()
        if row is None:
            return False
        if row["used_at"] is not None:
            return False
        if not bool(int(row["is_active"])):
            return False

        expires_at = _parse_dt(row["expires_at"])
        if expires_at is None or expires_at <= now:
            execute_backend_sql(
                conn,
                sqlite_sql="UPDATE password_reset_tokens SET used_at = ? WHERE reset_id = ? AND used_at IS NULL",
                postgres_sql="UPDATE password_reset_tokens SET used_at = %s WHERE reset_id = %s AND used_at IS NULL",
                params=(now.isoformat(), str(row["reset_id"])),
            )
            return False

        cursor = execute_backend_sql(
            conn,
            sqlite_sql="UPDATE password_reset_tokens SET used_at = ? WHERE reset_id = ? AND used_at IS NULL",
            postgres_sql="UPDATE password_reset_tokens SET used_at = %s WHERE reset_id = %s AND used_at IS NULL",
            params=(now.isoformat(), str(row["reset_id"])),
        )
        if getattr(cursor, "rowcount", 0) != 1:
            return False

        user_id = str(row["user_id"])
        execute_backend_sql(
            conn,
            sqlite_sql="""
            UPDATE users
            SET password_hash = ?, failed_login_attempts = 0, locked_until = NULL
            WHERE user_id = ?
            """,
            postgres_sql="""
            UPDATE users
            SET password_hash = %s, failed_login_attempts = 0, locked_until = NULL
            WHERE user_id = %s
            """,
            params=(new_hash, user_id),
        )
        execute_backend_sql(
            conn,
            sqlite_sql="UPDATE user_sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
            postgres_sql="UPDATE user_sessions SET revoked_at = %s WHERE user_id = %s AND revoked_at IS NULL",
            params=(now.isoformat(), user_id),
        )
        _record_auth_event(
            conn,
            user_id=user_id,
            username_attempted=str(row["username"]),
            event_type="password_reset_completed",
            created_at=now,
        )
    return True
