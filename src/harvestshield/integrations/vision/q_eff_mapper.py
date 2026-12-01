"""Explicit, uncalibrated visual-to-Q_eff heuristic mapper and BatchInput bridge."""

from __future__ import annotations

import math
from typing import Literal

from pydantic import BaseModel

from harvestshield.engine.models import BatchInput, DefectSeverity
from harvestshield.integrations.vision.models import (
    HumanQualityReview,
    RipenessStage,
    ValidatedVisionAssessment,
    VisualQualityCategory,
)

_BASE_QUALITY_BY_CATEGORY: dict[VisualQualityCategory, float] = {
    "high_visual_uniformity": 0.95,
    "moderate_visual_wear": 0.80,
    "visible_deterioration": 0.55,
}

_DEFECT_DELTA: dict[DefectSeverity, float] = {
    "none": 0.00,
    "low": -0.05,
    "moderate": -0.15,
    "severe": -0.30,
}

_RIPENESS_DELTA: dict[RipenessStage, float] = {
    "unripe": 0.00,
    "optimal": 0.00,
    "ripe": 0.00,
    "overripe": -0.10,
    "unknown": 0.00,
}


class QEffProposal(BaseModel):
    """Documented, explicitly uncalibrated Q_eff proposal derived from visual categories only."""

    proposed_q_eff: float | None
    calibration_status: Literal["uncalibrated_visual_heuristic"] = "uncalibrated_visual_heuristic"
    is_scientifically_calibrated: Literal[False] = False
    confidence_used_in_math: Literal[False] = False
    auto_apply_blocked: bool
    block_reasons: tuple[str, ...]
    mapping_rationale: str


def propose_uncalibrated_q_eff(assessment: ValidatedVisionAssessment) -> QEffProposal:
    """Map validated surface observations to an uncalibrated Q_eff heuristic in [0.30, 1.00].

    AI confidence scores are NEVER used as a mathematical multiplier or calibrated quality score.
    """
    raw = assessment.raw_assessment
    block_reasons: list[str] = []

    if assessment.human_review_required:
        block_reasons.extend(assessment.uncertainty_flags or ("MANDATORY_HUMAN_REVIEW",))
    if raw.visual_quality_category == "unassessable":
        block_reasons.append("VISUAL_CATEGORY_UNASSESSABLE")
    if raw.defect_severity == "unknown":
        block_reasons.append("DEFECT_SEVERITY_UNKNOWN")
    if assessment.crop_match_status in {"mismatch", "non_produce"}:
        block_reasons.append(f"CROP_MATCH_{assessment.crop_match_status.upper()}")

    dedup_blocks = tuple(dict.fromkeys(block_reasons))

    if (
        assessment.crop_match_status in {"mismatch", "non_produce"}
        or raw.visual_quality_category == "unassessable"
        or raw.defect_severity == "unknown"
    ):
        return QEffProposal(
            proposed_q_eff=None,
            auto_apply_blocked=True,
            block_reasons=dedup_blocks,
            mapping_rationale=(
                "Cannot propose numeric Q_eff: image is unassessable, defect severity is unknown, "
                "or identified crop mismatches selected crop. Manual operator Q_eff entry required."
            ),
        )

    base = _BASE_QUALITY_BY_CATEGORY[raw.visual_quality_category]
    defect_adj = _DEFECT_DELTA[raw.defect_severity]
    ripeness_adj = _RIPENESS_DELTA[assessment.validated_ripeness_stage]
    raw_score = base + defect_adj + ripeness_adj
    clamped = max(0.30, min(1.00, round(raw_score, 4)))

    return QEffProposal(
        proposed_q_eff=clamped,
        auto_apply_blocked=assessment.human_review_required,
        block_reasons=dedup_blocks,
        mapping_rationale=(
            f"Uncalibrated heuristic = clamp({base:.2f} [{raw.visual_quality_category}] "
            f"{defect_adj:+.2f} [defect={raw.defect_severity}] "
            f"{ripeness_adj:+.2f} [ripeness={assessment.validated_ripeness_stage}], 0.30..1.00) "
            f"= {clamped:.4f}. Confidence ({raw.overall_confidence:.2f}) excluded from math."
        ),
    )


def validate_human_review_against_proposal(
    *,
    assessment: ValidatedVisionAssessment,
    proposal: QEffProposal,
    human_review: HumanQualityReview,
) -> None:
    """Enforce strict accept_unmodified invariants so deviations require manual_override."""
    if human_review.decision != "accept_unmodified":
        return

    if assessment.crop_match_status != "matched":
        raise ValueError(
            f"Cannot use 'accept_unmodified' when crop_match_status is {assessment.crop_match_status!r}; "
            "reject or use 'manual_override'."
        )
    if proposal.auto_apply_blocked or proposal.proposed_q_eff is None:
        raise ValueError(
            "Cannot use 'accept_unmodified' on a blocked or null-Q_eff assessment; "
            "use 'manual_override' or 'reject_mismatch_or_invalid'."
        )
    if not math.isclose(
        human_review.effective_quality_factor,
        proposal.proposed_q_eff,
        rel_tol=0.0,
        abs_tol=1e-9,
    ):
        raise ValueError(
            f"accept_unmodified requires effective_quality_factor ({human_review.effective_quality_factor}) "
            f"to match proposed_q_eff ({proposal.proposed_q_eff}); use 'manual_override' for changes."
        )
    if human_review.defect_severity != assessment.raw_assessment.defect_severity:
        raise ValueError(
            f"accept_unmodified requires defect_severity ({human_review.defect_severity}) "
            f"to match AI defect_severity ({assessment.raw_assessment.defect_severity}); "
            "use 'manual_override' for changes."
        )


def build_batch_input_from_assessment(
    *,
    batch_id: str,
    initial_weight_kg: float,
    origin_lat: float,
    origin_lon: float,
    assessment: ValidatedVisionAssessment,
    proposal: QEffProposal,
    human_review: HumanQualityReview | None = None,
) -> tuple[BatchInput, dict[str, object]]:
    """Build Milestone 2 BatchInput while enforcing human-review & calibration safeguards."""
    if human_review is not None:
        if human_review.decision == "reject_mismatch_or_invalid":
            raise ValueError(
                "Cannot construct BatchInput from a vision assessment rejected by human review."
            )
        validate_human_review_against_proposal(
            assessment=assessment,
            proposal=proposal,
            human_review=human_review,
        )
        effective_q_eff = human_review.effective_quality_factor
        defect_severity: DefectSeverity = human_review.defect_severity
        source_review_status = (
            "accepted_unmodified"
            if human_review.decision == "accept_unmodified"
            else "manually_overridden"
        )
        audit = {
            "q_eff_source": f"human_review:{human_review.decision}",
            "calibration_status": proposal.calibration_status,
            "is_scientifically_calibrated": False,
            "reviewer_id": human_review.reviewer_id,
            "reviewed_at": human_review.reviewed_at,
            "notes": human_review.notes,
        }
    else:
        if proposal.auto_apply_blocked or proposal.proposed_q_eff is None:
            raise ValueError(
                "Mandatory human review is required before mapping this AI assessment to BatchInput: "
                + ", ".join(proposal.block_reasons)
            )
        if assessment.raw_assessment.defect_severity == "unknown":
            raise ValueError("Cannot map unknown defect_severity without human review.")
        effective_q_eff = proposal.proposed_q_eff
        defect_severity = assessment.raw_assessment.defect_severity
        source_review_status = "pending_review"
        audit = {
            "q_eff_source": "uncalibrated_ai_visual_heuristic_pending_verification",
            "calibration_status": proposal.calibration_status,
            "is_scientifically_calibrated": False,
            "reviewer_id": None,
            "reviewed_at": None,
            "notes": None,
        }

    batch = BatchInput(
        batch_id=batch_id,
        crop_id=assessment.selected_crop_id,
        initial_weight_kg=initial_weight_kg,
        origin_lat=origin_lat,
        origin_lon=origin_lon,
        effective_quality_factor=effective_q_eff,
        defect_severity=defect_severity,
        source_review_status=source_review_status,
    )
    return batch, audit
