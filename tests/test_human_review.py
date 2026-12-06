"""Human review workflow safeguards and persistence tests."""

from __future__ import annotations

import json

import pytest

from harvestshield.integrations.vision.models import HumanQualityReview
from harvestshield.integrations.vision.repository import (
    apply_human_vision_review,
    get_batch_vision_audit,
)


def _pending_batch(conn, batch_id="review_batch"):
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
            batch_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
            origin_label, origin_lat, origin_lon, ai_assessment_id,
            ai_quality_factor, ai_defect_severity, ai_assessment_json,
            human_review_status, effective_quality_factor
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_review', ?)
        """,
        (
            batch_id, "tomato_firm_ripe", "Review lot",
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
    _pending_batch(seeded_conn)
    apply_human_vision_review(
        seeded_conn, batch_id="review_batch",
        review=_review("accept_unmodified"),
    )
    audit = get_batch_vision_audit(seeded_conn, "review_batch")
    assert audit["human_review_status"] == "accepted_unmodified"
    assert audit["effective_quality_factor"] == pytest.approx(0.82)
    assert audit["human_override_used"] == 0
    assert audit["human_reviewer_id"] == "reviewer-01"
    assert audit["human_reviewed_at"] == "2026-12-01T12:00:00+00:00"
    assert audit["is_eligible_for_dispatch"] is True


def test_manual_override_applies_reviewer_values(seeded_conn):
    _pending_batch(seeded_conn)
    apply_human_vision_review(
        seeded_conn, batch_id="review_batch",
        review=_review("manual_override", q=0.68, defect="moderate"),
    )
    audit = get_batch_vision_audit(seeded_conn, "review_batch")
    assert audit["human_review_status"] == "manually_overridden"
    assert audit["effective_quality_factor"] == pytest.approx(0.68)
    assert audit["ai_defect_severity"] == "moderate"
    assert audit["human_override_used"] == 1


def test_rejection_records_decision_without_applying_proposed_quality(seeded_conn):
    _pending_batch(seeded_conn)
    apply_human_vision_review(
        seeded_conn, batch_id="review_batch",
        review=_review("reject_mismatch_or_invalid"),
    )
    audit = get_batch_vision_audit(seeded_conn, "review_batch")
    assert audit["human_review_status"] == "rejected_mismatch_or_invalid"
    assert audit["ai_quality_factor"] == pytest.approx(0.82)
    assert audit["effective_quality_factor"] == pytest.approx(1.0)
    assert audit["human_override_used"] == 0
    assert audit["is_eligible_for_dispatch"] is False
    assert audit["dispatch_ineligible_reason"] == "REJECTED_VISION_ASSESSMENT"


def test_review_cannot_be_overwritten_after_first_decision(seeded_conn):
    _pending_batch(seeded_conn)
    apply_human_vision_review(
        seeded_conn, batch_id="review_batch",
        review=_review("accept_unmodified"),
    )
    with pytest.raises(ValueError, match="already been reviewed"):
        apply_human_vision_review(
            seeded_conn, batch_id="review_batch",
            review=_review("manual_override", q=0.60, defect="severe"),
        )
