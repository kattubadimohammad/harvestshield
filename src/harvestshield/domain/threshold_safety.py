"""Cold-storage Gate 4 threshold safety & unknown-threshold manual review guards (V2.1.4+)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from harvestshield.domain.provenance import CropParameterInput, ThresholdStatus

ScientificSafetyStatus = Literal[
    "scientifically_verified_safe",
    "estimated_threshold_warning",
    "unknown_threshold_manual_review",
    "human_authorized_exception",
    "blocked_unsafe",
    "not_applicable_only",
]

Gate4Status = Literal[
    "passed_scientifically_verified",
    "passed_with_estimated_warning",
    "passed_human_authorized_exception",
    "passed_not_applicable_only",
    "blocked_freezing_risk",
    "blocked_chilling_risk",
    "blocked_above_max_temp",
    "manual_review_required_unknown_threshold",
]


class HumanThresholdException(BaseModel):
    """Auditable human authorization record when a threshold status is 'unknown'."""

    reviewer_id: str = Field(min_length=2, max_length=120)
    decision: Literal["authorize_exception", "reject"]
    reason: str = Field(min_length=5, max_length=500)
    authorized_at: str

    @field_validator("reviewer_id", "reason")
    @classmethod
    def reject_blank_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Field cannot be blank")
        return stripped

    @field_validator("authorized_at")
    @classmethod
    def validate_authorized_at_iso(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            raise ValueError("authorized_at must include a timezone offset or 'Z'")
        return value.strip()


@dataclass(frozen=True, slots=True)
class ThresholdGateResult:
    """Audit-ready evaluation of cold-storage temperature compatibility (Gate 4)."""

    confirmed_feasible: bool
    manual_review_required: bool
    scientific_safety_status: ScientificSafetyStatus
    gate4_status: Gate4Status
    original_freezing_threshold_status: ThresholdStatus
    original_chilling_threshold_status: ThresholdStatus
    human_exception_audit: dict[str, object] | None
    warnings: tuple[str, ...]
    rejection_reason: str | None


@dataclass(frozen=True, slots=True)
class SubIntervalSafetyReport:
    """Explicit safety messaging when temperature is below q10_interval_min_c."""

    below_q10_interval: bool
    freezing_risk: bool
    chilling_risk: bool
    manual_review_required: bool
    warning_codes: tuple[str, ...]
    uncertainty_label: str | None


def _check_lower_bound(
    *,
    chamber_temp_c: float,
    threshold_c: float | None,
    status: ThresholdStatus,
    strict_gt: bool,
    risk_code: str,
    estimated_warning_code: str,
    unknown_warning_code: str,
) -> tuple[bool, bool, str | None]:
    """Return (violated, is_unknown, warning_or_none) for a single threshold."""
    if status == "not_applicable":
        return False, False, None
    if status == "unknown":
        return False, True, unknown_warning_code

    assert threshold_c is not None
    is_safe = chamber_temp_c > threshold_c if strict_gt else chamber_temp_c >= threshold_c
    if not is_safe:
        return True, False, risk_code
    if status == "estimated":
        return False, False, estimated_warning_code
    return False, False, None


def evaluate_cold_storage_threshold_safety(
    *,
    chamber_temp_c: float,
    params: CropParameterInput,
    human_exception: HumanThresholdException | None = None,
) -> ThresholdGateResult:
    """Evaluate Gate 4 temperature compatibility under strict safety-status separation.

    Distinguishes:
    - scientifically_verified_safe: all applicable thresholds are 'verified' and satisfied.
    - estimated_threshold_warning: no 'unknown' thresholds; >=1 'estimated' threshold satisfied.
    - unknown_threshold_manual_review: >=1 'unknown' threshold without valid exception (blocked).
    - human_authorized_exception: >=1 'unknown' threshold with explicit HumanThresholdException
      (operationally feasible as an exception, NEVER labelled scientifically verified safe).
    """
    warnings: list[str] = []
    orig_freeze = params.freezing_threshold_status
    orig_chill = params.chilling_threshold_status

    if chamber_temp_c > params.max_cold_storage_temp_c:
        return ThresholdGateResult(
            confirmed_feasible=False,
            manual_review_required=(orig_freeze == "unknown" or orig_chill == "unknown"),
            scientific_safety_status="blocked_unsafe",
            gate4_status="blocked_above_max_temp",
            original_freezing_threshold_status=orig_freeze,
            original_chilling_threshold_status=orig_chill,
            human_exception_audit=None,
            warnings=("ABOVE_MAX_COLD_STORAGE_TEMP",),
            rejection_reason=(
                f"Chamber temp {chamber_temp_c:.1f}C exceeds max_cold_storage_temp_c "
                f"{params.max_cold_storage_temp_c:.1f}C"
            ),
        )

    freeze_violated, freeze_unknown, freeze_code = _check_lower_bound(
        chamber_temp_c=chamber_temp_c,
        threshold_c=params.freezing_point_c,
        status=orig_freeze,
        strict_gt=True,
        risk_code="FREEZING_INJURY_RISK",
        estimated_warning_code="ESTIMATED_FREEZING_THRESHOLD_WARNING",
        unknown_warning_code="UNKNOWN_FREEZING_THRESHOLD",
    )
    if freeze_code:
        warnings.append(freeze_code)
    if freeze_violated:
        return ThresholdGateResult(
            confirmed_feasible=False,
            manual_review_required=(orig_chill == "unknown"),
            scientific_safety_status="blocked_unsafe",
            gate4_status="blocked_freezing_risk",
            original_freezing_threshold_status=orig_freeze,
            original_chilling_threshold_status=orig_chill,
            human_exception_audit=None,
            warnings=tuple(warnings),
            rejection_reason=(
                f"Chamber temp {chamber_temp_c:.1f}C is at/below freezing_point_c "
                f"{params.freezing_point_c:.1f}C"
            ),
        )

    chill_violated, chill_unknown, chill_code = _check_lower_bound(
        chamber_temp_c=chamber_temp_c,
        threshold_c=params.chilling_injury_temp_c,
        status=orig_chill,
        strict_gt=False,
        risk_code="CHILLING_INJURY_RISK",
        estimated_warning_code="ESTIMATED_CHILLING_THRESHOLD_WARNING",
        unknown_warning_code="UNKNOWN_CHILLING_THRESHOLD",
    )
    if chill_code:
        warnings.append(chill_code)
    if chill_violated:
        return ThresholdGateResult(
            confirmed_feasible=False,
            manual_review_required=freeze_unknown,
            scientific_safety_status="blocked_unsafe",
            gate4_status="blocked_chilling_risk",
            original_freezing_threshold_status=orig_freeze,
            original_chilling_threshold_status=orig_chill,
            human_exception_audit=None,
            warnings=tuple(warnings),
            rejection_reason=(
                f"Chamber temp {chamber_temp_c:.1f}C is below chilling_injury_temp_c "
                f"{params.chilling_injury_temp_c:.1f}C"
            ),
        )

    if freeze_unknown or chill_unknown:
        if human_exception is None or human_exception.decision != "authorize_exception":
            audit_rejected = None
            if human_exception is not None:
                audit_rejected = {
                    "reviewer_id": human_exception.reviewer_id,
                    "decision": human_exception.decision,
                    "reason": human_exception.reason,
                    "authorized_at": human_exception.authorized_at,
                    "original_freezing_threshold_status": orig_freeze,
                    "original_chilling_threshold_status": orig_chill,
                }
            return ThresholdGateResult(
                confirmed_feasible=False,
                manual_review_required=True,
                scientific_safety_status="unknown_threshold_manual_review",
                gate4_status="manual_review_required_unknown_threshold",
                original_freezing_threshold_status=orig_freeze,
                original_chilling_threshold_status=orig_chill,
                human_exception_audit=audit_rejected,
                warnings=tuple(warnings),
                rejection_reason="MANUAL_REVIEW_REQUIRED_UNKNOWN_THRESHOLD",
            )

        audit_record: dict[str, object] = {
            "reviewer_id": human_exception.reviewer_id,
            "decision": human_exception.decision,
            "reason": human_exception.reason,
            "authorized_at": human_exception.authorized_at,
            "original_freezing_threshold_status": orig_freeze,
            "original_chilling_threshold_status": orig_chill,
        }
        warnings.append("HUMAN_AUTHORIZED_EXCEPTION_UNVERIFIED_THRESHOLD")
        return ThresholdGateResult(
            confirmed_feasible=True,
            manual_review_required=True,
            scientific_safety_status="human_authorized_exception",
            gate4_status="passed_human_authorized_exception",
            original_freezing_threshold_status=orig_freeze,
            original_chilling_threshold_status=orig_chill,
            human_exception_audit=audit_record,
            warnings=tuple(warnings),
            rejection_reason=None,
        )

    if orig_freeze == "estimated" or orig_chill == "estimated":
        return ThresholdGateResult(
            confirmed_feasible=True,
            manual_review_required=False,
            scientific_safety_status="estimated_threshold_warning",
            gate4_status="passed_with_estimated_warning",
            original_freezing_threshold_status=orig_freeze,
            original_chilling_threshold_status=orig_chill,
            human_exception_audit=None,
            warnings=tuple(warnings),
            rejection_reason=None,
        )

    if orig_freeze == "not_applicable" and orig_chill == "not_applicable":
        return ThresholdGateResult(
            confirmed_feasible=True,
            manual_review_required=False,
            scientific_safety_status="not_applicable_only",
            gate4_status="passed_not_applicable_only",
            original_freezing_threshold_status=orig_freeze,
            original_chilling_threshold_status=orig_chill,
            human_exception_audit=None,
            warnings=(),
            rejection_reason=None,
        )

    return ThresholdGateResult(
        confirmed_feasible=True,
        manual_review_required=False,
        scientific_safety_status="scientifically_verified_safe",
        gate4_status="passed_scientifically_verified",
        original_freezing_threshold_status=orig_freeze,
        original_chilling_threshold_status=orig_chill,
        human_exception_audit=None,
        warnings=(),
        rejection_reason=None,
    )


def evaluate_sub_interval_safety_label(
    *,
    product_temp_c: float,
    params: CropParameterInput,
) -> SubIntervalSafetyReport:
    """Classify low-temperature Q10 sub-interval status without conflating unknown thresholds."""
    below_q10 = product_temp_c < params.q10_interval_min_c
    warnings: list[str] = []

    freezing_risk = (
        params.freezing_threshold_status in {"verified", "estimated"}
        and params.freezing_point_c is not None
        and product_temp_c <= params.freezing_point_c
    )
    chilling_risk = (
        params.chilling_threshold_status in {"verified", "estimated"}
        and params.chilling_injury_temp_c is not None
        and product_temp_c < params.chilling_injury_temp_c
    )
    unknown_threshold = (
        params.freezing_threshold_status == "unknown"
        or params.chilling_threshold_status == "unknown"
    )

    if below_q10:
        warnings.append("BELOW_Q10_CALIBRATION_INTERVAL")
    if freezing_risk:
        warnings.append("FREEZING_INJURY_RISK")
    if chilling_risk:
        warnings.append("CHILLING_INJURY_RISK")
    if params.freezing_threshold_status == "unknown":
        warnings.append("UNKNOWN_FREEZING_THRESHOLD")
    if params.chilling_threshold_status == "unknown":
        warnings.append("UNKNOWN_CHILLING_THRESHOLD")

    if not below_q10:
        return SubIntervalSafetyReport(
            below_q10_interval=False,
            freezing_risk=freezing_risk,
            chilling_risk=chilling_risk,
            manual_review_required=unknown_threshold,
            warning_codes=tuple(warnings),
            uncertainty_label=None,
        )

    if freezing_risk or chilling_risk:
        label = (
            "Below Calibrated Q10 Interval; Active Freezing/Chilling Injury Threshold Violated"
        )
    elif unknown_threshold:
        label = (
            "Below Calibrated Q10 Interval; Freezing/Chilling Safety Unverified "
            "(Threshold Unknown — Manual Review Required)"
        )
    else:
        label = (
            "Uncertain Low-Temperature Extrapolation (Below Calibrated Q10 Interval; "
            "Above Configured Freezing/Chilling Thresholds)"
        )

    return SubIntervalSafetyReport(
        below_q10_interval=True,
        freezing_risk=freezing_risk,
        chilling_risk=chilling_risk,
        manual_review_required=unknown_threshold,
        warning_codes=tuple(warnings),
        uncertainty_label=label,
    )
