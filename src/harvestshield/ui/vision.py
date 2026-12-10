"""Streamlit-facing helpers for batch-linked Gemini Vision assessments."""

from __future__ import annotations

import json
from typing import Any

from harvestshield.authz.models import AuthorizationContext, Permission
from harvestshield.authz.service import require_permission
from harvestshield.db.connection import execute_backend_sql
from harvestshield.domain.provenance import CropProfileInput
from harvestshield.integrations.vision.gemini_client import GeminiVisionClient
from harvestshield.integrations.vision.image_intake import ImageIntakeResult
from harvestshield.integrations.vision.models import ValidatedVisionAssessment
from harvestshield.integrations.vision.q_eff_mapper import (
    QEffProposal,
    propose_uncalibrated_q_eff,
)
from harvestshield.ui.batches import require_batch_scope


def list_batches_pending_vision(
    conn: Any,
    *,
    actor: AuthorizationContext | None,
) -> list[dict[str, Any]]:
    """Return registered batches that do not yet have a persisted vision assessment."""
    authorized = require_permission(actor, Permission.OVERVIEW_REPORTS_READ, conn=conn)
    if authorized.organization_id is None or authorized.organization_status != "active":
        raise PermissionError("Authorization denied: active organization context is required.")
    rows = execute_backend_sql(
        conn,
        sqlite_sql="""
        SELECT batch_id, batch_label, crop_id, harvest_timestamp,
               initial_weight_kg, origin_label, human_review_status
        FROM harvest_batches
        WHERE organization_id = ? AND ai_assessment_id IS NULL
        ORDER BY created_at DESC, batch_label ASC
        """,
        postgres_sql="""
        SELECT batch_id, batch_label, crop_id, harvest_timestamp,
               initial_weight_kg, origin_label, human_review_status
        FROM harvest_batches
        WHERE organization_id = %s AND ai_assessment_id IS NULL
        ORDER BY created_at DESC, batch_label ASC
        """,
        params=(authorized.organization_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def persist_vision_assessment_for_batch(
    conn: Any,
    *,
    actor: AuthorizationContext | None = None,
    batch_id: str,
    assessment: ValidatedVisionAssessment,
    proposal: QEffProposal,
) -> None:
    """Attach one validated assessment to an existing registered batch without approving it."""
    authorized = require_batch_scope(
        conn,
        actor=actor,
        batch_id=batch_id,
        permission=Permission.VISION_ASSESS,
    )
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
        authorized.user_id,
        authorized.organization_id,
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
                ai_assessed_by_user_id = ?,
                human_review_status = 'pending_review',
                human_reviewer_id = NULL,
                human_review_notes = NULL,
                human_reviewed_at = NULL,
                human_override_used = 0
            WHERE organization_id = ? AND batch_id = ?
              AND ai_assessment_id IS NULL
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
                ai_assessed_by_user_id = %s,
                human_review_status = 'pending_review',
                human_reviewer_id = NULL,
                human_review_notes = NULL,
                human_reviewed_at = NULL,
                human_override_used = 0
            WHERE organization_id = %s AND batch_id = %s
              AND ai_assessment_id IS NULL
            """,
            params=params,
        )
        if cursor.rowcount != 1:
            raise ValueError(
                "Batch was not found or already has a vision assessment. Refresh the batch list."
            )


def assess_and_persist_vision_for_batch(
    conn: Any,
    *,
    actor: AuthorizationContext | None,
    batch_id: str,
    image_intake: ImageIntakeResult,
    selected_profile: CropProfileInput,
    client: GeminiVisionClient,
) -> tuple[ValidatedVisionAssessment, QEffProposal]:
    """Authorize before invoking Gemini, then persist its validated assessment."""
    require_batch_scope(
        conn,
        actor=actor,
        batch_id=batch_id,
        permission=Permission.VISION_ASSESS,
    )
    assessment = client.assess_produce_image(
        image_intake=image_intake,
        selected_profile=selected_profile,
        batch_id=batch_id,
    )
    proposal = propose_uncalibrated_q_eff(assessment)
    persist_vision_assessment_for_batch(
        conn,
        actor=actor,
        batch_id=batch_id,
        assessment=assessment,
        proposal=proposal,
    )
    return assessment, proposal
