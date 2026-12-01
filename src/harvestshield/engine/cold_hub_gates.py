"""Five-gate cold-storage verification, capacity freshness, and crop compatibility checks."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from harvestshield.domain.provenance import CropParameterInput, CropProfileInput
from harvestshield.domain.threshold_safety import (
    HumanThresholdException,
    ScientificSafetyStatus,
    evaluate_cold_storage_threshold_safety,
)
from harvestshield.engine.models import ColdHubInput


def _parse_utc(ts: str) -> datetime:
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    return datetime.fromisoformat(cleaned)


@dataclass(frozen=True, slots=True)
class ColdHubEligibilityResult:
    """Result of evaluating all 5 mandatory cold-storage safety & verification gates."""

    is_eligible: bool
    manual_review_required: bool
    scientific_safety_status: ScientificSafetyStatus
    human_exception_audit: dict[str, object] | None
    rejection_reason: str | None
    warnings: tuple[str, ...]


def evaluate_cold_hub_eligibility(
    *,
    hub: ColdHubInput,
    batch_weight_kg: float,
    profile: CropProfileInput,
    params: CropParameterInput,
    evaluation_time: datetime,
    rh_tolerance_pct: float = 0.0,
    human_exception: HumanThresholdException | None = None,
) -> ColdHubEligibilityResult:
    """Enforce all 5 Architecture V2.1.4 cold-storage eligibility gates."""
    warnings: list[str] = []
    default_safety: ScientificSafetyStatus = (
        "unknown_threshold_manual_review"
        if (
            params.freezing_threshold_status == "unknown"
            or params.chilling_threshold_status == "unknown"
        )
        else "estimated_threshold_warning"
    )

    # Gate 1: Identity verification.
    if not hub.is_verified or not hub.verified_at or not hub.verification_source:
        return ColdHubEligibilityResult(
            is_eligible=False,
            manual_review_required=False,
            scientific_safety_status=default_safety,
            human_exception_audit=None,
            rejection_reason="UNVERIFIED_FACILITY",
            warnings=("UNVERIFIED_FACILITY",),
        )

    # Gate 2: Operational status & capacity confirmation TTL freshness.
    if hub.operational_status != "active":
        return ColdHubEligibilityResult(
            is_eligible=False,
            manual_review_required=False,
            scientific_safety_status=default_safety,
            human_exception_audit=None,
            rejection_reason=f"FACILITY_NOT_ACTIVE ({hub.operational_status})",
            warnings=("FACILITY_NOT_ACTIVE",),
        )
    if hub.capacity_confirmed_at is None:
        return ColdHubEligibilityResult(
            is_eligible=False,
            manual_review_required=False,
            scientific_safety_status=default_safety,
            human_exception_audit=None,
            rejection_reason="CAPACITY_UNCONFIRMED",
            warnings=("CAPACITY_UNCONFIRMED",),
        )
    confirmed_dt = _parse_utc(hub.capacity_confirmed_at)
    age_hours = (evaluation_time - confirmed_dt).total_seconds() / 3600.0
    if age_hours < 0.0 or age_hours > float(hub.capacity_ttl_hours):
        return ColdHubEligibilityResult(
            is_eligible=False,
            manual_review_required=False,
            scientific_safety_status=default_safety,
            human_exception_audit=None,
            rejection_reason="CAPACITY_STALE_UNCONFIRMED",
            warnings=("CAPACITY_STALE_UNCONFIRMED",),
        )

    # Gate 3: Volume capacity.
    if hub.available_capacity_kg < batch_weight_kg:
        return ColdHubEligibilityResult(
            is_eligible=False,
            manual_review_required=False,
            scientific_safety_status=default_safety,
            human_exception_audit=None,
            rejection_reason=(
                f"INSUFFICIENT_CAPACITY ({hub.available_capacity_kg:.1f} kg < {batch_weight_kg:.1f} kg)"
            ),
            warnings=("INSUFFICIENT_CAPACITY",),
        )

    # Gate 4: Freezing, chilling, unknown-threshold manual review, and max temp checks.
    gate4 = evaluate_cold_storage_threshold_safety(
        chamber_temp_c=hub.chamber_temp_c,
        params=params,
        human_exception=human_exception,
    )
    warnings.extend(gate4.warnings)
    if not gate4.confirmed_feasible:
        return ColdHubEligibilityResult(
            is_eligible=False,
            manual_review_required=gate4.manual_review_required,
            scientific_safety_status=gate4.scientific_safety_status,
            human_exception_audit=gate4.human_exception_audit,
            rejection_reason=gate4.rejection_reason,
            warnings=tuple(warnings),
        )

    # Gate 5: Relative humidity & ethylene compatibility.
    min_rh = max(0.0, params.rh_opt_min - rh_tolerance_pct)
    max_rh = min(100.0, params.rh_opt_max + rh_tolerance_pct)
    if not (min_rh <= hub.chamber_rh_pct <= max_rh):
        return ColdHubEligibilityResult(
            is_eligible=False,
            manual_review_required=gate4.manual_review_required,
            scientific_safety_status="blocked_unsafe",
            human_exception_audit=gate4.human_exception_audit,
            rejection_reason=(
                f"HUMIDITY_INCOMPATIBLE ({hub.chamber_rh_pct:.1f}% outside [{min_rh:.1f}%, {max_rh:.1f}%])"
            ),
            warnings=tuple(warnings + ["HUMIDITY_INCOMPATIBLE"]),
        )

    if profile.ethylene_profile == "sensitive" and hub.ethylene_zone == "mixed_warning":
        return ColdHubEligibilityResult(
            is_eligible=False,
            manual_review_required=gate4.manual_review_required,
            scientific_safety_status="blocked_unsafe",
            human_exception_audit=gate4.human_exception_audit,
            rejection_reason="ETHYLENE_INCOMPATIBLE (sensitive crop in mixed_warning chamber)",
            warnings=tuple(warnings + ["ETHYLENE_INCOMPATIBLE"]),
        )

    return ColdHubEligibilityResult(
        is_eligible=True,
        manual_review_required=gate4.manual_review_required,
        scientific_safety_status=gate4.scientific_safety_status,
        human_exception_audit=gate4.human_exception_audit,
        rejection_reason=None,
        warnings=tuple(warnings),
    )
