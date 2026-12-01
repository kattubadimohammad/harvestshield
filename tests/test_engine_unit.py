"""Unit, boundary, and input-validation tests for Milestone 2 calculation modules."""

from __future__ import annotations

import sqlite3

import pytest
from pydantic import ValidationError

from harvestshield.domain.crop_registry import CropRegistry
from harvestshield.engine import (
    BatchInput,
    CostConfigInput,
    FreezePenaltyConfig,
    MarketQuoteInput,
    PriceAdjustmentConfig,
    WeatherSegment,
    compute_vpd_kpa,
    estimate_road_distance_km,
    estimate_transit_hours,
    evaluate_spoilage_timeline,
    haversine_km,
    resolve_condition_adjusted_price,
    tetens_saturation_vapor_pressure_kpa,
)


def test_tetens_and_vpd_boundaries() -> None:
    assert tetens_saturation_vapor_pressure_kpa(0.0) == pytest.approx(0.6108, abs=1e-6)
    with pytest.raises(ValueError, match="-237.3"):
        tetens_saturation_vapor_pressure_kpa(-240.0)

    # At 100% RH and equal produce/air temp, VPD is zero.
    assert compute_vpd_kpa(product_temp_c=10.0, air_temp_c=10.0, relative_humidity_pct=100.0) == pytest.approx(
        0.0, abs=1e-12
    )
    # Warmer produce than saturated air still produces positive VPD (delta-T effect).
    assert compute_vpd_kpa(product_temp_c=12.0, air_temp_c=10.0, relative_humidity_pct=100.0) > 0.0

    with pytest.raises(ValueError, match="relative_humidity_pct"):
        compute_vpd_kpa(product_temp_c=10.0, air_temp_c=10.0, relative_humidity_pct=105.0)


def test_separate_chilling_freezing_and_q10_interval_behaviors(
    seeded_conn: sqlite3.Connection,
) -> None:
    # Onion has estimated freezing=-1.1C, chilling=not_applicable, q10_interval=[0, 20]C.
    onion = CropRegistry.get_active_entry(seeded_conn, "onion_cured_dry").parameters

    # 1) Cold-but-safe above freezing (-0.5C): below Q10 interval (0C), NO freezing, NO chilling.
    sub_safe = evaluate_spoilage_timeline(
        initial_weight_kg=500.0,
        effective_quality_factor=0.95,
        defect_severity="none",
        params=onion,
        segments=[WeatherSegment(duration_hours=10.0, air_temp_c=-0.5, relative_humidity_pct=70.0)],
        q10_low_temp_mode="extrapolate_with_warning",
    )
    assert sub_safe.q10_below_interval_hours == 10.0
    assert sub_safe.freezing_exposure_hours == 0.0
    assert sub_safe.chilling_exposure_hours == 0.0
    assert "BELOW_Q10_CALIBRATION_INTERVAL" in sub_safe.warnings
    assert "FREEZING_INJURY_RISK" not in sub_safe.warnings
    assert "CHILLING_INJURY_RISK" not in sub_safe.warnings

    # 2) Freezing exposure (-2.0C <= -1.1C): triggers freezing penalty + estimated warning, NO chilling.
    frozen = evaluate_spoilage_timeline(
        initial_weight_kg=500.0,
        effective_quality_factor=0.95,
        defect_severity="none",
        params=onion,
        segments=[WeatherSegment(duration_hours=10.0, air_temp_c=-2.0, relative_humidity_pct=70.0)],
    )
    assert frozen.freezing_exposure_hours == 10.0
    assert frozen.chilling_exposure_hours == 0.0
    assert "FREEZING_INJURY_RISK" in frozen.warnings
    assert "ESTIMATED_FREEZING_THRESHOLD_WARNING" in frozen.warnings
    assert "CHILLING_INJURY_RISK" not in frozen.warnings
    assert frozen.cumulative_d > sub_safe.cumulative_d

    # 3) Tomato chilling exposure (5.0C < 7.0C): triggers chilling, freezing status stays unknown.
    tomato = CropRegistry.get_active_entry(seeded_conn, "tomato_firm_ripe").parameters
    chilled = evaluate_spoilage_timeline(
        initial_weight_kg=500.0,
        effective_quality_factor=0.95,
        defect_severity="none",
        params=tomato,
        segments=[WeatherSegment(duration_hours=8.0, air_temp_c=5.0, relative_humidity_pct=88.0)],
    )
    assert chilled.chilling_exposure_hours == 8.0
    assert chilled.freezing_exposure_hours == 0.0
    assert chilled.q10_below_interval_hours == 8.0
    assert "CHILLING_INJURY_RISK" in chilled.warnings
    assert "UNKNOWN_FREEZING_THRESHOLD" in chilled.warnings


def test_capped_rate_scenarios_and_non_conservative_warning(
    seeded_conn: sqlite3.Connection,
) -> None:
    spinach = CropRegistry.get_active_entry(seeded_conn, "spinach_fresh_leafy").parameters
    segs = [WeatherSegment(duration_hours=5.0, air_temp_c=30.0, relative_humidity_pct=40.0)]

    extrap = evaluate_spoilage_timeline(
        initial_weight_kg=300.0,
        effective_quality_factor=0.90,
        defect_severity="low",
        params=spinach,
        segments=segs,
        q10_high_temp_mode="extrapolate_with_warning",
    )
    capped = evaluate_spoilage_timeline(
        initial_weight_kg=300.0,
        effective_quality_factor=0.90,
        defect_severity="low",
        params=spinach,
        segments=segs,
        q10_high_temp_mode="capped_rate_at_max_scenario",
    )

    assert capped.cumulative_d < extrap.cumulative_d
    assert "CAPPED_RATE_AT_MAX_SCENARIO" in capped.warnings
    assert any("May Underestimate Heat Spoilage" in lbl for lbl in capped.uncertainty_labels)


def test_total_spoilage_clamps_marketable_weight_to_zero(
    seeded_conn: sqlite3.Connection,
) -> None:
    spinach = CropRegistry.get_active_entry(seeded_conn, "spinach_fresh_leafy").parameters
    ruined = evaluate_spoilage_timeline(
        initial_weight_kg=100.0,
        effective_quality_factor=0.50,
        defect_severity="moderate",
        params=spinach,
        segments=[WeatherSegment(duration_hours=40.0, air_temp_c=35.0, relative_humidity_pct=30.0)],
    )
    assert ruined.cumulative_d >= 1.0
    assert ruined.remaining_life_index == 0.0
    assert ruined.f_cull == 1.0
    assert ruined.est_marketable_qty_kg == 0.0
    assert ruined.est_spoilage_loss_kg == 100.0


def test_missing_inputs_never_default_silently_to_zero() -> None:
    with pytest.raises(ValidationError):
        CostConfigInput(  # type: ignore[call-arg]
            pack_cost_per_kg=1.0,
            precool_cost_per_kg=0.5,
            loading_cost_per_kg=0.3,
            # missing unloading_cost_per_kg and other required fields
        )

    with pytest.raises(ValidationError):
        MarketQuoteInput(  # type: ignore[call-arg]
            market_id="m1",
            market_name="Test",
            latitude=18.5,
            longitude=73.8,
            # missing modal_price_inr_per_kg
            base_price_source="observed_agmarknet",
            price_observed_at="2026-11-28",
            commission_pct=4.0,
            cess_pct=1.0,
        )

    with pytest.raises(ValidationError):
        BatchInput(
            batch_id="b1",
            crop_id="tomato_firm_ripe",
            initial_weight_kg=0.0,
            origin_lat=18.5,
            origin_lon=73.8,
            effective_quality_factor=0.90,
            defect_severity="low",
        )


def test_distance_proxy_and_price_provenance_separation() -> None:
    gc = haversine_km(18.5204, 73.8567, 19.0760, 72.8777)
    est = estimate_road_distance_km(
        lat1=18.5204,
        lon1=73.8567,
        lat2=19.0760,
        lon2=72.8777,
        road_tortuosity_factor=1.30,
    )
    assert est == pytest.approx(gc * 1.30, rel=1e-9)
    assert estimate_transit_hours(
        est_road_distance_km=140.0, avg_speed_kmh=35.0, transit_buffer_hours=0.5
    ) == pytest.approx(4.5)

    mkt = MarketQuoteInput(
        market_id="m1",
        market_name="Mandi 1",
        latitude=18.5,
        longitude=73.8,
        modal_price_inr_per_kg=40.0,
        min_price_inr_per_kg=25.0,
        base_price_source="user_buyer_quote",
        price_observed_at="2026-11-28",
        commission_pct=0.0,
        cess_pct=0.0,
    )
    adj = PriceAdjustmentConfig(tier2_multiplier=0.90, tier3_multiplier=0.70, is_calibrated=False)

    t1 = resolve_condition_adjusted_price(market=mkt, arrival_tier="Tier 1 (High)", price_adj=adj)
    assert t1.price_basis_type == "user_buyer_quote"
    assert t1.effective_price_inr_per_kg == 40.0
    assert t1.price_multiplier_status == "observed_no_multiplier"

    t2 = resolve_condition_adjusted_price(market=mkt, arrival_tier="Tier 2 (Moderate)", price_adj=adj)
    assert t2.price_basis_type == "estimated_condition_adjusted"
    assert t2.effective_price_inr_per_kg == pytest.approx(36.0)
    assert t2.price_multiplier_status == "uncalibrated_assumption"

    t3 = resolve_condition_adjusted_price(market=mkt, arrival_tier="Tier 3 (Degraded)", price_adj=adj)
    assert t3.effective_price_inr_per_kg == pytest.approx(25.0)  # min(28.0, 25.0)


def test_freeze_penalty_config_default_missing_invalid_and_explicit(
    seeded_conn: sqlite3.Connection,
) -> None:
    onion = CropRegistry.get_active_entry(seeded_conn, "onion_cured_dry").parameters
    segs = [WeatherSegment(duration_hours=10.0, air_temp_c=-3.1, relative_humidity_pct=70.0)]

    # 1) Default 1.0 explicitly labelled uncalibrated illustrative assumption with units.
    default_res = evaluate_spoilage_timeline(
        initial_weight_kg=500.0,
        effective_quality_factor=0.95,
        defect_severity="none",
        params=onion,
        segments=segs,
    )
    assert default_res.freeze_penalty_per_c == 1.0
    assert default_res.freeze_penalty_units == "multiplier_increment_per_C_below_freezing_point"
    assert default_res.freeze_penalty_status == "uncalibrated_illustrative_assumption"
    assert default_res.freeze_penalty_audit["is_verified_crop_specific"] is False
    assert "UNCALIBRATED_FREEZE_PENALTY_ASSUMPTION" in default_res.warnings

    # 2) Missing (explicit None) rejected cleanly.
    with pytest.raises(ValidationError):
        FreezePenaltyConfig(freeze_penalty_per_c=None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="cannot be None"):
        evaluate_spoilage_timeline(
            initial_weight_kg=500.0,
            effective_quality_factor=0.95,
            defect_severity="none",
            params=onion,
            segments=segs,
            freeze_penalty_config=None,
        )

    # 3) Invalid (negative, NaN, inf) rejected cleanly.
    with pytest.raises(ValidationError):
        FreezePenaltyConfig(freeze_penalty_per_c=-0.5)
    with pytest.raises(ValidationError):
        FreezePenaltyConfig(freeze_penalty_per_c=float("nan"))
    with pytest.raises(ValidationError):
        FreezePenaltyConfig(freeze_penalty_per_c=float("inf"))

    # 4) Explicitly configured value scales freezing penalty and remains uncalibrated by default.
    explicit_cfg = FreezePenaltyConfig(freeze_penalty_per_c=2.5, is_calibrated=False)
    explicit_res = evaluate_spoilage_timeline(
        initial_weight_kg=500.0,
        effective_quality_factor=0.95,
        defect_severity="none",
        params=onion,
        segments=segs,
        freeze_penalty_config=explicit_cfg,
    )
    assert explicit_res.freeze_penalty_per_c == 2.5
    assert explicit_res.freeze_penalty_status == "explicit_uncalibrated_assumption"
    assert explicit_res.freeze_penalty_audit["is_verified_crop_specific"] is False
    assert explicit_res.cumulative_d > default_res.cumulative_d
    assert any("Potential Irreversible Tissue/Product Damage" in lbl for lbl in explicit_res.uncertainty_labels)

    # 5) Explicit override alone cannot establish scientific calibration without traceable evidence.
    with pytest.raises(ValidationError, match="cannot establish scientific calibration"):
        FreezePenaltyConfig(freeze_penalty_per_c=2.5, is_calibrated=True)
    with pytest.raises(ValidationError, match="requires traceable|non-placeholder"):
        PriceAdjustmentConfig(tier2_multiplier=0.85, is_calibrated=True)

    # 6) Placeholder strings and non-ISO dates are rejected even when all calibration fields are passed.
    with pytest.raises(ValidationError, match="non-placeholder"):
        FreezePenaltyConfig(
            freeze_penalty_per_c=2.5,
            is_calibrated=True,
            calibration_crop_id="onion_cured_dry",
            calibration_evidence_reference="TBD",
            calibration_reviewed_at="2026-11-28",
        )
    with pytest.raises(ValidationError, match="YYYY-MM-DD"):
        PriceAdjustmentConfig(
            tier2_multiplier=0.85,
            is_calibrated=True,
            calibration_crop_id="onion_cured_dry",
            calibration_evidence_reference="FPO Onion Trial 2026 Report Table 3",
            calibration_reviewed_at="28-11-2026",
        )
    valid_cal = PriceAdjustmentConfig(
        tier2_multiplier=0.85,
        is_calibrated=True,
        calibration_crop_id="onion_cured_dry",
        calibration_evidence_reference="FPO Onion Trial 2026 Report Table 3",
        calibration_reviewed_at="2026-11-28",
    )
    assert valid_cal.is_calibrated is True

