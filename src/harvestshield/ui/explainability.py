"""Explainable AI Quality Card and AI-vs-Human review audit-trail helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class ExplainableQualityCard:
    """Structured, judge-friendly explanation of an AI surface assessment."""

    assessment_id: str | None
    model_name: str | None
    assessed_at: str | None
    identified_crop: str
    crop_match_status: str
    visual_quality_category: str
    maturity_indicator: str
    validated_ripeness_stage: str
    defect_severity: str
    overall_confidence: float | None
    confidence_band: str
    low_confidence_threshold: float
    visible_observations: tuple[str, ...]
    visible_defect_indicators: tuple[str, ...]
    ai_inferences: tuple[str, ...]
    image_limitations: tuple[str, ...]
    uncertainty_flags: tuple[str, ...]
    proposed_q_eff: float | None
    auto_apply_blocked: bool
    block_reasons: tuple[str, ...]
    mapping_rationale: str
    confidence_guardrail_note: str
    scope_disclaimer: str


@dataclass(frozen=True, slots=True)
class HumanReviewAuditDiff:
    """Side-by-side comparison of AI proposal versus recorded human decision."""

    review_status: str
    reviewer_id: str | None
    reviewed_at: str | None
    review_notes: str | None
    ai_proposed_q_eff: float | None
    human_effective_q_eff: float | None
    q_eff_delta: float | None
    ai_defect_severity: str
    human_defect_severity: str
    human_override_used: bool
    summary_label: str


def _as_str_tuple(value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(item) for item in value if str(item).strip())


def classify_confidence_band(confidence: float | None, *, threshold: float = 0.65) -> str:
    """Map numeric confidence into an interpretable band without using it in Q_eff math."""
    if confidence is None:
        return "Unavailable"
    if confidence < threshold:
        return f"Low (< {threshold:.0%}) — manual verification required"
    if confidence < 0.85:
        return f"Moderate ({confidence:.0%})"
    return f"High ({confidence:.0%})"


def build_explainable_quality_card(
    payload: dict[str, Any],
    *,
    batch_row: dict[str, Any] | None = None,
    low_confidence_threshold: float = 0.65,
) -> ExplainableQualityCard:
    """Build a structured Explainable AI Quality Card from a persisted assessment payload."""
    assessment = payload.get("assessment", {}) if isinstance(payload, dict) else {}
    if not isinstance(assessment, dict):
        assessment = {}
    raw = assessment.get("raw_assessment", {})
    if not isinstance(raw, dict):
        raw = {}
    proposal = payload.get("q_eff_proposal", {}) if isinstance(payload, dict) else {}
    if not isinstance(proposal, dict):
        proposal = {}

    raw_conf = raw.get("overall_confidence")
    if raw_conf is None and batch_row is not None:
        raw_conf = batch_row.get("ai_confidence")
    confidence = float(raw_conf) if raw_conf is not None else None

    raw_q_eff = proposal.get("proposed_q_eff")
    if raw_q_eff is None and batch_row is not None:
        raw_q_eff = batch_row.get("ai_quality_factor")
    proposed_q_eff = float(raw_q_eff) if raw_q_eff is not None else None

    return ExplainableQualityCard(
        assessment_id=str(
            assessment.get("assessment_id")
            or (batch_row.get("ai_assessment_id") if batch_row else "")
            or ""
        )
        or None,
        model_name=str(
            assessment.get("model_name")
            or (batch_row.get("ai_model_name") if batch_row else "")
            or ""
        )
        or None,
        assessed_at=str(
            assessment.get("assessed_at")
            or (batch_row.get("ai_assessed_at") if batch_row else "")
            or ""
        )
        or None,
        identified_crop=str(
            raw.get("identified_crop_name")
            or (batch_row.get("ai_identified_crop") if batch_row else None)
            or "unknown"
        ),
        crop_match_status=str(assessment.get("crop_match_status") or "not recorded"),
        visual_quality_category=str(raw.get("visual_quality_category") or "unassessable"),
        maturity_indicator=str(raw.get("maturity_indicator") or "unknown"),
        validated_ripeness_stage=str(
            assessment.get("validated_ripeness_stage")
            or (batch_row.get("ai_ripeness_stage") if batch_row else None)
            or "unknown"
        ),
        defect_severity=str(
            raw.get("defect_severity")
            or (batch_row.get("ai_defect_severity") if batch_row else None)
            or "unknown"
        ),
        overall_confidence=confidence,
        confidence_band=classify_confidence_band(confidence, threshold=low_confidence_threshold),
        low_confidence_threshold=low_confidence_threshold,
        visible_observations=_as_str_tuple(raw.get("visible_observations")),
        visible_defect_indicators=_as_str_tuple(raw.get("visible_defect_indicators")),
        ai_inferences=_as_str_tuple(raw.get("ai_inferences")),
        image_limitations=_as_str_tuple(raw.get("image_limitations")),
        uncertainty_flags=_as_str_tuple(assessment.get("uncertainty_flags")),
        proposed_q_eff=proposed_q_eff,
        auto_apply_blocked=bool(proposal.get("auto_apply_blocked", True)),
        block_reasons=_as_str_tuple(proposal.get("block_reasons")),
        mapping_rationale=str(
            proposal.get("mapping_rationale")
            or "No uncalibrated heuristic rationale recorded."
        ),
        confidence_guardrail_note=(
            "Confidence is used strictly as a human-review safety trigger (< "
            f"{low_confidence_threshold:.0%} flags manual review), never as a mathematical "
            "quality multiplier."
        ),
        scope_disclaimer=(
            "Surface-only AI observation. Not food-safety certification, official AGMARK/APMC "
            "grading, chemical residue testing, or exact shelf-life prediction."
        ),
    )


def build_human_review_diff(
    batch_row: dict[str, Any],
    *,
    audit: dict[str, Any] | None = None,
) -> HumanReviewAuditDiff:
    """Compare AI-proposed values with the recorded human review decision."""
    payload = (audit or {}).get("ai_assessment_payload", {})
    if not isinstance(payload, dict):
        payload = {}
    assessment = payload.get("assessment", {})
    if not isinstance(assessment, dict):
        assessment = {}
    raw = assessment.get("raw_assessment", {})
    if not isinstance(raw, dict):
        raw = {}
    proposal = payload.get("q_eff_proposal", {})
    if not isinstance(proposal, dict):
        proposal = {}

    ai_q_raw = proposal.get("proposed_q_eff")
    if ai_q_raw is None:
        ai_q_raw = batch_row.get("ai_quality_factor")
    ai_q = float(ai_q_raw) if ai_q_raw is not None else None

    review_status = str(batch_row.get("human_review_status") or "pending_review")
    is_approved = review_status in {"accepted_unmodified", "manually_overridden"}

    human_q_raw = batch_row.get("effective_quality_factor")
    human_q = float(human_q_raw) if (is_approved and human_q_raw is not None) else None

    q_delta = (
        round(human_q - ai_q, 4)
        if (ai_q is not None and human_q is not None and is_approved)
        else None
    )

    ai_defect = str(raw.get("defect_severity") or batch_row.get("ai_defect_severity") or "unknown")
    human_defect = (
        str(batch_row.get("ai_defect_severity") or "unknown")
        if is_approved
        else ("Not approved" if review_status == "rejected_mismatch_or_invalid" else "Pending")
    )
    override_used = review_status == "manually_overridden"

    if review_status == "accepted_unmodified":
        summary = "Human reviewer verified and accepted the AI proposal unchanged."
    elif review_status == "manually_overridden":
        summary = "Human reviewer overrode the AI proposal with documented evidence."
    elif review_status == "rejected_mismatch_or_invalid":
        summary = "Human reviewer rejected the AI assessment; batch remains blocked from dispatch."
    else:
        summary = "Awaiting human reviewer decision; AI proposal has not been applied."

    return HumanReviewAuditDiff(
        review_status=review_status,
        reviewer_id=str(batch_row.get("human_reviewer_id") or "") or None,
        reviewed_at=str(batch_row.get("human_reviewed_at") or "") or None,
        review_notes=str(batch_row.get("human_review_notes") or (audit or {}).get("human_review_notes") or "") or None,
        ai_proposed_q_eff=ai_q,
        human_effective_q_eff=human_q,
        q_eff_delta=q_delta,
        ai_defect_severity=ai_defect,
        human_defect_severity=human_defect,
        human_override_used=override_used,
        summary_label=summary,
    )
