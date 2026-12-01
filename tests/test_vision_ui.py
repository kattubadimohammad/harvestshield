"""Tests for batch-linked vision assessment persistence."""

from __future__ import annotations

import sqlite3

import pytest

from harvestshield.integrations.vision.models import (
    GeminiVisionRawAssessment,
    ValidatedVisionAssessment,
)
from harvestshield.integrations.vision.q_eff_mapper import QEffProposal
from harvestshield.ui.vision import list_batches_pending_vision, persist_vision_assessment_for_batch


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


def _insert_batch(conn: sqlite3.Connection, batch_id: str = "batch_vision_ui") -> None:
    conn.execute(
        """
        INSERT INTO harvest_batches (
            batch_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
            origin_label, origin_lat, origin_lon, effective_quality_factor
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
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
    _insert_batch(seeded_conn)
    assert len(list_batches_pending_vision(seeded_conn)) == 1

    persist_vision_assessment_for_batch(
        seeded_conn,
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
    assert list_batches_pending_vision(seeded_conn) == []


def test_persist_assessment_rejects_wrong_batch_or_duplicate(seeded_conn):
    _insert_batch(seeded_conn)
    with pytest.raises(ValueError, match="does not match"):
        persist_vision_assessment_for_batch(
            seeded_conn,
            batch_id="another_batch",
            assessment=_assessment(),
            proposal=_proposal(),
        )

    persist_vision_assessment_for_batch(
        seeded_conn,
        batch_id="batch_vision_ui",
        assessment=_assessment(),
        proposal=_proposal(),
    )
    with pytest.raises(ValueError, match="not found or already"):
        persist_vision_assessment_for_batch(
            seeded_conn,
            batch_id="batch_vision_ui",
            assessment=_assessment(),
            proposal=_proposal(),
        )
