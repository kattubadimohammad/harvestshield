"""SQLite persistence and human-review audit updates for Gemini Vision assessments."""

from __future__ import annotations

import json
import math
from typing import Any

from harvestshield.authz.models import AuthorizationContext, Permission
from harvestshield.authz.service import (
    record_authorization_denial,
    require_organization_scope,
    require_permission,
)
from harvestshield.db.connection import execute_backend_sql, is_postgres_connection
from harvestshield.engine.models import BatchInput, DefectSeverity
from harvestshield.integrations.vision.models import (
    HumanQualityReview,
    HumanReviewStatus,
    ValidatedVisionAssessment,
)
from harvestshield.integrations.vision.q_eff_mapper import (
    QEffProposal,
    validate_human_review_against_proposal,
)


def _map_review_decision_to_status(decision: str) -> HumanReviewStatus:
    if decision == "accept_unmodified":
        return "accepted_unmodified"
    if decision == "manual_override":
        return "manually_overridden"
    if decision == "reject_mismatch_or_invalid":
        return "rejected_mismatch_or_invalid"
    raise ValueError(f"Unsupported review decision: {decision!r}")


def save_batch_with_vision_assessment(
    conn: Any,
    *,
    actor: AuthorizationContext | None = None,
    review_actor: AuthorizationContext | None = None,
    batch_id: str,
    batch_label: str,
    harvest_timestamp: str,
    initial_weight_kg: float,
    origin_label: str,
    origin_lat: float,
    origin_lon: float,
    assessment: ValidatedVisionAssessment,
    proposal: QEffProposal,
    human_review: HumanQualityReview | None = None,
) -> None:
    """Persist batch intake plus structured AI vision assessment and review audit metadata."""
    creator = require_permission(actor, Permission.BATCH_REGISTER, conn=conn)
    assessor = require_permission(actor, Permission.VISION_ASSESS, conn=conn)
    if creator.organization_id is None:
        raise PermissionError("Authorization denied: active organization context is required.")
    if human_review is not None:
        reviewer = require_organization_scope(
            review_actor,
            Permission.HUMAN_REVIEW_DECIDE,
            conn=conn,
        )
        if reviewer.organization_id != creator.organization_id:
            record_authorization_denial(conn, reviewer)
            raise PermissionError(
                "Authorization denied: the reviewer must belong to the batch organization."
            )
        if reviewer.user_id == creator.user_id:
            record_authorization_denial(conn, reviewer)
            raise PermissionError(
                "Separation of duties violation: the batch creator cannot review their own batch."
            )

        if reviewer.user_id == assessor.user_id:
            record_authorization_denial(conn, reviewer)
            raise PermissionError(
                "Separation of duties violation: the AI assessment operator cannot review their own assessment."
            )
        validate_human_review_against_proposal(
            assessment=assessment,
            proposal=proposal,
            human_review=human_review,
        )
        review_status = _map_review_decision_to_status(human_review.decision)
        reviewer_id = reviewer.username
        reviewer_user_id = reviewer.user_id
        review_notes = human_review.notes
        reviewed_at = human_review.reviewed_at
        override_used = 1 if human_review.decision != "accept_unmodified" else 0
        if human_review.decision == "reject_mismatch_or_invalid":
            # Never apply rejected review's Q_eff/defect as approved batch values.
            effective_q_eff = proposal.proposed_q_eff if proposal.proposed_q_eff is not None else 0.30
            stored_defect = assessment.raw_assessment.defect_severity
        else:
            effective_q_eff = human_review.effective_quality_factor
            stored_defect = human_review.defect_severity
    else:
        review_status = "pending_review"
        reviewer_id = None
        reviewer_user_id = None
        review_notes = None
        reviewed_at = None
        override_used = 0
        if proposal.proposed_q_eff is None:
            raise ValueError(
                "human_review with manual effective_quality_factor is required when proposal.proposed_q_eff is None."
            )
        effective_q_eff = proposal.proposed_q_eff
        stored_defect = assessment.raw_assessment.defect_severity

    audit_payload = {
        "raw_image_stored": False,
        "assessment": assessment.model_dump(),
        "q_eff_proposal": proposal.model_dump(),
    }

    ph = "%s" if is_postgres_connection(conn) else "?"
    placeholders = ", ".join([ph] * 31)
    with conn:
        conn.execute(
            f"""
            INSERT INTO harvest_batches (
                batch_id, organization_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
                origin_label, origin_lat, origin_lon,
                image_sha256, image_reference,
                ai_assessment_id, ai_identified_crop, ai_model_name, ai_model_version,
                ai_assessed_at, ai_ripeness_stage, ai_defect_severity,
                ai_quality_factor, ai_confidence,
                ai_uncertainty_flags_json, ai_assessment_json,
                human_review_status, human_reviewer_id, human_review_notes,
                human_reviewed_at, human_override_used, effective_quality_factor,
                created_by_user_id, ai_assessed_by_user_id, human_reviewer_user_id
            ) VALUES ({placeholders})
            """,
            (
                batch_id,
                creator.organization_id,
                assessment.selected_crop_id,
                batch_label,
                harvest_timestamp,
                initial_weight_kg,
                origin_label,
                origin_lat,
                origin_lon,
                assessment.image_sha256,
                assessment.image_reference,
                assessment.assessment_id,
                assessment.raw_assessment.identified_crop_name,
                assessment.model_name,
                assessment.model_version,
                assessment.assessed_at,
                assessment.validated_ripeness_stage,
                stored_defect,
                proposal.proposed_q_eff,
                assessment.raw_assessment.overall_confidence,
                json.dumps(list(assessment.uncertainty_flags)),
                json.dumps(audit_payload, sort_keys=True),
                review_status,
                reviewer_id,
                review_notes,
                reviewed_at,
                override_used,
                effective_q_eff,
                creator.user_id,
                assessor.user_id,
                reviewer_user_id,
            ),
        )


def apply_human_vision_review(
    conn: Any,
    *,
    actor: AuthorizationContext | None = None,
    batch_id: str,
    review: HumanQualityReview,
) -> None:
    """Record human review decision on an existing batch while enforcing safety invariants."""
    authorized = require_organization_scope(
        actor,
        Permission.HUMAN_REVIEW_DECIDE,
        conn=conn,
    )
    existing = execute_backend_sql(
        conn,
        sqlite_sql="""
        SELECT ai_quality_factor, ai_defect_severity, ai_assessment_json, human_review_status,
               created_by_user_id, ai_assessed_by_user_id
        FROM harvest_batches
        WHERE organization_id = ? AND batch_id = ?
        """,
        postgres_sql="""
        SELECT ai_quality_factor, ai_defect_severity, ai_assessment_json, human_review_status,
               created_by_user_id, ai_assessed_by_user_id
        FROM harvest_batches
        WHERE organization_id = %s AND batch_id = %s
        """,
        params=(authorized.organization_id, batch_id),
    ).fetchone()
    if existing is None:
        raise KeyError(f"Batch not found: {batch_id!r}")
    creator_id = existing["created_by_user_id"]
    assessor_id = existing["ai_assessed_by_user_id"]
    if creator_id is not None and str(creator_id) == authorized.user_id:
        record_authorization_denial(conn, authorized)
        raise PermissionError(
            "Separation of duties violation: the batch creator cannot review their own batch."
        )
    if assessor_id is not None and str(assessor_id) == authorized.user_id:
        record_authorization_denial(conn, authorized)
        raise PermissionError(
            "Separation of duties violation: the AI assessment operator cannot review their own assessment."
        )
    if existing["human_review_status"] != "pending_review":
        raise ValueError("This batch has already been reviewed; review decisions are immutable.")
    if not existing["ai_assessment_json"]:
        raise ValueError("No persisted AI assessment is available for human review.")

    if review.decision == "accept_unmodified":
        proposed_q = existing["ai_quality_factor"]
        if proposed_q is None:
            raise ValueError(
                "Cannot use 'accept_unmodified' when ai_quality_factor is NULL; "
                "use 'manual_override' or 'reject_mismatch_or_invalid'."
            )
        orig_defect = existing["ai_defect_severity"]
        raw_json = existing["ai_assessment_json"]
        if raw_json:
            payload = json.loads(str(raw_json))
            assessment_dict = payload.get("assessment", {})
            proposal_dict = payload.get("q_eff_proposal", {})
            if proposal_dict.get("auto_apply_blocked"):
                raise ValueError(
                    "Cannot use 'accept_unmodified' on a blocked assessment; "
                    "use 'manual_override' or 'reject_mismatch_or_invalid'."
                )
            if assessment_dict.get("crop_match_status") != "matched":
                raise ValueError(
                    "Cannot use 'accept_unmodified' on a mismatched or unverified crop; "
                    "use 'manual_override' or 'reject_mismatch_or_invalid'."
                )
            orig_defect = assessment_dict.get("raw_assessment", {}).get(
                "defect_severity", orig_defect
            )
        if not math.isclose(review.effective_quality_factor, float(proposed_q), rel_tol=0.0, abs_tol=1e-9):
            raise ValueError(
                f"accept_unmodified requires effective_quality_factor ({review.effective_quality_factor}) "
                f"to match ai_quality_factor ({proposed_q}); use 'manual_override' for changes."
            )
        if review.defect_severity != orig_defect:
            raise ValueError(
                f"accept_unmodified requires defect_severity ({review.defect_severity}) "
                f"to match AI defect_severity ({orig_defect}); use 'manual_override' for changes."
            )

    review_status = _map_review_decision_to_status(review.decision)
    override_used = 1 if review.decision == "manual_override" else 0

    with conn:
        if review.decision == "reject_mismatch_or_invalid":
            # Preserve rejection status and reviewer audit trail WITHOUT overwriting Q_eff/defect.
            cursor = execute_backend_sql(
                conn,
                sqlite_sql="""
                UPDATE harvest_batches
                SET human_review_status = ?,
                    human_reviewer_id = ?,
                    human_reviewer_user_id = ?,
                    human_review_notes = ?,
                    human_reviewed_at = ?,
                    human_override_used = ?
                WHERE organization_id = ? AND batch_id = ?
                  AND human_review_status = 'pending_review' AND ai_assessment_id IS NOT NULL
                """,
                postgres_sql="""
                UPDATE harvest_batches
                SET human_review_status = %s,
                    human_reviewer_id = %s,
                    human_reviewer_user_id = %s,
                    human_review_notes = %s,
                    human_reviewed_at = %s,
                    human_override_used = %s
                WHERE organization_id = %s AND batch_id = %s
                  AND human_review_status = 'pending_review' AND ai_assessment_id IS NOT NULL
                """,
                params=(
                    review_status,
                    authorized.username,
                    authorized.user_id,
                    review.notes,
                    review.reviewed_at,
                    override_used,
                    authorized.organization_id,
                    batch_id,
                ),
            )
        else:
            cursor = execute_backend_sql(
                conn,
                sqlite_sql="""
                UPDATE harvest_batches
                SET human_review_status = ?,
                    human_reviewer_id = ?,
                    human_reviewer_user_id = ?,
                    human_review_notes = ?,
                    human_reviewed_at = ?,
                    human_override_used = ?,
                    effective_quality_factor = ?,
                    ai_defect_severity = ?
                WHERE organization_id = ? AND batch_id = ?
                  AND human_review_status = 'pending_review' AND ai_assessment_id IS NOT NULL
                """,
                postgres_sql="""
                UPDATE harvest_batches
                SET human_review_status = %s,
                    human_reviewer_id = %s,
                    human_reviewer_user_id = %s,
                    human_review_notes = %s,
                    human_reviewed_at = %s,
                    human_override_used = %s,
                    effective_quality_factor = %s,
                    ai_defect_severity = %s
                WHERE organization_id = %s AND batch_id = %s
                  AND human_review_status = 'pending_review' AND ai_assessment_id IS NOT NULL
                """,
                params=(
                    review_status,
                    authorized.username,
                    authorized.user_id,
                    review.notes,
                    review.reviewed_at,
                    override_used,
                    review.effective_quality_factor,
                    review.defect_severity,
                    authorized.organization_id,
                    batch_id,
                ),
            )
        if cursor.rowcount != 1:
            raise ValueError("Review was not saved because the batch is no longer pending review.")

def get_batch_vision_audit(
    conn: Any,
    batch_id: str,
    *,
    actor: AuthorizationContext,
) -> dict[str, object]:
    """Retrieve stored vision assessment, review audit fields, and dispatch eligibility."""
    authorized = require_organization_scope(
        actor,
        Permission.OVERVIEW_REPORTS_READ,
        conn=conn,
    )
    row = execute_backend_sql(
        conn,
        sqlite_sql="""
        SELECT batch_id, crop_id, initial_weight_kg, origin_lat, origin_lon,
               image_sha256, image_reference,
               ai_assessment_id, ai_identified_crop, ai_model_name, ai_model_version,
               ai_assessed_at, ai_ripeness_stage, ai_defect_severity,
               ai_quality_factor, ai_confidence, ai_uncertainty_flags_json,
               ai_assessment_json, human_review_status, human_reviewer_id,
               human_review_notes, human_reviewed_at, human_override_used,
               effective_quality_factor
        FROM harvest_batches
        WHERE organization_id = ? AND batch_id = ?
        """,
        postgres_sql="""
        SELECT batch_id, crop_id, initial_weight_kg, origin_lat, origin_lon,
               image_sha256, image_reference,
               ai_assessment_id, ai_identified_crop, ai_model_name, ai_model_version,
               ai_assessed_at, ai_ripeness_stage, ai_defect_severity,
               ai_quality_factor, ai_confidence, ai_uncertainty_flags_json,
               ai_assessment_json, human_review_status, human_reviewer_id,
               human_review_notes, human_reviewed_at, human_override_used,
               effective_quality_factor
        FROM harvest_batches
        WHERE organization_id = %s AND batch_id = %s
        """,
        params=(authorized.organization_id, batch_id),
    ).fetchone()
    if row is None:
        raise KeyError(f"Batch not found: {batch_id!r}")
    result = dict(row)
    result["raw_image_stored"] = False
    if result.get("ai_uncertainty_flags_json"):
        result["ai_uncertainty_flags"] = json.loads(str(result["ai_uncertainty_flags_json"]))
    payload: dict[str, object] = {}
    if result.get("ai_assessment_json"):
        payload = json.loads(str(result["ai_assessment_json"]))
        result["ai_assessment_payload"] = payload

    review_status = str(result["human_review_status"])
    human_review_req = bool(payload.get("assessment", {}).get("human_review_required", False))
    eligible = True
    ineligible_reason: str | None = None
    if review_status == "rejected_mismatch_or_invalid":
        eligible = False
        ineligible_reason = "REJECTED_VISION_ASSESSMENT"
    elif review_status == "pending_review" and human_review_req:
        eligible = False
        ineligible_reason = "MANDATORY_HUMAN_REVIEW_PENDING"
    elif result.get("ai_defect_severity") in {None, "unknown"}:
        eligible = False
        ineligible_reason = "DEFECT_SEVERITY_UNKNOWN"

    result["is_eligible_for_dispatch"] = eligible
    result["dispatch_ineligible_reason"] = ineligible_reason
    return result


def ensure_batch_eligible_for_dispatch(
    conn: sqlite3.Connection,
    batch_id: str,
    *,
    actor: AuthorizationContext,
) -> dict[str, object]:
    """Raise ValueError if stored batch has a rejected or unreviewed mandatory-review assessment."""
    audit = get_batch_vision_audit(conn, batch_id, actor=actor)
    if not audit["is_eligible_for_dispatch"]:
        raise ValueError(
            f"Batch {batch_id!r} is not eligible for dispatch: "
            f"{audit['dispatch_ineligible_reason']} (human_review_status={audit['human_review_status']})"
        )
    return audit


def build_batch_input_from_stored_batch(
    conn: sqlite3.Connection,
    batch_id: str,
    *,
    actor: AuthorizationContext,
) -> BatchInput:
    """Load a persisted batch into Milestone 2 BatchInput only if eligible for dispatch."""
    audit = ensure_batch_eligible_for_dispatch(conn, batch_id, actor=actor)
    defect: DefectSeverity = audit["ai_defect_severity"]  # type: ignore[assignment]
    return BatchInput(
        batch_id=str(audit["batch_id"]),
        crop_id=str(audit["crop_id"]),
        initial_weight_kg=float(audit["initial_weight_kg"]),  # type: ignore[arg-type]
        origin_lat=float(audit["origin_lat"]),  # type: ignore[arg-type]
        origin_lon=float(audit["origin_lon"]),  # type: ignore[arg-type]
        effective_quality_factor=float(audit["effective_quality_factor"]),  # type: ignore[arg-type]
        defect_severity=defect,
        source_review_status=str(audit["human_review_status"]),
    )
