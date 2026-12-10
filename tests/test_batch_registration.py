"""Tests for the validated Streamlit batch-registration adapter."""

from datetime import datetime, timezone

import pytest
from argon2 import PasswordHasher, Type

from authz_test_utils import create_test_context
from authz_test_utils import create_test_admin_context
from harvestshield.auth import (
    authenticate_user,
    create_user,
    get_user_by_username,
)
from harvestshield.authz import Role
from harvestshield.authz import assign_organization_role, resolve_authorization_context
from harvestshield.db.schema import initialize_database
from harvestshield.domain.crop_registry import CropRegistry
from harvestshield.ui.batches import (
    BatchRegistrationError,
    get_batch,
    list_batches,
    register_batch,
)


def test_register_batch_persists_once_with_pending_review(tmp_path):
    conn = initialize_database(tmp_path / "batch.db")
    try:
        actor = create_test_context(conn, username="batch_operator", role=Role.OPERATOR)
        CropRegistry.seed_defaults(conn)
        batch_id = register_batch(
            conn,
            actor=actor,
            crop_id="tomato_mature_green",
            batch_label="Kolar lot 01",
            harvest_timestamp=datetime(2026, 12, 1, 8, tzinfo=timezone.utc).isoformat(),
            initial_weight_kg=120,
            origin_label="Kolar, Karnataka",
            origin_lat=13.1367,
            origin_lon=78.1292,
        )
        row = conn.execute(
            "SELECT * FROM harvest_batches WHERE batch_id = ?", (batch_id,)
        ).fetchone()
        assert row is not None
        assert row["organization_id"] == actor.organization_id
        assert row["initial_weight_kg"] == 120
        assert row["human_review_status"] == "pending_review"
        assert row["effective_quality_factor"] == 1.0
        assert conn.execute("SELECT COUNT(*) FROM harvest_batches").fetchone()[0] == 1
    finally:
        conn.close()


def test_viewer_cannot_register_batch(tmp_path):
    conn = initialize_database(tmp_path / "viewer.db")
    try:
        actor = create_test_context(conn, username="batch_viewer", role=Role.VIEWER)
        CropRegistry.seed_defaults(conn)
        with pytest.raises(PermissionError, match="batch_register"):
            register_batch(
                conn,
                actor=actor,
                crop_id="tomato_mature_green",
                batch_label="Viewer lot",
                harvest_timestamp=datetime(2026, 12, 1, 8, tzinfo=timezone.utc).isoformat(),
                initial_weight_kg=10,
                origin_label="Kolar",
                origin_lat=13.1,
                origin_lon=78.1,
            )
        assert conn.execute("SELECT COUNT(*) FROM harvest_batches").fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM auth_events WHERE event_type = 'authorization_denied'"
        ).fetchone()[0] == 1
    finally:
        conn.close()


@pytest.mark.parametrize(
    "overrides",
    [
        {"batch_label": "   "},
        {"origin_label": " "},
        {"initial_weight_kg": 0},
        {"origin_lat": 91},
        {"origin_lon": 181},
    ],
)
def test_invalid_batch_is_rejected_without_persisting(tmp_path, overrides):
    conn = initialize_database(tmp_path / "invalid.db")
    try:
        actor = create_test_context(conn, username="batch_operator", role=Role.OPERATOR)
        CropRegistry.seed_defaults(conn)
        values = {
            "crop_id": "tomato_mature_green",
            "batch_label": "Valid batch",
            "harvest_timestamp": datetime(2026, 12, 1, 8, tzinfo=timezone.utc).isoformat(),
            "initial_weight_kg": 10,
            "origin_label": "Kolar",
            "origin_lat": 13.1,
            "origin_lon": 78.1,
        }
        values.update(overrides)
        with pytest.raises(BatchRegistrationError):
            register_batch(conn, actor=actor, **values)
        assert conn.execute("SELECT COUNT(*) FROM harvest_batches").fetchone()[0] == 0
    finally:
        conn.close()


def test_register_batch_rejects_naive_timestamp(tmp_path):
    conn = initialize_database(tmp_path / "naive.db")
    try:
        actor = create_test_context(conn, username="batch_operator", role=Role.OPERATOR)
        CropRegistry.seed_defaults(conn)
        with pytest.raises(BatchRegistrationError):
            register_batch(
                conn,
                actor=actor,
                crop_id="tomato_mature_green",
                batch_label="Kolar lot",
                harvest_timestamp="2026-12-01T08:00:00",
                initial_weight_kg=10,
                origin_label="Kolar",
                origin_lat=13.1,
                origin_lon=78.1,
            )
        assert conn.execute("SELECT COUNT(*) FROM harvest_batches").fetchone()[0] == 0
    finally:
        conn.close()


_TEST_PASSWORD = "TenantScopeTest#2026"
_TEST_HASHER = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1, type=Type.ID)


def _create_org_actor(conn, *, username: str, organization_id: str, role: Role):
    conn.execute(
        """
        INSERT INTO organizations (org_id, slug, name, status)
        VALUES (?, ?, ?, 'active')
        ON CONFLICT (org_id) DO UPDATE SET status = 'active'
        """,
        (organization_id, organization_id, organization_id),
    )
    conn.commit()
    admin = create_test_admin_context(conn)
    user = get_user_by_username(conn, username)
    if user is None:
        user = create_user(
            conn,
            actor=admin,
            username=username,
            display_name=username,
            password=_TEST_PASSWORD,
            hasher=_TEST_HASHER,
        )
    auth = authenticate_user(
        conn,
        username=username,
        password=_TEST_PASSWORD,
        hasher=_TEST_HASHER,
    )
    assert auth.session is not None
    assign_organization_role(
        conn,
        actor=admin,
        target_user_id=user.user_id,
        organization_id=organization_id,
        role=role,
    )
    actor = resolve_authorization_context(
        conn,
        auth.session,
        organization_id=organization_id,
    )
    assert actor is not None
    return actor


def test_batch_reads_are_scoped_by_persisted_org_and_guessed_ids_are_denied(tmp_path):
    conn = initialize_database(tmp_path / "tenant_reads.db")
    try:
        CropRegistry.seed_defaults(conn)
        actor_a = _create_org_actor(
            conn, username="tenant_a", organization_id="pilot-default", role=Role.OPERATOR
        )
        actor_b = _create_org_actor(
            conn, username="tenant_b", organization_id="org-b", role=Role.OPERATOR
        )
        batch_a = register_batch(
            conn,
            actor=actor_a,
            crop_id="tomato_mature_green",
            batch_label="Tenant A lot",
            harvest_timestamp="2026-12-01T08:00:00+05:30",
            initial_weight_kg=100,
            origin_label="A origin",
            origin_lat=13.1,
            origin_lon=78.1,
        )
        batch_b = register_batch(
            conn,
            actor=actor_b,
            crop_id="tomato_mature_green",
            batch_label="Tenant B lot",
            harvest_timestamp="2026-12-01T09:00:00+05:30",
            initial_weight_kg=100,
            origin_label="B origin",
            origin_lat=13.2,
            origin_lon=78.2,
        )

        listed_a = list_batches(conn, actor=actor_a)
        listed_b = list_batches(conn, actor=actor_b)
        assert {row["batch_id"] for row in listed_a} == {batch_a}
        assert {row["batch_id"] for row in listed_b} == {batch_b}
        assert get_batch(conn, actor=actor_a, batch_id=batch_a)["batch_id"] == batch_a
        assert get_batch(conn, actor=actor_b, batch_id=batch_b)["batch_id"] == batch_b

        before = conn.execute("SELECT COUNT(*) FROM harvest_batches").fetchone()[0]
        with pytest.raises(KeyError, match="Batch not found"):
            get_batch(conn, actor=actor_a, batch_id=batch_b)
        with pytest.raises(KeyError, match="Batch not found"):
            get_batch(conn, actor=actor_b, batch_id=batch_a)
        assert conn.execute("SELECT COUNT(*) FROM harvest_batches").fetchone()[0] == before
    finally:
        conn.close()


def test_batch_reads_fail_closed_for_missing_revoked_suspended_and_platform_admin(tmp_path):
    conn = initialize_database(tmp_path / "tenant_denials.db")
    try:
        CropRegistry.seed_defaults(conn)
        actor = _create_org_actor(
            conn, username="tenant_denied", organization_id="pilot-default", role=Role.OPERATOR
        )

        with pytest.raises(PermissionError, match="missing required permission"):
            list_batches(conn, actor=None)

        admin = create_test_admin_context(conn)
        with pytest.raises(PermissionError, match="active organization membership"):
            list_batches(conn, actor=admin)

        conn.execute(
            "UPDATE organization_memberships SET status = 'revoked' "
            "WHERE organization_id = ? AND user_id = ?",
            (actor.organization_id, actor.user_id),
        )
        conn.commit()
        with pytest.raises(PermissionError):
            list_batches(conn, actor=actor)

        conn.execute(
            "UPDATE organization_memberships SET status = 'active' "
            "WHERE organization_id = ? AND user_id = ?",
            (actor.organization_id, actor.user_id),
        )
        conn.execute(
            "UPDATE organizations SET status = 'suspended' WHERE org_id = ?",
            (actor.organization_id,),
        )
        conn.commit()
        with pytest.raises(PermissionError):
            list_batches(conn, actor=actor)

        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()
