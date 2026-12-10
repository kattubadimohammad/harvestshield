"""Human review workflow safeguards and persistence tests."""

from __future__ import annotations

import json
from argon2 import PasswordHasher, Type

import pytest

from authz_test_utils import create_test_admin_context, create_test_context
from harvestshield.auth import authenticate_user, create_user, get_user_by_username
from harvestshield.authz import Role
from harvestshield.authz import assign_organization_role, resolve_authorization_context
from harvestshield.integrations.vision.models import HumanQualityReview
from harvestshield.integrations.vision.repository import (
    apply_human_vision_review,
    get_batch_vision_audit,
)


def _pending_batch(conn, organization_id, batch_id="review_batch"):
    payload = {
        "assessment": {
            "human_review_required": False,
            "crop_match_status": "matched",
            "raw_assessment": {"defect_severity": "none"},
        },
        "q_eff_proposal": {"auto_apply_blocked": False, "proposed_q_eff": 0.82},
    }
    conn.execute(
        """
        INSERT INTO harvest_batches (
            organization_id, batch_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
            origin_label, origin_lat, origin_lon, ai_assessment_id,
            ai_quality_factor, ai_defect_severity, ai_assessment_json,
            human_review_status, effective_quality_factor
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_review', ?)
        """,
        (
            organization_id, batch_id, "tomato_firm_ripe", "Review lot",
            "2026-12-01T08:00:00+05:30", 10.0, "Kolar, Karnataka",
            13.1367, 78.1292, "assessment-review-001", 0.82, "none",
            json.dumps(payload), 1.0,
        ),
    )
    conn.commit()


def _review(decision, q=0.82, defect="none"):
    return HumanQualityReview(
        reviewer_id="reviewer-01",
        decision=decision,
        effective_quality_factor=q,
        defect_severity=defect,
        notes="Reviewed visible produce evidence.",
        reviewed_at="2026-12-01T12:00:00+00:00",
    )


def test_accept_unmodified_applies_proposal_and_records_reviewer(seeded_conn):
    actor = create_test_context(seeded_conn, username="human_reviewer", role=Role.HUMAN_REVIEWER)
    _pending_batch(seeded_conn, actor.organization_id)
    apply_human_vision_review(
        seeded_conn, actor=actor, batch_id="review_batch",
        review=_review("accept_unmodified"),
    )
    audit = get_batch_vision_audit(seeded_conn, "review_batch", actor=actor)
    assert audit["human_review_status"] == "accepted_unmodified"
    assert audit["effective_quality_factor"] == pytest.approx(0.82)
    assert audit["human_override_used"] == 0
    assert audit["human_reviewer_id"] == "human_reviewer"
    assert audit["human_reviewed_at"] == "2026-12-01T12:00:00+00:00"
    assert audit["is_eligible_for_dispatch"] is True


def test_manual_override_applies_reviewer_values(seeded_conn):
    actor = create_test_context(seeded_conn, username="human_reviewer", role=Role.HUMAN_REVIEWER)
    _pending_batch(seeded_conn, actor.organization_id)
    apply_human_vision_review(
        seeded_conn, actor=actor, batch_id="review_batch",
        review=_review("manual_override", q=0.68, defect="moderate"),
    )
    audit = get_batch_vision_audit(seeded_conn, "review_batch", actor=actor)
    assert audit["human_review_status"] == "manually_overridden"
    assert audit["effective_quality_factor"] == pytest.approx(0.68)
    assert audit["ai_defect_severity"] == "moderate"
    assert audit["human_override_used"] == 1


def test_rejection_records_decision_without_applying_proposed_quality(seeded_conn):
    actor = create_test_context(seeded_conn, username="human_reviewer", role=Role.HUMAN_REVIEWER)
    _pending_batch(seeded_conn, actor.organization_id)
    apply_human_vision_review(
        seeded_conn, actor=actor, batch_id="review_batch",
        review=_review("reject_mismatch_or_invalid"),
    )
    audit = get_batch_vision_audit(seeded_conn, "review_batch", actor=actor)
    assert audit["human_review_status"] == "rejected_mismatch_or_invalid"
    assert audit["ai_quality_factor"] == pytest.approx(0.82)
    assert audit["effective_quality_factor"] == pytest.approx(1.0)
    assert audit["human_override_used"] == 0
    assert audit["is_eligible_for_dispatch"] is False
    assert audit["dispatch_ineligible_reason"] == "REJECTED_VISION_ASSESSMENT"


def test_review_cannot_be_overwritten_after_first_decision(seeded_conn):
    actor = create_test_context(seeded_conn, username="human_reviewer", role=Role.HUMAN_REVIEWER)
    _pending_batch(seeded_conn, actor.organization_id)
    apply_human_vision_review(
        seeded_conn, actor=actor, batch_id="review_batch",
        review=_review("accept_unmodified"),
    )
    with pytest.raises(ValueError, match="already been reviewed"):
        apply_human_vision_review(
            seeded_conn, actor=actor, batch_id="review_batch",
            review=_review("manual_override", q=0.60, defect="severe"),
        )


def test_operator_cannot_approve_review(seeded_conn):
    actor = create_test_context(seeded_conn, username="review_operator", role=Role.OPERATOR)
    _pending_batch(seeded_conn, actor.organization_id)

    with pytest.raises(PermissionError, match="human_review_decide"):
        apply_human_vision_review(
            seeded_conn,
            actor=actor,
            batch_id="review_batch",
            review=_review("accept_unmodified"),
        )

    assert seeded_conn.execute(
        "SELECT human_review_status FROM harvest_batches WHERE batch_id = 'review_batch'"
    ).fetchone()[0] == "pending_review"
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM auth_events WHERE event_type = 'authorization_denied'"
    ).fetchone()[0] == 1


def test_cross_org_review_denial_makes_no_database_changes(seeded_conn):
    actor_a = create_test_context(
        seeded_conn, username="human_reviewer_a", role=Role.HUMAN_REVIEWER
    )
    _pending_batch(seeded_conn, actor_a.organization_id, batch_id="review_batch_a")

    admin = create_test_admin_context(seeded_conn)
    org_b = "org-b-review"
    seeded_conn.execute(
        """
        INSERT INTO organizations (org_id, slug, name, status)
        VALUES (?, ?, ?, 'active')
        """,
        (org_b, org_b, "Review Org B"),
    )
    seeded_conn.commit()
    user = get_user_by_username(seeded_conn, "human_reviewer_b")
    hasher = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1, type=Type.ID)
    if user is None:
        user = create_user(
            seeded_conn,
            actor=admin,
            username="human_reviewer_b",
            display_name="Human Reviewer B",
            password="ReviewTenantPass#2026",
            hasher=hasher,
        )
    auth = authenticate_user(
        seeded_conn,
        username="human_reviewer_b",
        password="ReviewTenantPass#2026",
        hasher=hasher,
    )
    assert auth.session is not None
    assign_organization_role(
        seeded_conn,
        actor=admin,
        target_user_id=user.user_id,
        organization_id=org_b,
        role=Role.HUMAN_REVIEWER,
    )
    actor_b = resolve_authorization_context(
        seeded_conn, auth.session, organization_id=org_b
    )
    assert actor_b is not None

    before_status = seeded_conn.execute(
        "SELECT human_review_status FROM harvest_batches WHERE batch_id = 'review_batch_a'"
    ).fetchone()[0]
    before_count = seeded_conn.execute(
        "SELECT COUNT(*) FROM harvest_batches WHERE batch_id = 'review_batch_a'"
    ).fetchone()[0]
    with pytest.raises(KeyError, match="Batch not found"):
        apply_human_vision_review(
            seeded_conn,
            actor=actor_b,
            batch_id="review_batch_a",
            review=_review("accept_unmodified"),
        )
    assert seeded_conn.execute(
        "SELECT human_review_status FROM harvest_batches WHERE batch_id = 'review_batch_a'"
    ).fetchone()[0] == before_status
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM harvest_batches WHERE batch_id = 'review_batch_a'"
    ).fetchone()[0] == before_count


def test_review_revoked_suspended_and_platform_admin_fail_closed(seeded_conn):
    actor = create_test_context(
        seeded_conn, username="human_reviewer_denied", role=Role.HUMAN_REVIEWER
    )
    _pending_batch(seeded_conn, actor.organization_id, batch_id="review_denied")

    seeded_conn.execute(
        "UPDATE organization_memberships SET status = 'revoked' "
        "WHERE organization_id = ? AND user_id = ?",
        (actor.organization_id, actor.user_id),
    )
    seeded_conn.commit()
    with pytest.raises(PermissionError):
        apply_human_vision_review(
            seeded_conn,
            actor=actor,
            batch_id="review_denied",
            review=_review("accept_unmodified"),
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
        apply_human_vision_review(
            seeded_conn,
            actor=actor,
            batch_id="review_denied",
            review=_review("accept_unmodified"),
        )

    admin = create_test_admin_context(seeded_conn)
    with pytest.raises(PermissionError):
        apply_human_vision_review(
            seeded_conn,
            actor=admin,
            batch_id="review_denied",
            review=_review("accept_unmodified"),
        )

    assert seeded_conn.execute(
        "SELECT human_review_status FROM harvest_batches WHERE batch_id = 'review_denied'"
    ).fetchone()[0] == "pending_review"
