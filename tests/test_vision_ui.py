"""Tests for batch-linked vision assessment persistence."""

from __future__ import annotations

import sqlite3
from unittest.mock import Mock

import pytest

from authz_test_utils import create_test_admin_context, create_test_context
from argon2 import PasswordHasher, Type
from harvestshield.auth import authenticate_user, create_user, get_user_by_username
from harvestshield.authz import Role
from harvestshield.authz import assign_organization_role, resolve_authorization_context
from harvestshield.integrations.vision.models import (
    GeminiVisionRawAssessment,
    ValidatedVisionAssessment,
)
from harvestshield.integrations.vision.q_eff_mapper import QEffProposal
from harvestshield.ui.vision import (
    assess_and_persist_vision_for_batch,
    list_batches_pending_vision,
    persist_vision_assessment_for_batch,
)


def _assessment(batch_id: str = "batch_vision_ui") -> ValidatedVisionAssessment:
    raw = GeminiVisionRawAssessment(
        is_produce_image=True,
        identified_crop_name="Tomato",
        crop_identification_confidence=0.92,
        visible_observations=["Red surface visible on the top layer."],
        maturity_indicator="Red",
        maturity_confidence=0.88,
        defect_severity="low",
        visible_defect_indicators=[],
        defect_confidence=0.80,
        visual_quality_category="moderate_visual_wear",
        overall_confidence=0.86,
        image_limitations=["Only the visible top layer can be assessed."],
    )
    return ValidatedVisionAssessment(
        assessment_id="assessment-ui-001",
        batch_id=batch_id,
        selected_crop_id="tomato_firm_ripe",
        selected_crop_name="Tomato (Firm Ripe)",
        model_name="gemini-2.5-flash",
        model_version="gemini-2.5-flash-001",
        assessed_at="2026-12-01T12:00:00+00:00",
        image_sha256="a" * 64,
        image_reference="ephemeral-ref:aaaaaaaaaaaaaaaa",
        raw_assessment=raw,
        crop_match_status="matched",
        maturity_validation_status="supported",
        validated_ripeness_stage="ripe",
        human_review_required=True,
        human_review_recommendation="MANDATORY_HUMAN_REVIEW",
    )


def _proposal() -> QEffProposal:
    return QEffProposal(
        proposed_q_eff=0.75,
        auto_apply_blocked=True,
        block_reasons=("MANDATORY_HUMAN_REVIEW",),
        mapping_rationale="Test-only uncalibrated heuristic.",
    )


def _insert_batch(
    conn: sqlite3.Connection,
    organization_id: str,
    batch_id: str = "batch_vision_ui",
) -> None:
    conn.execute(
        """
        INSERT INTO harvest_batches (
            organization_id, batch_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
            origin_label, origin_lat, origin_lon, effective_quality_factor
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            organization_id,
            batch_id,
            "tomato_firm_ripe",
            "Test tomato lot",
            "2026-12-01T08:00:00+05:30",
            10.0,
            "Kolar, Karnataka",
            13.1367,
            78.1292,
            1.0,
        ),
    )
    conn.commit()


def test_persist_assessment_attaches_to_existing_batch_and_keeps_review_pending(seeded_conn):
    actor = create_test_context(seeded_conn, username="vision_operator", role=Role.OPERATOR)
    _insert_batch(seeded_conn, actor.organization_id)
    assert len(list_batches_pending_vision(seeded_conn, actor=actor)) == 1

    persist_vision_assessment_for_batch(
        seeded_conn,
        actor=actor,
        batch_id="batch_vision_ui",
        assessment=_assessment(),
        proposal=_proposal(),
    )
    with pytest.raises(ValueError, match="not found or already"):
        persist_vision_assessment_for_batch(
            seeded_conn,
            actor=actor,
            batch_id="batch_vision_ui",
            assessment=_assessment(),
            proposal=_proposal(),
        )

    row = seeded_conn.execute(
        """
        SELECT ai_assessment_id, ai_quality_factor, human_review_status,
               effective_quality_factor, human_reviewer_id, image_sha256
        FROM harvest_batches WHERE batch_id = ?
        """,
        ("batch_vision_ui",),
    ).fetchone()
    assert row["ai_assessment_id"] == "assessment-ui-001"
    assert row["ai_quality_factor"] == pytest.approx(0.75)
    assert row["human_review_status"] == "pending_review"
    assert row["effective_quality_factor"] == pytest.approx(1.0)
    assert row["human_reviewer_id"] is None
    assert row["image_sha256"] == "a" * 64
    assert list_batches_pending_vision(seeded_conn, actor=actor) == []


def test_persist_assessment_rejects_wrong_batch_or_duplicate(seeded_conn):
    actor = create_test_context(seeded_conn, username="vision_operator", role=Role.OPERATOR)
    _insert_batch(seeded_conn, actor.organization_id)

    # Existing batch, but assessment references a different batch.
    with pytest.raises(ValueError, match="does not match"):
        persist_vision_assessment_for_batch(
            seeded_conn,
            actor=actor,
            batch_id="batch_vision_ui",
            assessment=_assessment(batch_id="another_batch"),
            proposal=_proposal(),
        )

    # Correct batch and assessment should succeed.
    persist_vision_assessment_for_batch(
        seeded_conn,
        actor=actor,
        batch_id="batch_vision_ui",
        assessment=_assessment(),
        proposal=_proposal(),
    )


def test_unauthorized_assessment_is_rejected_before_gemini_or_database_write(seeded_conn):
    from unittest.mock import Mock

    actor = create_test_context(seeded_conn, username="vision_viewer", role=Role.VIEWER)
    client = Mock()

    with pytest.raises(PermissionError, match="vision_assess"):
        assess_and_persist_vision_for_batch(
            seeded_conn,
            actor=actor,
            batch_id="missing-batch",
            image_intake=Mock(),
            selected_profile=Mock(),
            client=client,
        )

    client.assess_produce_image.assert_not_called()
    assert seeded_conn.execute("SELECT COUNT(*) FROM harvest_batches").fetchone()[0] == 0
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM auth_events WHERE event_type = 'authorization_denied'"
    ).fetchone()[0] == 1


def test_cross_org_assessment_denied_before_gemini(seeded_conn):
    actor_a = create_test_context(
        seeded_conn, username="vision_operator_a", role=Role.OPERATOR
    )
    _insert_batch(seeded_conn, actor_a.organization_id, "batch_vision_a")

    admin = create_test_admin_context(seeded_conn)
    org_b = "org-b-vision"
    seeded_conn.execute(
        """
        INSERT INTO organizations (org_id, slug, name, status)
        VALUES (?, ?, ?, 'active')
        """,
        (org_b, org_b, "Vision Org B"),
    )
    seeded_conn.commit()
    user = get_user_by_username(seeded_conn, "vision_operator_b")
    hasher = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1, type=Type.ID)
    if user is None:
        user = create_user(
            seeded_conn,
            actor=admin,
            username="vision_operator_b",
            display_name="Vision Operator B",
            password="VisionTenantPass#2026",
            hasher=hasher,
        )
    auth = authenticate_user(
        seeded_conn,
        username="vision_operator_b",
        password="VisionTenantPass#2026",
        hasher=hasher,
    )
    assert auth.session is not None
    assign_organization_role(
        seeded_conn,
        actor=admin,
        target_user_id=user.user_id,
        organization_id=org_b,
        role=Role.OPERATOR,
    )
    actor_b = resolve_authorization_context(
        seeded_conn, auth.session, organization_id=org_b
    )
    assert actor_b is not None

    client = Mock()
    before = seeded_conn.execute(
        "SELECT COUNT(*) FROM harvest_batches WHERE batch_id = 'batch_vision_a'"
    ).fetchone()[0]
    with pytest.raises(KeyError, match="Batch not found"):
        assess_and_persist_vision_for_batch(
            seeded_conn,
            actor=actor_b,
            batch_id="batch_vision_a",
            image_intake=Mock(),
            selected_profile=Mock(),
            client=client,
        )
    client.assess_produce_image.assert_not_called()
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM harvest_batches WHERE batch_id = 'batch_vision_a'"
    ).fetchone()[0] == before


def test_assessment_revoked_suspended_and_platform_admin_fail_closed(seeded_conn):
    actor = create_test_context(
        seeded_conn, username="vision_denied", role=Role.OPERATOR
    )
    _insert_batch(seeded_conn, actor.organization_id, "batch_vision_denied")
    client = Mock()

    seeded_conn.execute(
        "UPDATE organization_memberships SET status = 'revoked' "
        "WHERE organization_id = ? AND user_id = ?",
        (actor.organization_id, actor.user_id),
    )
    seeded_conn.commit()
    with pytest.raises(PermissionError):
        assess_and_persist_vision_for_batch(
            seeded_conn,
            actor=actor,
            batch_id="batch_vision_denied",
            image_intake=Mock(),
            selected_profile=Mock(),
            client=client,
        )

    seeded_conn.execute(
        "UPDATE organization_memberships SET status = 'active' "
        "WHERE organization_id = ? AND user_id = ?",
        (actor.organization_id, actor.user_id),
    )
    seeded_conn.execute(
        "UPDATE organizations SET status = 'suspended' WHERE org_id = ?",
        (actor.organization_id,),
    )
    seeded_conn.commit()
    with pytest.raises(PermissionError):
        assess_and_persist_vision_for_batch(
            seeded_conn,
            actor=actor,
            batch_id="batch_vision_denied",
            image_intake=Mock(),
            selected_profile=Mock(),
            client=client,
        )

    admin = create_test_admin_context(seeded_conn)
    with pytest.raises(PermissionError):
        assess_and_persist_vision_for_batch(
            seeded_conn,
            actor=admin,
            batch_id="batch_vision_denied",
            image_intake=Mock(),
            selected_profile=Mock(),
            client=client,
        )

    client.assess_produce_image.assert_not_called()
