"""Strict Pydantic input and output models for the deterministic calculation engine.

All numeric inputs required for biological, pricing, and cost equations must be supplied
explicitly; missing values are never silently defaulted to zero.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from harvestshield.domain.provenance import _is_placeholder_text, _validate_iso_date
from harvestshield.domain.threshold_safety import (
    HumanThresholdException,
    ScientificSafetyStatus,
)

DefectSeverity = Literal["none", "low", "moderate", "severe"]
StrategyType = Literal["direct_dispatch", "precool_and_hold_dispatch"]
TransitTimeSource = Literal["speed_estimate", "user_override"]
ArrivalConditionTier = Literal["Tier 1 (High)", "Tier 2 (Moderate)", "Tier 3 (Degraded)"]
BasePriceSource = Literal["observed_agmarknet", "user_buyer_quote"]
PriceBasisType = Literal["observed_agmarknet", "user_buyer_quote", "estimated_condition_adjusted"]
Q10LowTempMode = Literal["extrapolate_with_warning", "capped_rate_at_min_scenario"]
Q10HighTempMode = Literal["extrapolate_with_warning", "capped_rate_at_max_scenario"]
Q10IntervalStatus = Literal[
    "within_interval",
    "below_interval_only",
    "above_interval_only",
    "both_below_and_above",
]
FreezePenaltyStatus = Literal[
    "uncalibrated_illustrative_assumption",
    "explicit_uncalibrated_assumption",
    "calibrated_explicit",
]


def _parse_iso_dt(value: str, field_name: str) -> datetime:
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be an ISO-8601 datetime, got {value!r}") from exc
    if dt.tzinfo is None:
        raise ValueError(f"{field_name} must include a timezone offset or 'Z', got {value!r}")
    return dt


class WeatherSegment(BaseModel):
    """Single time-step environmental exposure segment (holding or ambient transit)."""

    duration_hours: float = Field(gt=0.0)
    air_temp_c: float = Field(gt=-50.0, lt=70.0)
    relative_humidity_pct: float = Field(ge=0.0, le=100.0)
    crate_heat_offset_c: float = Field(default=0.0, ge=-20.0, le=30.0)
    segment_kind: Literal["cold_storage_hold", "ambient_transit"] = "ambient_transit"


class FreezePenaltyConfig(BaseModel):
    """Explicitly labelled global freezing-penalty rate assumption (not crop-verified)."""

    freeze_penalty_per_c: float = Field(default=1.0, ge=0.0, allow_inf_nan=False)
    units: Literal["multiplier_increment_per_C_below_freezing_point"] = (
        "multiplier_increment_per_C_below_freezing_point"
    )
    is_calibrated: bool = False
    is_explicit_override: bool = False
    calibration_crop_id: str | None = None
    calibration_evidence_reference: str | None = None
    calibration_reviewed_at: str | None = None

    @model_validator(mode="before")
    @classmethod
    def detect_explicit_override(cls, data: object) -> object:
        if isinstance(data, dict) and "freeze_penalty_per_c" in data:
            copied = dict(data)
            copied.setdefault("is_explicit_override", True)
            return copied
        return data

    @model_validator(mode="after")
    def enforce_traceable_calibration(self) -> FreezePenaltyConfig:
        if self.is_calibrated:
            if (
                not self.calibration_crop_id
                or _is_placeholder_text(self.calibration_crop_id)
                or not self.calibration_evidence_reference
                or _is_placeholder_text(self.calibration_evidence_reference)
                or not self.calibration_reviewed_at
                or _is_placeholder_text(self.calibration_reviewed_at)
            ):
                raise ValueError(
                    "An explicit override alone cannot establish scientific calibration: "
                    "is_calibrated=True requires non-placeholder calibration_crop_id, "
                    "calibration_evidence_reference, and calibration_reviewed_at."
                )
            _validate_iso_date(self.calibration_reviewed_at, "calibration_reviewed_at")
        return self

    @property
    def status(self) -> FreezePenaltyStatus:
        if self.is_calibrated:
            return "calibrated_explicit"
        if self.is_explicit_override:
            return "explicit_uncalibrated_assumption"
        return "uncalibrated_illustrative_assumption"

    @property
    def audit_label(self) -> str:
        if self.is_calibrated:
            return (
                f"Calibrated Freezing Penalty ({self.freeze_penalty_per_c} {self.units}; "
                f"Crop={self.calibration_crop_id}, Ref={self.calibration_evidence_reference})"
            )
        return (
            f"Uncalibrated Illustrative Assumption ({self.freeze_penalty_per_c} {self.units}; "
            "Not a Verified Crop-Specific Parameter)"
        )

    def to_audit_dict(self) -> dict[str, object]:
        return {
            "freeze_penalty_per_c": self.freeze_penalty_per_c,
            "units": self.units,
            "status": self.status,
            "is_calibrated": self.is_calibrated,
            "is_verified_crop_specific": False,
            "calibration_crop_id": self.calibration_crop_id,
            "calibration_evidence_reference": self.calibration_evidence_reference,
            "calibration_reviewed_at": self.calibration_reviewed_at,
            "audit_label": self.audit_label,
        }


class MarketQuoteInput(BaseModel):
    """Target mandi location and explicitly sourced benchmark/quote price."""

    market_id: str = Field(min_length=1)
    market_name: str = Field(min_length=1)
    latitude: float = Field(ge=-90.0, le=90.0)
    longitude: float = Field(ge=-180.0, le=180.0)
    modal_price_inr_per_kg: float = Field(gt=0.0)
    min_price_inr_per_kg: float | None = Field(default=None, gt=0.0)
    max_price_inr_per_kg: float | None = Field(default=None, gt=0.0)
    base_price_source: BasePriceSource
    price_observed_at: str
    commission_pct: float = Field(ge=0.0, le=100.0)
    cess_pct: float = Field(ge=0.0, le=100.0)
    market_price_audit: dict[str, object] | None = None

    @model_validator(mode="after")
    def validate_price_bounds(self) -> MarketQuoteInput:
        if (
            self.min_price_inr_per_kg is not None
            and self.min_price_inr_per_kg > self.modal_price_inr_per_kg
        ):
            raise ValueError("min_price_inr_per_kg cannot exceed modal_price_inr_per_kg")
        if (
            self.max_price_inr_per_kg is not None
            and self.max_price_inr_per_kg < self.modal_price_inr_per_kg
        ):
            raise ValueError("max_price_inr_per_kg cannot be less than modal_price_inr_per_kg")
        return self


class ColdHubInput(BaseModel):
    """Cold-storage facility specification with mandatory verification & capacity timestamps."""

    facility_id: str = Field(min_length=1)
    facility_name: str = Field(min_length=1)
    latitude: float = Field(ge=-90.0, le=90.0)
    longitude: float = Field(ge=-180.0, le=180.0)
    chamber_temp_c: float = Field(gt=-50.0, lt=40.0)
    chamber_rh_pct: float = Field(ge=0.0, le=100.0)
    available_capacity_kg: float = Field(ge=0.0)
    operational_status: Literal["active", "maintenance", "inactive"]
    ethylene_zone: Literal["compatible", "mixed_warning", "isolated"]
    daily_fee_inr_per_kg: float = Field(ge=0.0)
    handling_fee_inr_per_kg: float = Field(ge=0.0)
    is_verified: bool
    verification_source: str | None = None
    verified_at: str | None = None
    capacity_confirmed_at: str | None = None
    capacity_ttl_hours: int = Field(default=24, gt=0)

    @model_validator(mode="after")
    def validate_timestamps(self) -> ColdHubInput:
        if self.verified_at is not None:
            _parse_iso_dt(self.verified_at, "verified_at")
        if self.capacity_confirmed_at is not None:
            _parse_iso_dt(self.capacity_confirmed_at, "capacity_confirmed_at")
        return self


class CostConfigInput(BaseModel):
    """Explicitly configured operational cost rates (missing values are not allowed)."""

    pack_cost_per_kg: float = Field(ge=0.0)
    precool_cost_per_kg: float = Field(ge=0.0)
    loading_cost_per_kg: float = Field(ge=0.0)
    unloading_cost_per_kg: float = Field(ge=0.0)
    hub_transfer_cost_per_kg: float = Field(ge=0.0)
    transport_base_inr: float = Field(ge=0.0)
    transport_rate_per_km: float = Field(ge=0.0)
    road_tortuosity_factor: float = Field(default=1.30, ge=1.0)
    avg_speed_kmh: float = Field(default=35.0, gt=0.0)
    transit_buffer_hours: float = Field(default=0.5, ge=0.0)


class PriceAdjustmentConfig(BaseModel):
    """Condition-tier price adjustment multipliers (explicitly tagged uncalibrated unless calibrated)."""

    tier2_multiplier: float = Field(default=0.90, gt=0.0, le=1.5)
    tier3_multiplier: float = Field(default=0.70, gt=0.0, le=1.0)
    is_calibrated: bool = False
    calibration_crop_id: str | None = None
    calibration_evidence_reference: str | None = None
    calibration_reviewed_at: str | None = None

    @model_validator(mode="after")
    def enforce_traceable_calibration(self) -> PriceAdjustmentConfig:
        if self.is_calibrated:
            if (
                not self.calibration_crop_id
                or _is_placeholder_text(self.calibration_crop_id)
                or not self.calibration_evidence_reference
                or _is_placeholder_text(self.calibration_evidence_reference)
                or not self.calibration_reviewed_at
                or _is_placeholder_text(self.calibration_reviewed_at)
            ):
                raise ValueError(
                    "PriceAdjustmentConfig is_calibrated=True requires non-placeholder "
                    "calibration_crop_id, calibration_evidence_reference, and calibration_reviewed_at."
                )
            _validate_iso_date(self.calibration_reviewed_at, "calibration_reviewed_at")
        return self


class BatchInput(BaseModel):
    """Harvest batch intake parameters."""

    batch_id: str = Field(min_length=1)
    crop_id: str = Field(min_length=2)
    initial_weight_kg: float = Field(gt=0.0)
    origin_lat: float = Field(ge=-90.0, le=90.0)
    origin_lon: float = Field(ge=-180.0, le=180.0)
    effective_quality_factor: float = Field(ge=0.30, le=1.00)
    defect_severity: DefectSeverity
    source_review_status: str | None = None

    @model_validator(mode="after")
    def reject_rejected_review(self) -> BatchInput:
        if self.source_review_status == "rejected_mismatch_or_invalid":
            raise ValueError(
                "Rejected vision assessment (rejected_mismatch_or_invalid) cannot be used for dispatch."
            )
        return self


class DispatchCandidateInput(BaseModel):
    """One candidate dispatch scenario (direct or via cold-storage hold)."""

    strategy_type: StrategyType
    market: MarketQuoteInput
    cold_hub: ColdHubInput | None = None
    hold_hours: float = Field(default=0.0, ge=0.0)
    ambient_segments: list[WeatherSegment] = Field(min_length=1)
    hold_segments: list[WeatherSegment] | None = None
    transit_time_source: TransitTimeSource = "speed_estimate"
    explicit_transit_hours: float | None = Field(default=None, gt=0.0)
    explicit_road_distance_km: float | None = Field(default=None, ge=0.0)
    leg1_distance_km: float | None = Field(default=None, ge=0.0)
    leg2_distance_km: float | None = Field(default=None, ge=0.0)
    human_threshold_exception: HumanThresholdException | None = None
    rh_tolerance_pct: float = Field(default=0.0, ge=0.0, le=20.0)
    weather_audit: dict[str, object] | None = None

    @model_validator(mode="after")
    def validate_strategy_consistency(self) -> DispatchCandidateInput:
        if self.strategy_type == "direct_dispatch":
            if self.cold_hub is not None or self.hold_hours > 0.0:
                raise ValueError("direct_dispatch cannot specify cold_hub or hold_hours > 0")
        elif self.strategy_type == "precool_and_hold_dispatch":
            if self.cold_hub is None:
                raise ValueError("precool_and_hold_dispatch requires cold_hub")
            if self.hold_hours <= 0.0:
                raise ValueError("precool_and_hold_dispatch requires hold_hours > 0")
        if self.transit_time_source == "user_override" and self.explicit_transit_hours is None:
            raise ValueError("explicit_transit_hours required when transit_time_source is user_override")
        return self


class SpoilageResult(BaseModel):
    """Full-precision output of the deterministic VPD + Q10 + injury + cull pipeline."""

    l0_hours: float
    sum_transpiration_loss: float
    f_mass: float
    cumulative_d: float
    remaining_life_index: float
    f_cull: float
    est_marketable_qty_kg: float
    est_moisture_shrink_kg: float
    est_biological_cull_kg: float
    est_spoilage_loss_kg: float
    arrival_condition_tier: ArrivalConditionTier
    q10_below_interval_hours: float
    q10_above_interval_hours: float
    chilling_exposure_hours: float
    freezing_exposure_hours: float
    q10_interval_status: Q10IntervalStatus
    q10_low_temp_mode: Q10LowTempMode
    q10_high_temp_mode: Q10HighTempMode
    freeze_penalty_per_c: float
    freeze_penalty_units: str
    freeze_penalty_status: FreezePenaltyStatus
    freeze_penalty_audit: dict[str, object]
    warnings: tuple[str, ...]
    uncertainty_labels: tuple[str, ...]


class CostWaterfall(BaseModel):
    """Itemized full-precision operational expenses and revenue summary."""

    gross_revenue_inr: float
    pack_cost_inr: float
    precool_cost_inr: float
    labor_cost_inr: float
    transport_cost_inr: float
    cold_storage_cost_inr: float
    mandi_fees_inr: float
    total_cost_inr: float
    net_return_inr: float


class EvaluatedOption(BaseModel):
    """Complete auditable evaluation for a single dispatch candidate."""

    strategy_type: StrategyType
    target_market_id: str
    target_market_name: str
    cold_facility_id: str | None
    cold_facility_name: str | None
    hold_hours: float
    est_transit_hours: float
    transit_time_source: TransitTimeSource
    est_road_distance_km: float
    distance_basis: str
    is_feasible: bool
    rank_order: int
    rejection_reason: str | None
    manual_review_required: bool
    scientific_safety_status: ScientificSafetyStatus
    human_exception_audit: dict[str, object] | None
    cold_hub_phone_confirmation_notice: str | None
    spoilage: SpoilageResult
    price_basis_type: PriceBasisType
    observed_base_price_inr_per_kg: float
    price_multiplier_applied: float
    effective_price_inr_per_kg: float
    price_multiplier_status: str
    calibration_status: str
    costs: CostWaterfall
    weather_exposure_scope: str | None = None
    weather_audit: dict[str, object] | None = None
    warnings: tuple[str, ...]
    safety_badges: tuple[str, ...]


class DispatchRunResult(BaseModel):
    """Top-level result of one deterministic optimization run."""

    run_id: str
    batch_id: str
    crop_id: str
    crop_param_id: int
    evaluated_at: str
    engine_version: str
    ranked_feasible_options: tuple[EvaluatedOption, ...]
    blocked_options: tuple[EvaluatedOption, ...]
    input_snapshot_json: str
