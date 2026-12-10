"""Phase 3D1 tests: RBAC matrix, default-deny, anti-elevation, org isolation, and migration 0003."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from argon2 import PasswordHasher, Type

from authz_test_utils import create_test_admin_context
from harvestshield.auth import authenticate_user, bootstrap_initial_admin, create_user
from harvestshield.authz import (
    DEFAULT_PILOT_ORG_ID,
    ROLE_PERMISSIONS,
    AuthorizationContext,
    Permission,
    Role,
    assign_organization_role,
    effective_permissions,
    has_permission,
    list_active_organization_choices,
    parse_role,
    require_permission,
    resolve_authorization_context,
    revoke_organization_role,
)
from harvestshield.db.postgres_schema import (
    POSTGRES_AUTH_MIGRATION_VERSION,
    POSTGRES_INITIAL_MIGRATION_VERSION,
    POSTGRES_OPERATIONAL_DATA_OWNERSHIP_MIGRATION_VERSION,
    POSTGRES_OPERATIONAL_DATA_OWNERSHIP_STATEMENTS,
    POSTGRES_ORG_OWNERSHIP_MIGRATION_VERSION,
    POSTGRES_RBAC_MIGRATION_VERSION,
    POSTGRES_RBAC_STATEMENTS,
    POSTGRES_ORG_OWNERSHIP_STATEMENTS,
    apply_postgres_migrations,
)
from harvestshield.db.schema import (
    AUTH_SCHEMA_SQL,
    RBAC_SCHEMA_SQL,
    RBAC_TABLES,
    SCHEMA_SQL,
    initialize_database,
    migrate_database,
)
from harvestshield.domain.crop_registry import CropRegistry

_FAST_HASHER = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1, type=Type.ID)

_EXPECTED_MATRIX: dict[Role, set[Permission]] = {
    Role.PLATFORM_ADMIN: {
        Permission.OVERVIEW_REPORTS_READ,
        Permission.USER_MANAGE,
        Permission.USER_DEACTIVATE,
        Permission.AUDIT_EVENTS_READ,
    },
    Role.ORG_ADMIN: {
        Permission.OVERVIEW_REPORTS_READ,
        Permission.BATCH_REGISTER,
        Permission.VISION_ASSESS,
        Permission.MARKET_WEATHER_FETCH,
        Permission.DISPATCH_RUN,
        Permission.USER_MANAGE,
        Permission.USER_DEACTIVATE,
        Permission.AUDIT_EVENTS_READ,
    },
    Role.FPO_MANAGER: {
        Permission.OVERVIEW_REPORTS_READ,
        Permission.BATCH_REGISTER,
        Permission.VISION_ASSESS,
        Permission.MARKET_WEATHER_FETCH,
        Permission.DISPATCH_RUN,
        Permission.AUDIT_EVENTS_READ,
    },
    Role.OPERATOR: {
        Permission.OVERVIEW_REPORTS_READ,
        Permission.BATCH_REGISTER,
        Permission.VISION_ASSESS,
        Permission.MARKET_WEATHER_FETCH,
        Permission.DISPATCH_RUN,
    },
    Role.HUMAN_REVIEWER: {
        Permission.OVERVIEW_REPORTS_READ,
        Permission.HUMAN_REVIEW_DECIDE,
    },
    Role.VIEWER: {
        Permission.OVERVIEW_REPORTS_READ,
        Permission.AUDIT_EVENTS_READ,
    },
}


def test_role_permission_matrix_is_immutable_and_matches_policy() -> None:
    with pytest.raises(TypeError):
        ROLE_PERMISSIONS[Role.VIEWER] = frozenset(Permission)  # type: ignore[index]

    for role in Role:
        for perm in Permission:
            if role == Role.PLATFORM_ADMIN:
                ctx = AuthorizationContext(
                    user_id="u-1",
                    username="padmin",
                    is_platform_admin=True,
                    organization_id=None,
                    organization_status=None,
                    role=None,
                )
            else:
                ctx = AuthorizationContext(
                    user_id="u-2",
                    username="orguser",
                    is_platform_admin=False,
                    organization_id=DEFAULT_PILOT_ORG_ID,
                    organization_status="active",
                    role=role,
                )
            expected = perm in _EXPECTED_MATRIX[role]
            assert has_permission(ctx, perm) is expected


def test_default_deny_for_missing_unknown_revoked_and_suspended_org(tmp_path: Path) -> None:
    assert effective_permissions(None) == frozenset()
    assert parse_role("superadmin") is None
    assert parse_role(None) is None
    with pytest.raises(PermissionError):
        require_permission(None, Permission.OVERVIEW_REPORTS_READ)

    # Suspended organization denies operational permissions.
    suspended_ctx = AuthorizationContext(
        user_id="u-op",
        username="op1",
        is_platform_admin=False,
        organization_id=DEFAULT_PILOT_ORG_ID,
        organization_status="suspended",
        role=Role.OPERATOR,
    )
    assert effective_permissions(suspended_ctx) == frozenset()

    db_path = tmp_path / "rbac_deny.db"
    conn = initialize_database(db_path)
    try:
        admin = bootstrap_initial_admin(
            conn,
            username="root_admin",
            display_name="Root Admin",
            password="RootAdminPass#2026",
            hasher=_FAST_HASHER,
        )
        admin_sess = authenticate_user(
            conn, username="root_admin", password="RootAdminPass#2026", hasher=_FAST_HASHER
        ).session
        admin_ctx = resolve_authorization_context(conn, admin_sess)
        assert admin_ctx is not None
        op_user = create_user(
            conn,
            actor=admin_ctx,
            username="op_user",
            display_name="Operator User",
            password="OpUserPass#2026",
            hasher=_FAST_HASHER,
        )
        op_sess = authenticate_user(
            conn, username="op_user", password="OpUserPass#2026", hasher=_FAST_HASHER
        ).session

        admin_ctx = resolve_authorization_context(conn, admin_sess)
        assert admin_ctx is not None
        assert admin_ctx.is_platform_admin is True
        # Platform admin does NOT automatically receive FPO operational permissions.
        assert not has_permission(admin_ctx, Permission.BATCH_REGISTER)
        assert not has_permission(admin_ctx, Permission.HUMAN_REVIEW_DECIDE)

        # New user without membership has zero permissions (default deny) and denials are audited.
        op_ctx_unassigned = resolve_authorization_context(conn, op_sess)
        assert effective_permissions(op_ctx_unassigned) == frozenset()
        with pytest.raises(PermissionError, match="Authorization denied"):
            require_permission(op_ctx_unassigned, Permission.BATCH_REGISTER, conn=conn)
        denied_count = conn.execute(
            "SELECT COUNT(*) FROM auth_events WHERE user_id = ? AND event_type = 'authorization_denied'",
            (op_user.user_id,),
        ).fetchone()[0]
        assert denied_count == 1

        # Assign OPERATOR, verify permission, then suspend org -> denied.
        assign_organization_role(
            conn,
            actor=admin_ctx,
            target_user_id=op_user.user_id,
            organization_id=DEFAULT_PILOT_ORG_ID,
            role=Role.OPERATOR,
        )
        op_ctx = resolve_authorization_context(conn, op_sess)
        assert has_permission(op_ctx, Permission.BATCH_REGISTER) is True
        assert has_permission(op_ctx, Permission.HUMAN_REVIEW_DECIDE) is False

        with conn:
            conn.execute(
                "UPDATE organizations SET status = 'suspended' WHERE org_id = ?",
                (DEFAULT_PILOT_ORG_ID,),
            )
        op_ctx_suspended = resolve_authorization_context(conn, op_sess)
        assert effective_permissions(op_ctx_suspended) == frozenset()
    finally:
        conn.close()


def test_active_organization_selection_and_live_membership_revalidation(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "active_organization_context.db"
    conn = initialize_database(db_path)
    try:
        bootstrap_initial_admin(
            conn,
            username="context_admin",
            display_name="Context Admin",
            password="ContextAdminPass#2026",
            hasher=_FAST_HASHER,
        )
        admin_session = authenticate_user(
            conn,
            username="context_admin",
            password="ContextAdminPass#2026",
            hasher=_FAST_HASHER,
        ).session
        assert admin_session is not None
        admin_context = resolve_authorization_context(conn, admin_session)
        assert admin_context is not None and admin_context.is_platform_admin

        user = create_user(
            conn,
            actor=admin_context,
            username="multi_org_user",
            display_name="Multi Org User",
            password="MultiOrgPass#2026",
            hasher=_FAST_HASHER,
        )
        user_session = authenticate_user(
            conn,
            username="multi_org_user",
            password="MultiOrgPass#2026",
            hasher=_FAST_HASHER,
        ).session
        assert user_session is not None

        context_without_membership = resolve_authorization_context(conn, user_session)
        assert context_without_membership is not None
        assert context_without_membership.organization_id is None
        assert not has_permission(context_without_membership, Permission.BATCH_REGISTER)
        assert list_active_organization_choices(conn, user_session) == ()

        conn.execute(
            """
            INSERT INTO organizations (org_id, slug, name, status)
            VALUES ('org-context-b', 'org-context-b', 'Context FPO B', 'active')
            """
        )
        assign_organization_role(
            conn,
            actor=admin_context,
            target_user_id=user.user_id,
            organization_id="org-context-b",
            role=Role.OPERATOR,
        )

        choices = list_active_organization_choices(conn, user_session)
        assert [(choice.organization_id, choice.name) for choice in choices] == [
            ("org-context-b", "Context FPO B")
        ]
        sole_membership_context = resolve_authorization_context(conn, user_session)
        assert sole_membership_context is not None
        assert sole_membership_context.organization_id == "org-context-b"
        assert has_permission(sole_membership_context, Permission.BATCH_REGISTER)

        assign_organization_role(
            conn,
            actor=admin_context,
            target_user_id=user.user_id,
            organization_id=DEFAULT_PILOT_ORG_ID,
            role=Role.HUMAN_REVIEWER,
        )
        multiple_choices = list_active_organization_choices(conn, user_session)
        assert {choice.organization_id for choice in multiple_choices} == {
            DEFAULT_PILOT_ORG_ID,
            "org-context-b",
        }
        unresolved_multiple = resolve_authorization_context(conn, user_session)
        assert unresolved_multiple is not None
        assert unresolved_multiple.organization_id is None
        assert not effective_permissions(unresolved_multiple)

        pilot_context = resolve_authorization_context(
            conn,
            user_session,
            organization_id=DEFAULT_PILOT_ORG_ID,
        )
        second_org_context = resolve_authorization_context(
            conn,
            user_session,
            organization_id="org-context-b",
        )
        assert pilot_context is not None and pilot_context.role == Role.HUMAN_REVIEWER
        assert second_org_context is not None and second_org_context.role == Role.OPERATOR
        assert pilot_context.organization_id != second_org_context.organization_id
        assert resolve_authorization_context(
            conn,
            user_session,
            organization_id="not-a-member",
        ) is None

        platform_context = resolve_authorization_context(
            conn,
            admin_session,
            organization_id="org-context-b",
        )
        assert platform_context is not None and platform_context.is_platform_admin
        assert platform_context.organization_id is None
        assert not has_permission(platform_context, Permission.BATCH_REGISTER)

        conn.execute(
            """
            UPDATE organization_memberships
            SET status = 'revoked'
            WHERE organization_id = ? AND user_id = ?
            """,
            (DEFAULT_PILOT_ORG_ID, user.user_id),
        )
        batch_count_before = conn.execute(
            "SELECT COUNT(*) FROM harvest_batches"
        ).fetchone()[0]
        with pytest.raises(PermissionError, match="Authorization denied"):
            require_permission(
                pilot_context,
                Permission.HUMAN_REVIEW_DECIDE,
                conn=conn,
            )
        assert conn.execute("SELECT COUNT(*) FROM harvest_batches").fetchone()[0] == batch_count_before
        assert resolve_authorization_context(
            conn,
            user_session,
            organization_id=DEFAULT_PILOT_ORG_ID,
        ) is None

        conn.execute(
            "UPDATE organizations SET status = 'suspended' WHERE org_id = ?",
            ("org-context-b",),
        )
        with pytest.raises(PermissionError, match="Authorization denied"):
            require_permission(
                second_org_context,
                Permission.BATCH_REGISTER,
                conn=conn,
            )
        assert resolve_authorization_context(
            conn,
            user_session,
            organization_id="org-context-b",
        ) is None
    finally:
        conn.close()


def test_backend_authorization_rejects_absolute_and_idle_expiry(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "context_session_expiry.db"
    conn = initialize_database(db_path)
    try:
        admin_context = create_test_admin_context(conn)
        user = create_user(
            conn,
            actor=admin_context,
            username="session_expiry_user",
            display_name="Session Expiry User",
            password="SessionExpiryPass#2026",
            hasher=_FAST_HASHER,
        )
        assign_organization_role(
            conn,
            actor=admin_context,
            target_user_id=user.user_id,
            organization_id=DEFAULT_PILOT_ORG_ID,
            role=Role.OPERATOR,
        )
        now = datetime.now(timezone.utc)

        expired_session = authenticate_user(
            conn,
            username="session_expiry_user",
            password="SessionExpiryPass#2026",
            hasher=_FAST_HASHER,
            now_utc=now - timedelta(hours=13),
        ).session
        assert expired_session is not None
        assert resolve_authorization_context(
            conn,
            expired_session,
            now_utc=now,
        ) is None

        idle_session_time = now - timedelta(hours=3)
        idle_session = authenticate_user(
            conn,
            username="session_expiry_user",
            password="SessionExpiryPass#2026",
            hasher=_FAST_HASHER,
            now_utc=idle_session_time,
        ).session
        assert idle_session is not None
        idle_context = resolve_authorization_context(
            conn,
            idle_session,
            organization_id=DEFAULT_PILOT_ORG_ID,
            now_utc=idle_session_time,
        )
        assert idle_context is not None
        with pytest.raises(PermissionError, match="Authorization denied"):
            require_permission(
                idle_context,
                Permission.BATCH_REGISTER,
                conn=conn,
                now_utc=now,
            )

        current_session = authenticate_user(
            conn,
            username="session_expiry_user",
            password="SessionExpiryPass#2026",
            hasher=_FAST_HASHER,
        ).session
        assert current_session is not None
        current_context = resolve_authorization_context(conn, current_session)
        assert current_context is not None
        conn.execute(
            "UPDATE user_sessions SET revoked_at = ? WHERE session_id = ?",
            (now.isoformat(), current_session.session_id),
        )
        with pytest.raises(PermissionError, match="Authorization denied"):
            require_permission(
                current_context,
                Permission.BATCH_REGISTER,
                conn=conn,
                now_utc=now,
            )
    finally:
        conn.close()


def test_role_assignment_revocation_anti_elevation_and_cross_org_isolation(tmp_path: Path) -> None:
    db_path = tmp_path / "rbac_isolation.db"
    conn = initialize_database(db_path)
    try:
        padmin = bootstrap_initial_admin(
            conn,
            username="padmin",
            display_name="Platform Admin",
            password="PlatformPass#2026",
            hasher=_FAST_HASHER,
        )
        padmin_sess = authenticate_user(
            conn, username="padmin", password="PlatformPass#2026", hasher=_FAST_HASHER
        ).session
        padmin_ctx = resolve_authorization_context(conn, padmin_sess)
        assert padmin_ctx is not None
        org_a_admin = create_user(
            conn, actor=padmin_ctx, username="org_a_admin", display_name="Org A Admin", password="OrgAPass#2026", hasher=_FAST_HASHER
        )
        org_b_user = create_user(
            conn, actor=padmin_ctx, username="org_b_user", display_name="Org B User", password="OrgBPass#2026", hasher=_FAST_HASHER
        )
        with conn:
            conn.execute(
                "UPDATE users SET is_admin = 1 WHERE user_id = ?",
                (org_b_user.user_id,),
            )
        with pytest.raises(PermissionError, match="Platform administrators"):
            assign_organization_role(
                conn,
                actor=padmin_ctx,
                target_user_id=org_b_user.user_id,
                organization_id=DEFAULT_PILOT_ORG_ID,
                role=Role.OPERATOR,
            )
        with conn:
            conn.execute(
                "UPDATE users SET is_admin = 0 WHERE user_id = ?",
                (org_b_user.user_id,),
            )
        with conn:
            conn.execute(
                "INSERT INTO organizations (org_id, slug, name, status) VALUES ('org-b', 'org-b', 'FPO B', 'active')"
            )

        org_a_sess = authenticate_user(conn, username="org_a_admin", password="OrgAPass#2026", hasher=_FAST_HASHER).session
        org_b_sess = authenticate_user(conn, username="org_b_user", password="OrgBPass#2026", hasher=_FAST_HASHER).session

        assign_organization_role(
            conn,
            actor=padmin_ctx,
            target_user_id=org_a_admin.user_id,
            organization_id=DEFAULT_PILOT_ORG_ID,
            role=Role.ORG_ADMIN,
        )
        org_a_ctx = resolve_authorization_context(conn, org_a_sess, organization_id=DEFAULT_PILOT_ORG_ID)
        assert org_a_ctx is not None and org_a_ctx.role == Role.ORG_ADMIN

        # Organization Admin cannot grant PLATFORM_ADMIN or elevate themselves.
        with pytest.raises(PermissionError, match="PLATFORM_ADMIN"):
            assign_organization_role(
                conn,
                actor=org_a_ctx,
                target_user_id=org_b_user.user_id,
                organization_id=DEFAULT_PILOT_ORG_ID,
                role=Role.PLATFORM_ADMIN,
            )
        with pytest.raises(PermissionError, match="own role"):
            assign_organization_role(
                conn,
                actor=org_a_ctx,
                target_user_id=org_a_admin.user_id,
                organization_id=DEFAULT_PILOT_ORG_ID,
                role=Role.FPO_MANAGER,
            )

        # Cross-organization isolation: Org A Admin cannot assign roles in Org B.
        with pytest.raises(PermissionError, match="another organization"):
            assign_organization_role(
                conn,
                actor=org_a_ctx,
                target_user_id=org_b_user.user_id,
                organization_id="org-b",
                role=Role.OPERATOR,
            )

        # Org A Admin assigns HUMAN_REVIEWER in Org A; user has no permissions in Org B.
        assign_organization_role(
            conn,
            actor=org_a_ctx,
            target_user_id=org_b_user.user_id,
            organization_id=DEFAULT_PILOT_ORG_ID,
            role=Role.HUMAN_REVIEWER,
        )
        ctx_in_a = resolve_authorization_context(conn, org_b_sess, organization_id=DEFAULT_PILOT_ORG_ID)
        ctx_in_b = resolve_authorization_context(conn, org_b_sess, organization_id="org-b")
        assert has_permission(ctx_in_a, Permission.HUMAN_REVIEW_DECIDE) is True
        assert effective_permissions(ctx_in_b) == frozenset()

        # Revocation immediately removes permissions and logs role_revoked.
        assert (
            revoke_organization_role(
                conn,
                actor=org_a_ctx,
                target_user_id=org_b_user.user_id,
                organization_id=DEFAULT_PILOT_ORG_ID,
            )
            is True
        )
        ctx_revoked = resolve_authorization_context(conn, org_b_sess, organization_id=DEFAULT_PILOT_ORG_ID)
        assert effective_permissions(ctx_revoked) == frozenset()

        events = [
            r["event_type"]
            for r in conn.execute(
                "SELECT event_type FROM auth_events WHERE user_id = ? ORDER BY event_id ASC",
                (org_b_user.user_id,),
            ).fetchall()
        ]
        assert "role_assigned" in events
        assert "role_revoked" in events
    finally:
        conn.close()


def test_migration_0003_sqlite_postgres_parity_and_legacy_preservation(tmp_path: Path) -> None:
    # 1. Legacy 0002 SQLite DB with existing batch & auth_event rows upgrades cleanly.
    legacy_db = tmp_path / "legacy_0002.db"
    raw = sqlite3.connect(legacy_db)
    raw.row_factory = sqlite3.Row
    raw.execute("PRAGMA foreign_keys = ON;")
    raw.executescript(SCHEMA_SQL)
    raw.executescript(AUTH_SCHEMA_SQL)
    raw.executescript(RBAC_SCHEMA_SQL)
    CropRegistry.seed_defaults(raw)
    raw.execute(
        """
        INSERT INTO harvest_batches (
            batch_id, organization_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
            origin_label, origin_lat, origin_lon, human_review_status, effective_quality_factor
        ) VALUES ('HS-PROD-TEST-001', 'pilot-default', 'tomato_firm_ripe', 'Prod Batch',
                  '2026-12-06T08:00:00+05:30', 100.0, 'Kolar', 13.13, 78.13, 'pending_review', 1.0)
        """
    )
    raw.execute(
        "INSERT INTO auth_events (user_id, username_attempted, event_type) VALUES (NULL, 'legacy', 'login_failed')"
    )
    raw.commit()

    migrate_database(raw)
    tables = {
        r["name"] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    for tbl in RBAC_TABLES:
        assert tbl in tables

    org = raw.execute("SELECT org_id, slug, status FROM organizations WHERE org_id = 'pilot-default'").fetchone()
    assert org is not None and org["slug"] == "pilot-default" and org["status"] == "active"

    # Existing records preserved and arbitrary existing users not auto-assigned memberships.
    assert raw.execute("SELECT COUNT(*) FROM harvest_batches WHERE batch_id = 'HS-PROD-TEST-001'").fetchone()[0] == 1
    assert raw.execute("SELECT COUNT(*) FROM auth_events WHERE username_attempted = 'legacy'").fetchone()[0] == 1
    assert raw.execute("SELECT COUNT(*) FROM organization_memberships").fetchone()[0] == 0
    raw.close()

    # 2. PostgreSQL migration 0003 parity check.
    pg_ddl = "\n".join(POSTGRES_RBAC_STATEMENTS)
    for tbl in RBAC_TABLES:
        assert tbl in pg_ddl
    assert "pilot-default" in pg_ddl
    assert "role_assigned" in pg_ddl

    executed: list[str] = []

    class _FakeResult:
        def __init__(self, rows: list[dict[str, str]]) -> None:
            self._rows = rows

        def fetchall(self) -> list[dict[str, str]]:
            return self._rows

    class _FakePgConn:
        backend = "postgresql"

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
            return False

        def execute(self, sql: str, params: tuple[object, ...] = ()):
            executed.append(sql)
            if "SELECT version FROM schema_migrations" in sql:
                return _FakeResult(
                    [
                        {"version": POSTGRES_INITIAL_MIGRATION_VERSION},
                        {"version": POSTGRES_AUTH_MIGRATION_VERSION},
                    ]
                )
            return _FakeResult([])

    applied = apply_postgres_migrations(_FakePgConn())  # type: ignore[arg-type]
    assert applied == [
        POSTGRES_RBAC_MIGRATION_VERSION,
        POSTGRES_ORG_OWNERSHIP_MIGRATION_VERSION,
        POSTGRES_OPERATIONAL_DATA_OWNERSHIP_MIGRATION_VERSION,
    ]
    assert any("CREATE TABLE IF NOT EXISTS organizations" in s for s in executed)
    assert any("CREATE TABLE IF NOT EXISTS organization_memberships" in s for s in executed)
    assert any("dispatch_recommendations_org_batch_fkey" in s for s in executed)
    assert any("legacy_ownership_quarantine" in s for s in executed)
    assert any("FOREIGN KEY (organization_id, batch_id)" in s for s in POSTGRES_ORG_OWNERSHIP_STATEMENTS)
    operational_ownership = "\n".join(POSTGRES_OPERATIONAL_DATA_OWNERSHIP_STATEMENTS)
    for table in (
        "batch_weather_associations",
        "organization_buyer_quotes",
        "organization_market_terms",
        "organization_facility_offers",
    ):
        assert table in operational_ownership
    assert "weather_source_mode IN ('api_observed_forecast', 'cached_api_snapshot')" in operational_ownership
    assert "fetched_at" in operational_ownership
