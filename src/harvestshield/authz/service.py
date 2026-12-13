"""RBAC resolution, backend permission enforcement, and membership management."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from harvestshield.auth.models import AuthenticatedSession
from harvestshield.auth.service import (
    AuthServiceConfig,
    _parse_dt,
    _record_auth_event,
)
from harvestshield.authz.models import (
    AuthorizationContext,
    OrganizationChoice,
    Permission,
    Role,
)
from harvestshield.authz.permissions import (
    ORGANIZATION_ROLES,
    has_permission,
    parse_role,
)
from harvestshield.db.connection import execute_backend_sql

DEFAULT_PILOT_ORG_ID = "pilot-default"


def _utc_now(now_utc: datetime | None = None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(timezone.utc)


def resolve_authorization_context(
    conn: Any,
    session: AuthenticatedSession | None,
    *,
    organization_id: str | None = None,
    now_utc: datetime | None = None,
) -> AuthorizationContext | None:
    """Resolve persisted identity and membership, selecting only a sole membership implicitly."""
    if session is None:
        return None

    now = _utc_now(now_utc)
    user_row = _load_valid_session_user(
        conn,
        session_id=session.session_id,
        expected_user_id=session.user_id,
        now_utc=now,
    )
    if user_row is None:
        return None

    requested_org_id = organization_id.strip() if isinstance(organization_id, str) else None
    if organization_id is not None and not requested_org_id:
        return None

    is_platform_admin = bool(int(user_row["is_admin"]))
    if is_platform_admin:
        return _build_authorization_context(
            user_row,
            session_id=session.session_id,
            organization_id=None,
        )

    if requested_org_id is None:
        choices = _list_active_organization_choices(conn, str(user_row["user_id"]))
        if len(choices) == 1:
            requested_org_id = choices[0].organization_id

    return _build_authorization_context(
        user_row,
        session_id=session.session_id,
        organization_id=requested_org_id,
        conn=conn,
    )


def _load_valid_session_user(
    conn: Any,
    *,
    session_id: str,
    expected_user_id: str,
    now_utc: datetime,
) -> Any | None:
    row = execute_backend_sql(
        conn,
        sqlite_sql="""
        SELECT u.user_id, u.username, u.is_active, u.is_admin,
               s.revoked_at, s.expires_at, s.last_active_at
        FROM user_sessions s
        JOIN users u ON u.user_id = s.user_id
        WHERE s.session_id = ?
        """,
        postgres_sql="""
        SELECT u.user_id, u.username, u.is_active, u.is_admin,
               s.revoked_at, s.expires_at, s.last_active_at
        FROM user_sessions s
        JOIN users u ON u.user_id = s.user_id
        WHERE s.session_id = %s
        """,
        params=(session_id,),
    ).fetchone()
    if (
        row is None
        or str(row["user_id"]) != expected_user_id
        or row["revoked_at"] is not None
        or not bool(int(row["is_active"]))
    ):
        return None

    try:
        expires_at = _parse_dt(row["expires_at"])
        last_active_at = _parse_dt(row["last_active_at"])
    except (TypeError, ValueError):
        return None
    if (
        expires_at is None
        or last_active_at is None
        or expires_at <= now_utc
        or last_active_at + timedelta(minutes=AuthServiceConfig().idle_timeout_minutes) <= now_utc
    ):
        return None
    return row


def _list_active_organization_choices(
    conn: Any,
    user_id: str,
) -> tuple[OrganizationChoice, ...]:
    rows = execute_backend_sql(
        conn,
        sqlite_sql="""
        SELECT o.org_id, o.name
        FROM organization_memberships m
        JOIN organizations o ON o.org_id = m.organization_id
        WHERE m.user_id = ? AND m.status = 'active' AND o.status = 'active'
        ORDER BY o.name, o.org_id
        """,
        postgres_sql="""
        SELECT o.org_id, o.name
        FROM organization_memberships m
        JOIN organizations o ON o.org_id = m.organization_id
        WHERE m.user_id = %s AND m.status = 'active' AND o.status = 'active'
        ORDER BY o.name, o.org_id
        """,
        params=(user_id,),
    ).fetchall()
    return tuple(
        OrganizationChoice(organization_id=str(row["org_id"]), name=str(row["name"]))
        for row in rows
    )


def list_active_organization_choices(
    conn: Any,
    session: AuthenticatedSession | None,
    *,
    now_utc: datetime | None = None,
) -> tuple[OrganizationChoice, ...]:
    """List active organizations available to a currently valid non-platform session."""
    if session is None:
        return ()
    user_row = _load_valid_session_user(
        conn,
        session_id=session.session_id,
        expected_user_id=session.user_id,
        now_utc=_utc_now(now_utc),
    )
    if user_row is None or bool(int(user_row["is_admin"])):
        return ()
    return _list_active_organization_choices(conn, str(user_row["user_id"]))


def _build_authorization_context(
    user_row: Any,
    *,
    session_id: str,
    organization_id: str | None,
    conn: Any = None,
) -> AuthorizationContext | None:
    role: Role | None = None
    resolved_org_id: str | None = None
    org_status: str | None = None
    is_platform_admin = bool(int(user_row["is_admin"]))

    if organization_id is not None and not is_platform_admin:
        mem_row = execute_backend_sql(
            conn,
            sqlite_sql="""
            SELECT m.role, o.org_id, o.status AS org_status
            FROM organization_memberships m
            JOIN organizations o ON o.org_id = m.organization_id
            WHERE m.organization_id = ? AND m.user_id = ?
              AND m.status = 'active' AND o.status = 'active'
            """,
            postgres_sql="""
            SELECT m.role, o.org_id, o.status AS org_status
            FROM organization_memberships m
            JOIN organizations o ON o.org_id = m.organization_id
            WHERE m.organization_id = %s AND m.user_id = %s
              AND m.status = 'active' AND o.status = 'active'
            """,
            params=(organization_id, str(user_row["user_id"])),
        ).fetchone()
        if mem_row is None:
            return None
        parsed_role = parse_role(mem_row["role"])
        if parsed_role not in ORGANIZATION_ROLES:
            return None
        resolved_org_id = str(mem_row["org_id"])
        org_status = str(mem_row["org_status"])
        role = parsed_role

    return AuthorizationContext(
        user_id=str(user_row["user_id"]),
        username=str(user_row["username"]),
        is_platform_admin=is_platform_admin,
        session_id=session_id,
        organization_id=resolved_org_id,
        organization_status=org_status,
        role=role,
    )


def require_permission(
    ctx: AuthorizationContext | None,
    permission: Permission,
    *,
    conn: Any = None,
    now_utc: datetime | None = None,
) -> AuthorizationContext:
    """Enforce a permission (default-deny) and audit denials when conn is supplied."""
    audit_ctx: AuthorizationContext | None = None
    if ctx is not None and conn is not None:
        now = _utc_now(now_utc)
        if ctx.session_id is None:
            ctx = None
        else:
            user_row = _load_valid_session_user(
                conn,
                session_id=ctx.session_id,
                expected_user_id=ctx.user_id,
                now_utc=now,
            )
            if user_row is None:
                ctx = None
            else:
                audit_ctx = ctx
                ctx = _build_authorization_context(
                    user_row,
                    session_id=ctx.session_id,
                    organization_id=ctx.organization_id,
                    conn=conn,
                )
    elif ctx is not None:
        audit_ctx = ctx

    if ctx is not None and has_permission(ctx, permission):
        return ctx

    if conn is not None:
        record_authorization_denial(conn, audit_ctx, now_utc=now_utc)

    raise PermissionError(
        f"Authorization denied: missing required permission '{permission.value}'."
    )


def require_organization_scope(
    ctx: AuthorizationContext | None,
    permission: Permission,
    *,
    conn: Any = None,
    now_utc: datetime | None = None,
) -> AuthorizationContext:
    """Require a revalidated permission and an active organization membership."""
    authorized = require_permission(
        ctx,
        permission,
        conn=conn,
        now_utc=now_utc,
    )
    if (
        authorized.is_platform_admin
        or authorized.organization_id is None
        or authorized.organization_status != "active"
        or authorized.role is None
    ):
        if conn is not None:
            record_authorization_denial(conn, authorized, now_utc=now_utc)
        raise PermissionError(
            "Authorization denied: active organization membership is required."
        )
    return authorized


def require_batch_scope(
    conn: Any,
    *,
    actor: AuthorizationContext | None,
    batch_id: str,
    permission: Permission = Permission.OVERVIEW_REPORTS_READ,
    now_utc: datetime | None = None,
) -> AuthorizationContext:
    """Return the revalidated active organization that owns an existing batch."""
    authorized = require_organization_scope(
        actor,
        permission,
        conn=conn,
        now_utc=now_utc,
    )
    row = execute_backend_sql(
        conn,
        sqlite_sql="""
        SELECT 1 FROM harvest_batches
        WHERE organization_id = ? AND batch_id = ?
        """,
        postgres_sql="""
        SELECT 1 FROM harvest_batches
        WHERE organization_id = %s AND batch_id = %s
        """,
        params=(authorized.organization_id, batch_id),
    ).fetchone()
    if row is None:
        raise KeyError(f"Batch not found in the active organization: {batch_id!r}")
    return authorized


def record_authorization_denial(
    conn: Any,
    actor: AuthorizationContext | None,
    *,
    now_utc: datetime | None = None,
) -> None:
    """Write a minimal authorization-denied audit event without sensitive request data."""
    now = _utc_now(now_utc)
    with conn:
        _record_auth_event(
            conn,
            user_id=actor.user_id if actor is not None else None,
            username_attempted=actor.username if actor is not None else "anonymous",
            event_type="authorization_denied",
            created_at=now,
        )


def _prevent_last_active_org_admin_removal(
    conn: Any,
    *,
    organization_id: str,
    target_user_id: str,
    actor: AuthorizationContext,
    now_utc: datetime | None,
) -> None:
    other_admins = execute_backend_sql(
        conn,
        sqlite_sql="""
        SELECT COUNT(*) AS admin_count
        FROM organization_memberships m
        JOIN users u ON u.user_id = m.user_id
        JOIN organizations o ON o.org_id = m.organization_id
        WHERE m.organization_id = ? AND m.user_id != ?
          AND m.role = 'org_admin' AND m.status = 'active'
          AND u.is_active = 1 AND o.status = 'active'
        """,
        postgres_sql="""
        SELECT COUNT(*) AS admin_count
        FROM organization_memberships m
        JOIN users u ON u.user_id = m.user_id
        JOIN organizations o ON o.org_id = m.organization_id
        WHERE m.organization_id = %s AND m.user_id != %s
          AND m.role = 'org_admin' AND m.status = 'active'
          AND u.is_active = 1 AND o.status = 'active'
        """,
        params=(organization_id, target_user_id),
    ).fetchone()
    if other_admins is not None and int(other_admins["admin_count"]) == 0:
        raise PermissionError(
            "Cannot remove the last active administrator from an active organization."
        )


def assign_organization_role(
    conn: Any,
    *,
    actor: AuthorizationContext | None,
    target_user_id: str,
    organization_id: str,
    role: Role,
    now_utc: datetime | None = None,
) -> str:
    """Assign or update an organization-scoped role with anti-elevation and audit logging."""
    authorized = require_permission(actor, Permission.USER_MANAGE, conn=conn, now_utc=now_utc)
    if role not in ORGANIZATION_ROLES:
        record_authorization_denial(conn, authorized, now_utc=now_utc)
        raise PermissionError(
            "PLATFORM_ADMIN cannot be assigned via organization memberships."
        )
    if authorized.user_id == target_user_id:
        record_authorization_denial(conn, authorized, now_utc=now_utc)
        raise PermissionError("Users cannot modify or elevate their own role.")
    if not authorized.is_platform_admin and authorized.organization_id != organization_id:
        record_authorization_denial(conn, authorized, now_utc=now_utc)
        raise PermissionError(
            "Organization administrators cannot manage memberships for another organization."
        )

    now = _utc_now(now_utc)
    membership_id = str(uuid4())
    try:
        with conn:
            org_row = execute_backend_sql(
                conn,
                sqlite_sql="SELECT status FROM organizations WHERE org_id = ?",
                postgres_sql="SELECT status FROM organizations WHERE org_id = %s",
                params=(organization_id,),
            ).fetchone()
            if org_row is None:
                raise ValueError(f"Organization not found: {organization_id!r}")
            if str(org_row["status"]) != "active":
                raise PermissionError("Cannot assign roles in a suspended organization.")

            target_row = execute_backend_sql(
                conn,
                sqlite_sql="SELECT username, is_active, is_admin FROM users WHERE user_id = ?",
                postgres_sql="SELECT username, is_active, is_admin FROM users WHERE user_id = %s",
                params=(target_user_id,),
            ).fetchone()
            if target_row is None:
                raise ValueError(f"Target user not found: {target_user_id!r}")
            if not bool(int(target_row["is_active"])):
                raise ValueError("Cannot assign a role to a deactivated user.")
            if bool(int(target_row["is_admin"])):
                raise PermissionError(
                    "Platform administrators cannot receive organization operational roles."
                )
            if not authorized.is_platform_admin:
                other_org_membership = execute_backend_sql(
                    conn,
                    sqlite_sql="""
                    SELECT 1 FROM organization_memberships
                    WHERE user_id = ? AND organization_id != ?
                    """,
                    postgres_sql="""
                    SELECT 1 FROM organization_memberships
                    WHERE user_id = %s AND organization_id != %s
                    """,
                    params=(target_user_id, organization_id),
                ).fetchone()
                if other_org_membership is not None:
                    raise PermissionError(
                        "Organization administrators cannot attach users belonging to another organization."
                    )

            current_membership = execute_backend_sql(
                conn,
                sqlite_sql="""
                SELECT role, status FROM organization_memberships
                WHERE organization_id = ? AND user_id = ?
                """,
                postgres_sql="""
                SELECT role, status FROM organization_memberships
                WHERE organization_id = %s AND user_id = %s
                """,
                params=(organization_id, target_user_id),
            ).fetchone()
            if (
                current_membership is not None
                and str(current_membership["status"]) == "active"
                and str(current_membership["role"]) == Role.ORG_ADMIN.value
                and role != Role.ORG_ADMIN
            ):
                _prevent_last_active_org_admin_removal(
                    conn,
                    organization_id=organization_id,
                    target_user_id=target_user_id,
                    actor=authorized,
                    now_utc=now_utc,
                )

            execute_backend_sql(
                conn,
                sqlite_sql="""
                INSERT INTO organization_memberships (
                    membership_id, organization_id, user_id, role, status, granted_by_user_id, created_at
                ) VALUES (?, ?, ?, ?, 'active', ?, ?)
                ON CONFLICT (organization_id, user_id) DO UPDATE SET
                    role = excluded.role,
                    status = 'active',
                    granted_by_user_id = excluded.granted_by_user_id
                """,
                postgres_sql="""
                INSERT INTO organization_memberships (
                    membership_id, organization_id, user_id, role, status, granted_by_user_id, created_at
                ) VALUES (%s, %s, %s, %s, 'active', %s, %s)
                ON CONFLICT (organization_id, user_id) DO UPDATE SET
                    role = EXCLUDED.role,
                    status = 'active',
                    granted_by_user_id = EXCLUDED.granted_by_user_id
                """,
                params=(
                    membership_id,
                    organization_id,
                    target_user_id,
                    role.value,
                    authorized.user_id,
                    now.isoformat(),
                ),
            )
            row = execute_backend_sql(
                conn,
                sqlite_sql="SELECT membership_id FROM organization_memberships WHERE organization_id = ? AND user_id = ?",
                postgres_sql="SELECT membership_id FROM organization_memberships WHERE organization_id = %s AND user_id = %s",
                params=(organization_id, target_user_id),
            ).fetchone()
            _record_auth_event(
                conn,
                user_id=target_user_id,
                username_attempted=str(target_row["username"]),
                event_type="role_assigned",
                created_at=now,
            )
    except PermissionError:
        record_authorization_denial(conn, authorized, now_utc=now_utc)
        raise
    return str(row["membership_id"]) if row is not None else membership_id


def revoke_organization_role(
    conn: Any,
    *,
    actor: AuthorizationContext | None,
    target_user_id: str,
    organization_id: str,
    now_utc: datetime | None = None,
) -> bool:
    """Revoke an active organization membership and record an audit event."""
    authorized = require_permission(actor, Permission.USER_MANAGE, conn=conn, now_utc=now_utc)
    if authorized.user_id == target_user_id:
        record_authorization_denial(conn, authorized, now_utc=now_utc)
        raise PermissionError("Users cannot revoke their own role.")
    if not authorized.is_platform_admin and authorized.organization_id != organization_id:
        record_authorization_denial(conn, authorized, now_utc=now_utc)
        raise PermissionError(
            "Organization administrators cannot revoke memberships for another organization."
        )

    now = _utc_now(now_utc)
    try:
        with conn:
            target_row = execute_backend_sql(
                conn,
                sqlite_sql="SELECT username FROM users WHERE user_id = ?",
                postgres_sql="SELECT username FROM users WHERE user_id = %s",
                params=(target_user_id,),
            ).fetchone()
            current_membership = execute_backend_sql(
                conn,
                sqlite_sql="""
                SELECT role FROM organization_memberships
                WHERE organization_id = ? AND user_id = ? AND status = 'active'
                """,
                postgres_sql="""
                SELECT role FROM organization_memberships
                WHERE organization_id = %s AND user_id = %s AND status = 'active'
                """,
                params=(organization_id, target_user_id),
            ).fetchone()
            if (
                current_membership is not None
                and str(current_membership["role"]) == Role.ORG_ADMIN.value
            ):
                _prevent_last_active_org_admin_removal(
                    conn,
                    organization_id=organization_id,
                    target_user_id=target_user_id,
                    actor=authorized,
                    now_utc=now_utc,
                )
            cursor = execute_backend_sql(
                conn,
                sqlite_sql="""
                UPDATE organization_memberships
                SET status = 'revoked'
                WHERE organization_id = ? AND user_id = ? AND status = 'active'
                """,
                postgres_sql="""
                UPDATE organization_memberships
                SET status = 'revoked'
                WHERE organization_id = %s AND user_id = %s AND status = 'active'
                """,
                params=(organization_id, target_user_id),
            )
            if getattr(cursor, "rowcount", 0) != 1:
                return False
            _record_auth_event(
                conn,
                user_id=target_user_id,
                username_attempted=str(target_row["username"]) if target_row is not None else target_user_id,
                event_type="role_revoked",
                created_at=now,
            )
    except PermissionError:
        record_authorization_denial(conn, authorized, now_utc=now_utc)
        raise
    return True


def list_users_for_management(
    conn: Any,
    *,
    actor: AuthorizationContext | None,
) -> list[dict[str, Any]]:
    """List non-secret user metadata for an authorized administration view."""
    authorized = require_permission(actor, Permission.USER_MANAGE, conn=conn)
    if authorized.is_platform_admin:
        rows = execute_backend_sql(
            conn,
            sqlite_sql="""
            SELECT user_id, username, display_name, is_active, is_admin, created_at
            FROM users ORDER BY username
            """,
            postgres_sql="""
            SELECT user_id, username, display_name, is_active, is_admin, created_at
            FROM users ORDER BY username
            """,
        ).fetchall()
    else:
        scoped = require_organization_scope(actor, Permission.USER_MANAGE, conn=conn)
        rows = execute_backend_sql(
            conn,
            sqlite_sql="""
            SELECT u.user_id, u.username, u.display_name, u.is_active, u.is_admin, u.created_at
            FROM users u
            WHERE EXISTS (
                SELECT 1 FROM organization_memberships m
                WHERE m.user_id = u.user_id AND m.organization_id = ?
            )
            ORDER BY u.username
            """,
            postgres_sql="""
            SELECT u.user_id, u.username, u.display_name, u.is_active, u.is_admin, u.created_at
            FROM users u
            WHERE EXISTS (
                SELECT 1 FROM organization_memberships m
                WHERE m.user_id = u.user_id AND m.organization_id = %s
            )
            ORDER BY u.username
            """,
            params=(scoped.organization_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def list_organizations_for_management(
    conn: Any,
    *,
    actor: AuthorizationContext | None,
) -> list[dict[str, Any]]:
    """List organizations visible to an authorized administration view."""
    authorized = require_permission(actor, Permission.USER_MANAGE, conn=conn)
    if authorized.is_platform_admin:
        rows = execute_backend_sql(
            conn,
            sqlite_sql="""
            SELECT org_id, name, slug, status, created_at
            FROM organizations ORDER BY name
            """,
            postgres_sql="""
            SELECT org_id, name, slug, status, created_at
            FROM organizations ORDER BY name
            """,
        ).fetchall()
    else:
        rows = execute_backend_sql(
            conn,
            sqlite_sql="""
            SELECT org_id, name, slug, status, created_at
            FROM organizations WHERE org_id = ? ORDER BY name
            """,
            postgres_sql="""
            SELECT org_id, name, slug, status, created_at
            FROM organizations WHERE org_id = %s ORDER BY name
            """,
            params=(authorized.organization_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def list_memberships_for_management(
    conn: Any,
    *,
    actor: AuthorizationContext | None,
    organization_id: str,
) -> list[dict[str, Any]]:
    """List membership metadata, including grantor, without authentication secrets."""
    authorized = require_permission(actor, Permission.USER_MANAGE, conn=conn)
    if (
        not authorized.is_platform_admin
        and authorized.organization_id != organization_id
    ):
        record_authorization_denial(conn, authorized)
        raise PermissionError(
            "Organization administrators cannot view memberships for another organization."
        )
    rows = execute_backend_sql(
        conn,
        sqlite_sql="""
        SELECT u.user_id, u.username, u.display_name, o.org_id,
               o.name AS organization_name, m.role, m.status,
               grantor.username AS granted_by, m.created_at
        FROM organization_memberships m
        JOIN users u ON u.user_id = m.user_id
        JOIN organizations o ON o.org_id = m.organization_id
        LEFT JOIN users grantor ON grantor.user_id = m.granted_by_user_id
        WHERE m.organization_id = ?
        ORDER BY u.username
        """,
        postgres_sql="""
        SELECT u.user_id, u.username, u.display_name, o.org_id,
               o.name AS organization_name, m.role, m.status,
               grantor.username AS granted_by, m.created_at
        FROM organization_memberships m
        JOIN users u ON u.user_id = m.user_id
        JOIN organizations o ON o.org_id = m.organization_id
        LEFT JOIN users grantor ON grantor.user_id = m.granted_by_user_id
        WHERE m.organization_id = %s
        ORDER BY u.username
        """,
        params=(organization_id,),
    ).fetchall()
    return [dict(row) for row in rows]
