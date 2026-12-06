"""Streamlit-facing helpers for batch-linked Gemini Vision assessments."""

from __future__ import annotations

import json
from typing import Any

from harvestshield.db.connection import execute_backend_sql
from harvestshield.integrations.vision.models import ValidatedVisionAssessment
from harvestshield.integrations.vision.q_eff_mapper import QEffProposal


def list_batches_pending_vision(conn: Any) -> list[dict[str, Any]]:
    """Return registered batches that do not yet have a persisted vision assessment."""
    rows = conn.execute(
        """
        SELECT batch_id, batch_label, crop_id, harvest_timestamp,
               initial_weight_kg, origin_label, human_review_status
        FROM harvest_batches
        WHERE ai_assessment_id IS NULL
        ORDER BY created_at DESC, batch_label ASC
        """
    ).fetchall()
    return [dict(row) for row in rows]


def persist_vision_assessment_for_batch(
    conn: Any,
    *,
    batch_id: str,
    assessment: ValidatedVisionAssessment,
    proposal: QEffProposal,
) -> None:
    """Attach one validated assessment to an existing registered batch without approving it."""
    if assessment.batch_id != batch_id:
        raise ValueError("Assessment batch_id does not match the selected registered batch.")

    audit_payload = {
        "raw_image_stored": False,
        "assessment": assessment.model_dump(),
        "q_eff_proposal": proposal.model_dump(),
    }
    params = (
        assessment.image_sha256,
        assessment.image_reference,
        assessment.assessment_id,
        assessment.raw_assessment.identified_crop_name,
        assessment.model_name,
        assessment.model_version,
        assessment.assessed_at,
        assessment.validated_ripeness_stage,
        assessment.raw_assessment.defect_severity,
        proposal.proposed_q_eff,
        assessment.raw_assessment.overall_confidence,
        json.dumps(list(assessment.uncertainty_flags)),
        json.dumps(audit_payload, sort_keys=True),
        batch_id,
    )
    with conn:
        cursor = execute_backend_sql(
            conn,
            sqlite_sql="""
            UPDATE harvest_batches
            SET image_sha256 = ?,
                image_reference = ?,
                ai_assessment_id = ?,
                ai_identified_crop = ?,
                ai_model_name = ?,
                ai_model_version = ?,
                ai_assessed_at = ?,
                ai_ripeness_stage = ?,
                ai_defect_severity = ?,
                ai_quality_factor = ?,
                ai_confidence = ?,
                ai_uncertainty_flags_json = ?,
                ai_assessment_json = ?,
                human_review_status = 'pending_review',
                human_reviewer_id = NULL,
                human_review_notes = NULL,
                human_reviewed_at = NULL,
                human_override_used = 0
            WHERE batch_id = ? AND ai_assessment_id IS NULL
            """,
            postgres_sql="""
            UPDATE harvest_batches
            SET image_sha256 = %s,
                image_reference = %s,
                ai_assessment_id = %s,
                ai_identified_crop = %s,
                ai_model_name = %s,
                ai_model_version = %s,
                ai_assessed_at = %s,
                ai_ripeness_stage = %s,
                ai_defect_severity = %s,
                ai_quality_factor = %s,
                ai_confidence = %s,
                ai_uncertainty_flags_json = %s,
                ai_assessment_json = %s,
                human_review_status = 'pending_review',
                human_reviewer_id = NULL,
                human_review_notes = NULL,
                human_reviewed_at = NULL,
                human_override_used = 0
            WHERE batch_id = %s AND ai_assessment_id IS NULL
            """,
            params=params,
        )
        if cursor.rowcount != 1:
            raise ValueError(
                "Batch was not found or already has a vision assessment. Refresh the batch list."
            )
