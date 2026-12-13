"""Backend and Streamlit tests for user and organization role administration."""

from __future__ import annotations

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from authz_test_utils import create_test_admin_context, create_test_context
from harvestshield.auth import activate_user, create_user, deactivate_user
from harvestshield.authz import (
    DEFAULT_PILOT_ORG_ID,
    Role,
    assign_organization_role,
    list_memberships_for_management,
    list_organizations_for_management,
    list_users_for_management,
    revoke_organization_role,
)
from harvestshield.db.schema import initialize_database
from harvestshield.ui.auth_gate import SESSION_TOKEN_STATE_KEY

_REPO_ROOT = Path(__file__).resolve().parents[1]


def test_authorized_user_creation_activation_and_deactivation(seeded_conn):
    org_admin = create_test_context(
        seeded_conn, username="account_admin", role=Role.ORG_ADMIN
    )
    created = create_user(
        seeded_conn,
        actor=org_admin,
        username="new_staff",
        display_name="New Staff",
        password="NewStaffPassword#2026",
    )
    assert created.username == "new_staff"
    assert created.is_active
    assert activate_user(seeded_conn, created.user_id, actor=org_admin) is False

    deactivate_user(seeded_conn, created.user_id, actor=org_admin)
    assert activate_user(seeded_conn, created.user_id, actor=org_admin) is True
    reactivated = seeded_conn.execute(
        "SELECT is_active, deactivated_at FROM users WHERE user_id = ?",
        (created.user_id,),
    ).fetchone()
    assert reactivated["is_active"] == 1
    assert reactivated["deactivated_at"] is None


@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR, Role.HUMAN_REVIEWER])
def test_non_administrative_roles_cannot_manage_users_or_roles(seeded_conn, role):
    actor = create_test_context(
        seeded_conn, username=f"non_admin_{role.value}", role=role
    )
    platform_admin = create_test_admin_context(seeded_conn)
    target = create_user(
        seeded_conn,
        actor=platform_admin,
        username=f"role_target_{role.value}",
        display_name="Role Target",
        password="RoleTargetPassword#2026",
    )
    with pytest.raises(PermissionError, match="user_manage"):
        create_user(
            seeded_conn,
            actor=actor,
            username=f"blocked_{role.value}",
            display_name="Blocked User",
            password="BlockedUserPassword#2026",
        )
    with pytest.raises(PermissionError, match="user_manage"):
        list_users_for_management(seeded_conn, actor=actor)
    with pytest.raises(PermissionError, match="user_manage"):
        assign_organization_role(
            seeded_conn,
            actor=actor,
            target_user_id=target.user_id,
            organization_id=DEFAULT_PILOT_ORG_ID,
            role=Role.OPERATOR,
        )
    with pytest.raises(PermissionError, match="user_manage"):
        revoke_organization_role(
            seeded_conn,
            actor=actor,
            target_user_id=target.user_id,
            organization_id=DEFAULT_PILOT_ORG_ID,
        )
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM users WHERE username = ?",
        (f"blocked_{role.value}",),
    ).fetchone()[0] == 0


def test_revoked_membership_cannot_manage_users(seeded_conn):
    org_admin = create_test_context(
        seeded_conn, username="revocation_admin", role=Role.ORG_ADMIN
    )
    former_operator = create_test_context(
        seeded_conn, username="former_operator", role=Role.OPERATOR
    )
    assert revoke_organization_role(
        seeded_conn,
        actor=org_admin,
        target_user_id=former_operator.user_id,
        organization_id=DEFAULT_PILOT_ORG_ID,
    )
    with pytest.raises(PermissionError, match="user_manage"):
        create_user(
            seeded_conn,
            actor=former_operator,
            username="revoked_user_creation",
            display_name="Revoked User",
            password="RevokedUserPassword#2026",
        )
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM users WHERE username = 'revoked_user_creation'"
    ).fetchone()[0] == 0


def test_organization_admin_cannot_activate_or_deactivate_platform_admin(seeded_conn):
    platform_admin = create_test_admin_context(seeded_conn)
    org_admin = create_test_context(
        seeded_conn, username="platform_account_admin", role=Role.ORG_ADMIN
    )
    with pytest.raises(PermissionError, match="platform administrator account"):
        deactivate_user(seeded_conn, platform_admin.user_id, actor=org_admin)
    with seeded_conn:
        seeded_conn.execute(
            "UPDATE users SET is_active = 0, deactivated_at = '2026-12-08T00:00:00Z' WHERE user_id = ?",
            (platform_admin.user_id,),
        )
    with pytest.raises(PermissionError, match="platform administrator account"):
        activate_user(seeded_conn, platform_admin.user_id, actor=org_admin)
    assert seeded_conn.execute(
        "SELECT is_active FROM users WHERE user_id = ?", (platform_admin.user_id,)
    ).fetchone()[0] == 0


def test_unauthorized_deactivation_does_not_change_account(seeded_conn):
    viewer = create_test_context(
        seeded_conn, username="deactivate_viewer", role=Role.VIEWER
    )
    target = create_test_context(
        seeded_conn, username="deactivate_target", role=Role.OPERATOR
    )
    with pytest.raises(PermissionError, match="user_deactivate"):
        deactivate_user(seeded_conn, target.user_id, actor=viewer)
    assert seeded_conn.execute(
        "SELECT is_active FROM users WHERE user_id = ?", (target.user_id,)
    ).fetchone()[0] == 1
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM auth_events WHERE event_type = 'authorization_denied'"
    ).fetchone()[0] == 1


def test_role_assignment_change_and_revocation_are_audited_and_idempotent(seeded_conn):
    org_admin = create_test_context(
        seeded_conn, username="membership_admin", role=Role.ORG_ADMIN
    )
    target = create_test_context(
        seeded_conn, username="membership_target", role=Role.OPERATOR
    )
    membership_id = assign_organization_role(
        seeded_conn,
        actor=org_admin,
        target_user_id=target.user_id,
        organization_id=DEFAULT_PILOT_ORG_ID,
        role=Role.FPO_MANAGER,
    )
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM organization_memberships WHERE organization_id = ? AND user_id = ?",
        (DEFAULT_PILOT_ORG_ID, target.user_id),
    ).fetchone()[0] == 1
    assert seeded_conn.execute(
        "SELECT role FROM organization_memberships WHERE membership_id = ?",
        (membership_id,),
    ).fetchone()[0] == Role.FPO_MANAGER.value

    assert revoke_organization_role(
        seeded_conn,
        actor=org_admin,
        target_user_id=target.user_id,
        organization_id=DEFAULT_PILOT_ORG_ID,
    )
    assert not revoke_organization_role(
        seeded_conn,
        actor=org_admin,
        target_user_id=target.user_id,
        organization_id=DEFAULT_PILOT_ORG_ID,
    )
    events = [
        row["event_type"]
        for row in seeded_conn.execute(
            "SELECT event_type FROM auth_events WHERE user_id = ? ORDER BY event_id",
            (target.user_id,),
        ).fetchall()
    ]
    assert events.count("role_assigned") == 2
    assert events.count("role_revoked") == 1


def test_last_active_org_admin_cannot_be_demoted_revoked_or_deactivated(seeded_conn):
    platform_admin = create_test_admin_context(seeded_conn)
    org_admin = create_test_context(
        seeded_conn, username="sole_org_admin", role=Role.ORG_ADMIN
    )

    with pytest.raises(PermissionError, match="last active administrator"):
        assign_organization_role(
            seeded_conn,
            actor=platform_admin,
            target_user_id=org_admin.user_id,
            organization_id=DEFAULT_PILOT_ORG_ID,
            role=Role.OPERATOR,
        )
    with pytest.raises(PermissionError, match="last active administrator"):
        revoke_organization_role(
            seeded_conn,
            actor=platform_admin,
            target_user_id=org_admin.user_id,
            organization_id=DEFAULT_PILOT_ORG_ID,
        )
    with pytest.raises(PermissionError, match="last active administrator"):
        deactivate_user(seeded_conn, org_admin.user_id, actor=platform_admin)

    second_admin = create_user(
        seeded_conn,
        actor=platform_admin,
        username="second_org_admin",
        display_name="Second Organization Admin",
        password="SecondAdminPassword#2026",
    )
    assign_organization_role(
        seeded_conn,
        actor=platform_admin,
        target_user_id=second_admin.user_id,
        organization_id=DEFAULT_PILOT_ORG_ID,
        role=Role.ORG_ADMIN,
    )
    assert revoke_organization_role(
        seeded_conn,
        actor=platform_admin,
        target_user_id=org_admin.user_id,
        organization_id=DEFAULT_PILOT_ORG_ID,
    )


def test_management_reads_and_role_changes_obey_organization_scope(seeded_conn):
    platform_admin = create_test_admin_context(seeded_conn)
    org_a_admin = create_test_context(
        seeded_conn, username="scope_org_a_admin", role=Role.ORG_ADMIN
    )
    org_b_user = create_user(
        seeded_conn,
        actor=platform_admin,
        username="scope_org_b_user",
        display_name="Organization B User",
        password="OrgBUserPassword#2026",
    )
    with seeded_conn:
        seeded_conn.execute(
            "INSERT INTO organizations (org_id, slug, name, status) VALUES (?, ?, ?, ?)",
            ("org-b", "org-b", "Organization B", "active"),
        )
    assign_organization_role(
        seeded_conn,
        actor=platform_admin,
        target_user_id=org_b_user.user_id,
        organization_id="org-b",
        role=Role.OPERATOR,
    )

    assert [row["org_id"] for row in list_organizations_for_management(
        seeded_conn, actor=org_a_admin
    )] == [DEFAULT_PILOT_ORG_ID]
    with pytest.raises(PermissionError, match="another organization"):
        list_memberships_for_management(
            seeded_conn, actor=org_a_admin, organization_id="org-b"
        )
    with pytest.raises(PermissionError, match="another organization"):
        assign_organization_role(
            seeded_conn,
            actor=org_a_admin,
            target_user_id=org_b_user.user_id,
            organization_id="org-b",
            role=Role.HUMAN_REVIEWER,
        )


def test_suspended_organization_cannot_manage_accounts(seeded_conn):
    admin = create_test_context(
        seeded_conn, username="suspended_org_admin", role=Role.ORG_ADMIN
    )
    with seeded_conn:
        seeded_conn.execute(
            "UPDATE organizations SET status = 'suspended' WHERE org_id = ?",
            (DEFAULT_PILOT_ORG_ID,),
        )
    with pytest.raises(PermissionError, match="user_manage"):
        list_users_for_management(seeded_conn, actor=admin)
    with pytest.raises(PermissionError, match="user_manage"):
        create_user(
            seeded_conn,
            actor=admin,
            username="suspended_org_new_user",
            display_name="Suspended Org User",
            password="SuspendedOrgPassword#2026",
        )


def test_admin_page_denies_viewer_and_allows_admin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_token_factory
):
    db_path = tmp_path / "admin_page.db"
    conn = initialize_database(db_path)
    conn.close()
    monkeypatch.setenv("HARVESTSHIELD_DB_PATH", str(db_path))
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)

    viewer_token = auth_token_factory(
        db_path, username="admin_page_viewer", role=Role.VIEWER
    )
    viewer_app = AppTest.from_file(
        str(_REPO_ROOT / "pages" / "9_User_Administration.py"), default_timeout=60
    )
    viewer_app.session_state[SESSION_TOKEN_STATE_KEY] = viewer_token
    viewer_app.run(timeout=60)
    assert not viewer_app.exception
    assert any("not authorized to manage users" in item.value.lower() for item in viewer_app.error)
    assert not any("Create user" in item.value for item in viewer_app.subheader)

    admin_token = auth_token_factory(
        db_path, username="admin_page_admin", role=Role.ORG_ADMIN
    )
    admin_app = AppTest.from_file(
        str(_REPO_ROOT / "pages" / "9_User_Administration.py"), default_timeout=60
    )
    admin_app.session_state[SESSION_TOKEN_STATE_KEY] = admin_token
    admin_app.run(timeout=60)
    assert not admin_app.exception
    assert any("Create user" in item.value for item in admin_app.subheader)
    assert not admin_app.dataframe[0].value.empty


def test_org_admin_user_listing_deactivation_activation_and_role_assignment_are_tenant_isolated(
    seeded_conn,
):
    platform_admin = create_test_admin_context(seeded_conn)
    org_a_admin = create_test_context(
        seeded_conn, username="tenant_org_a_admin", role=Role.ORG_ADMIN
    )
    with seeded_conn:
        seeded_conn.execute(
            "INSERT INTO organizations (org_id, slug, name, status) VALUES ('org-b', 'org-b', 'Organization B', 'active')"
        )
    org_b_user = create_user(
        seeded_conn,
        actor=platform_admin,
        username="tenant_org_b_user",
        display_name="Org B Member",
        password="OrgBUserPassword#2026",
    )
    assign_organization_role(
        seeded_conn,
        actor=platform_admin,
        target_user_id=org_b_user.user_id,
        organization_id="org-b",
        role=Role.OPERATOR,
    )
    unassigned_user = create_user(
        seeded_conn,
        actor=platform_admin,
        username="platform_unassigned_user",
        display_name="Unassigned User",
        password="UnassignedPassword#2026",
    )

    # 1. Org A admin creating a user auto-binds them to Org A as VIEWER and lists them.
    org_a_staff = create_user(
        seeded_conn,
        actor=org_a_admin,
        username="tenant_org_a_staff",
        display_name="Org A Staff",
        password="OrgAStaffPassword#2026",
    )
    visible_for_a = {
        row["username"]
        for row in list_users_for_management(seeded_conn, actor=org_a_admin)
    }
    assert "tenant_org_a_admin" in visible_for_a
    assert "tenant_org_a_staff" in visible_for_a
    assert "tenant_org_b_user" not in visible_for_a
    assert "platform_unassigned_user" not in visible_for_a
    assert platform_admin.username not in visible_for_a

    # PLATFORM_ADMIN still sees all users.
    visible_for_platform = {
        row["username"]
        for row in list_users_for_management(seeded_conn, actor=platform_admin)
    }
    assert {
        "tenant_org_a_admin",
        "tenant_org_a_staff",
        "tenant_org_b_user",
        "platform_unassigned_user",
    }.issubset(visible_for_platform)

    # 2. Org A admin cannot deactivate Org B user (zero DB/session mutations).
    with pytest.raises(PermissionError, match="within their organization"):
        deactivate_user(seeded_conn, org_b_user.user_id, actor=org_a_admin)
    assert seeded_conn.execute(
        "SELECT is_active FROM users WHERE user_id = ?", (org_b_user.user_id,)
    ).fetchone()[0] == 1

    # 3. Org A admin cannot reactivate deactivated Org B user (zero DB mutations).
    deactivate_user(seeded_conn, org_b_user.user_id, actor=platform_admin)
    with pytest.raises(PermissionError, match="within their organization"):
        activate_user(seeded_conn, org_b_user.user_id, actor=org_a_admin)
    assert seeded_conn.execute(
        "SELECT is_active FROM users WHERE user_id = ?", (org_b_user.user_id,)
    ).fetchone()[0] == 0

    # 4. Org A admin cannot attach Org B user into Org A (zero membership writes).
    activate_user(seeded_conn, org_b_user.user_id, actor=platform_admin)
    with pytest.raises(PermissionError, match="another organization"):
        assign_organization_role(
            seeded_conn,
            actor=org_a_admin,
            target_user_id=org_b_user.user_id,
            organization_id=DEFAULT_PILOT_ORG_ID,
            role=Role.OPERATOR,
        )
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM organization_memberships WHERE organization_id = ? AND user_id = ?",
        (DEFAULT_PILOT_ORG_ID, org_b_user.user_id),
    ).fetchone()[0] == 0

    # 5. Same-organization administration succeeds (role update, deactivate, reactivate).
    assign_organization_role(
        seeded_conn,
        actor=org_a_admin,
        target_user_id=org_a_staff.user_id,
        organization_id=DEFAULT_PILOT_ORG_ID,
        role=Role.OPERATOR,
    )
    deactivate_user(seeded_conn, org_a_staff.user_id, actor=org_a_admin)
    assert activate_user(seeded_conn, org_a_staff.user_id, actor=org_a_admin) is True

    # 6. Suspended organization denies deactivation/reactivation/role-assignment.
    with seeded_conn:
        seeded_conn.execute(
            "UPDATE organizations SET status = 'suspended' WHERE org_id = ?",
            (DEFAULT_PILOT_ORG_ID,),
        )
    with pytest.raises(PermissionError):
        deactivate_user(seeded_conn, org_a_staff.user_id, actor=org_a_admin)
    with pytest.raises(PermissionError):
        activate_user(seeded_conn, org_a_staff.user_id, actor=org_a_admin)
    with pytest.raises(PermissionError):
        assign_organization_role(
            seeded_conn,
            actor=org_a_admin,
            target_user_id=org_a_staff.user_id,
            organization_id=DEFAULT_PILOT_ORG_ID,
            role=Role.VIEWER,
        )

    # 7. Revoked membership denies management operations.
    with seeded_conn:
        seeded_conn.execute(
            "UPDATE organizations SET status = 'active' WHERE org_id = ?",
            (DEFAULT_PILOT_ORG_ID,),
        )
    assign_organization_role(
        seeded_conn,
        actor=platform_admin,
        target_user_id=org_a_staff.user_id,
        organization_id=DEFAULT_PILOT_ORG_ID,
        role=Role.ORG_ADMIN,
    )
    assert revoke_organization_role(
        seeded_conn,
        actor=platform_admin,
        target_user_id=org_a_admin.user_id,
        organization_id=DEFAULT_PILOT_ORG_ID,
    )
    with pytest.raises(PermissionError):
        list_users_for_management(seeded_conn, actor=org_a_admin)
    with pytest.raises(PermissionError):
        deactivate_user(seeded_conn, org_a_staff.user_id, actor=org_a_admin)


def test_user_administration_page_hides_cross_org_users_from_org_admin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_token_factory
):
    db_path = tmp_path / "admin_isolation.db"
    conn = initialize_database(db_path)
    try:
        platform_admin = create_test_admin_context(conn)
        with conn:
            conn.execute(
                "INSERT INTO organizations (org_id, slug, name, status) VALUES ('org-b', 'org-b', 'Organization B', 'active')"
            )
        org_b_user = create_user(
            conn,
            actor=platform_admin,
            username="ui_secret_org_b_user",
            display_name="Secret Org B User",
            password="OrgBUserPassword#2026",
        )
        assign_organization_role(
            conn,
            actor=platform_admin,
            target_user_id=org_b_user.user_id,
            organization_id="org-b",
            role=Role.OPERATOR,
        )
    finally:
        conn.close()

    monkeypatch.setenv("HARVESTSHIELD_DB_PATH", str(db_path))
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)

    org_a_token = auth_token_factory(
        db_path, username="ui_org_a_admin", role=Role.ORG_ADMIN
    )
    app = AppTest.from_file(
        str(_REPO_ROOT / "pages" / "9_User_Administration.py"), default_timeout=60
    )
    app.session_state[SESSION_TOKEN_STATE_KEY] = org_a_token
    app.run(timeout=60)

    assert not app.exception
    # Dataframes: [0]=Organizations, [1]=Organization memberships, [2]=User accounts.
    users_df = app.dataframe[2].value
    assert "ui_org_a_admin" in users_df["Username"].tolist()
    assert "ui_secret_org_b_user" not in users_df["Username"].tolist()


def test_authorization_denial_audit_events_persist_after_rollback(seeded_conn):
    platform_admin = create_test_admin_context(seeded_conn)
    org_a_admin = create_test_context(
        seeded_conn, username="audit_org_a_admin", role=Role.ORG_ADMIN
    )
    with seeded_conn:
        seeded_conn.execute(
            "INSERT INTO organizations (org_id, slug, name, status) VALUES ('org-b', 'org-b', 'Organization B', 'active')"
        )
    org_b_user = create_user(
        seeded_conn,
        actor=platform_admin,
        username="audit_org_b_user",
        display_name="Audit Org B User",
        password="OrgBUserPassword#2026",
    )
    assign_organization_role(
        seeded_conn,
        actor=platform_admin,
        target_user_id=org_b_user.user_id,
        organization_id="org-b",
        role=Role.OPERATOR,
    )

    def _denial_count() -> int:
        return int(
            seeded_conn.execute(
                "SELECT COUNT(*) FROM auth_events WHERE event_type = 'authorization_denied'"
            ).fetchone()[0]
        )

    assert _denial_count() == 0

    # 1. Cross-org deactivate_user denial persists exactly 1 audit row and makes 0 mutations.
    with pytest.raises(PermissionError):
        deactivate_user(seeded_conn, org_b_user.user_id, actor=org_a_admin)
    assert _denial_count() == 1
    assert seeded_conn.execute(
        "SELECT is_active FROM users WHERE user_id = ?", (org_b_user.user_id,)
    ).fetchone()[0] == 1

    # 2. Cross-org activate_user denial persists exactly 1 audit row and makes 0 mutations.
    deactivate_user(seeded_conn, org_b_user.user_id, actor=platform_admin)
    with pytest.raises(PermissionError):
        activate_user(seeded_conn, org_b_user.user_id, actor=org_a_admin)
    assert _denial_count() == 2
    assert seeded_conn.execute(
        "SELECT is_active FROM users WHERE user_id = ?", (org_b_user.user_id,)
    ).fetchone()[0] == 0

    # 3. Cross-org assign_organization_role denial persists exactly 1 audit row and makes 0 mutations.
    activate_user(seeded_conn, org_b_user.user_id, actor=platform_admin)
    with pytest.raises(PermissionError):
        assign_organization_role(
            seeded_conn,
            actor=org_a_admin,
            target_user_id=org_b_user.user_id,
            organization_id=DEFAULT_PILOT_ORG_ID,
            role=Role.OPERATOR,
        )
    assert _denial_count() == 3
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM organization_memberships WHERE organization_id = ? AND user_id = ?",
        (DEFAULT_PILOT_ORG_ID, org_b_user.user_id),
    ).fetchone()[0] == 0

    # 4. Last-admin revoke_organization_role denial persists exactly 1 audit row and preserves membership.
    with pytest.raises(PermissionError, match="last active administrator"):
        revoke_organization_role(
            seeded_conn,
            actor=platform_admin,
            target_user_id=org_a_admin.user_id,
            organization_id=DEFAULT_PILOT_ORG_ID,
        )
    assert _denial_count() == 4
    assert seeded_conn.execute(
        "SELECT status FROM organization_memberships WHERE organization_id = ? AND user_id = ?",
        (DEFAULT_PILOT_ORG_ID, org_a_admin.user_id),
    ).fetchone()[0] == "active"
