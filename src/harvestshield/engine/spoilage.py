"""Deterministic VPD moisture-loss, Q10 decay, chilling/freezing penalties, and cull model."""

from __future__ import annotations

import math

from harvestshield.domain.provenance import CropParameterInput
from harvestshield.domain.threshold_safety import evaluate_sub_interval_safety_label
from harvestshield.engine.models import (
    ArrivalConditionTier,
    DefectSeverity,
    FreezePenaltyConfig,
    Q10HighTempMode,
    Q10IntervalStatus,
    Q10LowTempMode,
    SpoilageResult,
    WeatherSegment,
)

_UNSET = object()


def tetens_saturation_vapor_pressure_kpa(temp_c: float) -> float:
    """Compute saturation vapor pressure e_s(T) in kPa via the Tetens equation."""
    if temp_c <= -237.3:
        raise ValueError(f"Temperature must be > -237.3 C for Tetens equation, got {temp_c}")
    return 0.6108 * math.exp((17.27 * temp_c) / (temp_c + 237.3))


def compute_vpd_kpa(
    *,
    product_temp_c: float,
    air_temp_c: float,
    relative_humidity_pct: float,
) -> float:
    """Compute Vapor Pressure Deficit (kPa) between saturated produce tissue and ambient air."""
    if not (0.0 <= relative_humidity_pct <= 100.0):
        raise ValueError(f"relative_humidity_pct must be in [0, 100], got {relative_humidity_pct}")
    es_prod = tetens_saturation_vapor_pressure_kpa(product_temp_c)
    es_air = tetens_saturation_vapor_pressure_kpa(air_temp_c)
    e_air = es_air * (relative_humidity_pct / 100.0)
    return max(0.0, es_prod - e_air)


def classify_arrival_condition_tier(
    *,
    remaining_life_index: float,
    defect_severity: DefectSeverity,
) -> ArrivalConditionTier:
    """Map remaining life index and initial defect severity to an internal Condition Tier."""
    if defect_severity == "severe" or remaining_life_index < 0.45:
        return "Tier 3 (Degraded)"
    if remaining_life_index >= 0.75 and defect_severity in {"none", "low"}:
        return "Tier 1 (High)"
    return "Tier 2 (Moderate)"


def _compute_cull_fraction(*, cumulative_d: float, d_onset: float, cull_gamma: float) -> float:
    if cumulative_d <= d_onset:
        return 0.0
    if cumulative_d >= 1.0:
        return 1.0
    return ((cumulative_d - d_onset) / (1.0 - d_onset)) ** cull_gamma


def _resolve_interval_status(below_hours: float, above_hours: float) -> Q10IntervalStatus:
    if below_hours > 0.0 and above_hours > 0.0:
        return "both_below_and_above"
    if below_hours > 0.0:
        return "below_interval_only"
    if above_hours > 0.0:
        return "above_interval_only"
    return "within_interval"


def evaluate_spoilage_timeline(
    *,
    initial_weight_kg: float,
    effective_quality_factor: float,
    defect_severity: DefectSeverity,
    params: CropParameterInput,
    segments: list[WeatherSegment],
    q10_low_temp_mode: Q10LowTempMode = "extrapolate_with_warning",
    q10_high_temp_mode: Q10HighTempMode = "extrapolate_with_warning",
    freeze_penalty_config: FreezePenaltyConfig | object = _UNSET,
) -> SpoilageResult:
    """Integrate hourly/segment VPD moisture shrink and Q10 + stress deterioration in float64."""
    if initial_weight_kg <= 0.0:
        raise ValueError(f"initial_weight_kg must be > 0, got {initial_weight_kg}")
    if not (0.30 <= effective_quality_factor <= 1.00):
        raise ValueError(
            f"effective_quality_factor must be in [0.30, 1.00], got {effective_quality_factor}"
        )
    if not segments:
        raise ValueError("At least one WeatherSegment is required")
    if freeze_penalty_config is None:
        raise ValueError(
            "freeze_penalty_config cannot be None; omit for the explicitly labelled "
            "uncalibrated illustrative default (1.0) or pass FreezePenaltyConfig(...)"
        )
    if freeze_penalty_config is _UNSET:
        resolved_freeze_cfg = FreezePenaltyConfig()
    elif isinstance(freeze_penalty_config, FreezePenaltyConfig):
        resolved_freeze_cfg = freeze_penalty_config
    else:
        raise TypeError("freeze_penalty_config must be a FreezePenaltyConfig instance")

    l0_hours = params.baseline_shelf_life_hours * effective_quality_factor
    sum_transpiration_loss = 0.0
    cumulative_d = 0.0
    q10_below_hours = 0.0
    q10_above_hours = 0.0
    chilling_hours = 0.0
    freezing_hours = 0.0

    warnings: list[str] = []
    uncertainty_labels: list[str] = []

    def _add_warning(code: str) -> None:
        if code not in warnings:
            warnings.append(code)

    def _add_label(label: str) -> None:
        if label not in uncertainty_labels:
            uncertainty_labels.append(label)

    if params.freezing_threshold_status == "unknown":
        _add_warning("UNKNOWN_FREEZING_THRESHOLD")
        _add_label("Freezing Threshold Unknown — Manual Review Required")
    if params.chilling_threshold_status == "unknown":
        _add_warning("UNKNOWN_CHILLING_THRESHOLD")
        _add_label("Chilling Threshold Unknown — Manual Review Required")

    for seg in segments:
        t_prod = seg.air_temp_c + seg.crate_heat_offset_c
        vpd = compute_vpd_kpa(
            product_temp_c=t_prod,
            air_temp_c=seg.air_temp_c,
            relative_humidity_pct=seg.relative_humidity_pct,
        )
        w_rate = params.k_transp * vpd
        sum_transpiration_loss += seg.duration_hours * w_rate

        # Excess-humidity decay multiplier (RH above rh_opt_max).
        if seg.relative_humidity_pct > params.rh_opt_max and params.rh_opt_max < 100.0:
            m_rh = 1.0 + params.beta_high_rh * (
                (seg.relative_humidity_pct - params.rh_opt_max) / (100.0 - params.rh_opt_max)
            )
        else:
            m_rh = 1.0

        # Separate freezing penalty (only when threshold is verified or estimated).
        m_freeze = 1.0
        if (
            params.freezing_threshold_status in {"verified", "estimated"}
            and params.freezing_point_c is not None
            and t_prod <= params.freezing_point_c
        ):
            freezing_hours += seg.duration_hours
            m_freeze = 1.0 + resolved_freeze_cfg.freeze_penalty_per_c * max(
                0.0, params.freezing_point_c - t_prod
            )
            _add_warning("FREEZING_INJURY_RISK")
            _add_label(
                "Freezing Exposure Detected — Potential Irreversible Tissue/Product Damage Event"
            )
            if not resolved_freeze_cfg.is_calibrated:
                _add_warning("UNCALIBRATED_FREEZE_PENALTY_ASSUMPTION")
                _add_label(resolved_freeze_cfg.audit_label)
            if params.freezing_threshold_status == "estimated":
                _add_warning("ESTIMATED_FREEZING_THRESHOLD_WARNING")

        # Separate chilling penalty (only when threshold is verified or estimated).
        m_chill = 1.0
        if (
            params.chilling_threshold_status in {"verified", "estimated"}
            and params.chilling_injury_temp_c is not None
            and t_prod < params.chilling_injury_temp_c
        ):
            chilling_hours += seg.duration_hours
            m_chill = 1.0 + params.beta_chill * (params.chilling_injury_temp_c - t_prod)
            _add_warning("CHILLING_INJURY_RISK")
            if params.chilling_threshold_status == "estimated":
                _add_warning("ESTIMATED_CHILLING_THRESHOLD_WARNING")

        # Separate Q10 calibration interval check.
        if t_prod < params.q10_interval_min_c:
            q10_below_hours += seg.duration_hours
            _add_warning("BELOW_Q10_CALIBRATION_INTERVAL")
            sub_report = evaluate_sub_interval_safety_label(product_temp_c=t_prod, params=params)
            if sub_report.uncertainty_label is not None:
                _add_label(sub_report.uncertainty_label)
            if q10_low_temp_mode == "capped_rate_at_min_scenario":
                t_q10 = params.q10_interval_min_c
                _add_label(
                    "Capped-Rate Minimum Scenario — Rate clamped at q10_interval_min_c"
                )
            else:
                t_q10 = t_prod
        elif t_prod > params.q10_interval_max_c:
            q10_above_hours += seg.duration_hours
            _add_warning("ABOVE_Q10_CALIBRATION_INTERVAL")
            if q10_high_temp_mode == "capped_rate_at_max_scenario":
                t_q10 = params.q10_interval_max_c
                _add_warning("CAPPED_RATE_AT_MAX_SCENARIO")
                _add_label(
                    "Capped-Rate Scenario (Not Conservative) — May Underestimate Heat Spoilage "
                    "Above q10_interval_max_c"
                )
            else:
                t_q10 = t_prod
                _add_label(
                    "Uncertain High-Temperature Extrapolation Above Calibrated Q10 Interval"
                )
        else:
            t_q10 = t_prod

        r_rate = (
            (1.0 / l0_hours)
            * (params.q10_coefficient ** ((t_q10 - params.ref_temp_c) / 10.0))
            * m_rh
            * m_chill
            * m_freeze
        )
        cumulative_d += seg.duration_hours * r_rate

    f_mass = math.exp(-sum_transpiration_loss)
    remaining_life_index = max(0.0, 1.0 - cumulative_d)
    f_cull = _compute_cull_fraction(
        cumulative_d=cumulative_d,
        d_onset=params.d_onset,
        cull_gamma=params.cull_gamma,
    )

    est_marketable_qty_kg = initial_weight_kg * f_mass * (1.0 - f_cull)
    est_moisture_shrink_kg = initial_weight_kg * (1.0 - f_mass)
    est_biological_cull_kg = initial_weight_kg * f_mass * f_cull
    est_spoilage_loss_kg = initial_weight_kg - est_marketable_qty_kg

    arrival_tier = classify_arrival_condition_tier(
        remaining_life_index=remaining_life_index,
        defect_severity=defect_severity,
    )

    return SpoilageResult(
        l0_hours=l0_hours,
        sum_transpiration_loss=sum_transpiration_loss,
        f_mass=f_mass,
        cumulative_d=cumulative_d,
        remaining_life_index=remaining_life_index,
        f_cull=f_cull,
        est_marketable_qty_kg=est_marketable_qty_kg,
        est_moisture_shrink_kg=est_moisture_shrink_kg,
        est_biological_cull_kg=est_biological_cull_kg,
        est_spoilage_loss_kg=est_spoilage_loss_kg,
        arrival_condition_tier=arrival_tier,
        q10_below_interval_hours=q10_below_hours,
        q10_above_interval_hours=q10_above_hours,
        chilling_exposure_hours=chilling_hours,
        freezing_exposure_hours=freezing_hours,
        q10_interval_status=_resolve_interval_status(q10_below_hours, q10_above_hours),
        q10_low_temp_mode=q10_low_temp_mode,
        q10_high_temp_mode=q10_high_temp_mode,
        freeze_penalty_per_c=resolved_freeze_cfg.freeze_penalty_per_c,
        freeze_penalty_units=resolved_freeze_cfg.units,
        freeze_penalty_status=resolved_freeze_cfg.status,
        freeze_penalty_audit=resolved_freeze_cfg.to_audit_dict(),
        warnings=tuple(warnings),
        uncertainty_labels=tuple(uncertainty_labels),
    )
