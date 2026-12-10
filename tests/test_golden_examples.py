"""Golden tests reproducing all three Architecture V2.1.4 worked examples."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

import pytest

from authz_test_utils import create_synthetic_context
from harvestshield.authz import Role
from harvestshield.domain.crop_registry import CropRegistry
from harvestshield.domain.threshold_safety import HumanThresholdException
from harvestshield.engine import (
    BatchInput,
    ColdHubInput,
    CostConfigInput,
    DispatchCandidateInput,
    MarketQuoteInput,
    PriceAdjustmentConfig,
    WeatherSegment,
    run_dispatch_optimization,
)

EVAL_NOW = datetime(2026, 11, 28, 6, 0, tzinfo=timezone.utc)
_DISPATCH_ACTOR = create_synthetic_context(Role.OPERATOR)


def test_golden_example_1_tomato_firm_ripe(seeded_conn: sqlite3.Connection) -> None:
    entry = CropRegistry.get_active_entry(seeded_conn, "tomato_firm_ripe")
    batch = BatchInput(
        batch_id="ex1_tomato",
        crop_id="tomato_firm_ripe",
        initial_weight_kg=1000.0,
        origin_lat=18.15,
        origin_lon=74.58,
        effective_quality_factor=0.90,
        defect_severity="low",
    )
    cost_cfg = CostConfigInput(
        pack_cost_per_kg=1.0,
        precool_cost_per_kg=1.2,
        loading_cost_per_kg=0.3,
        unloading_cost_per_kg=0.3,
        hub_transfer_cost_per_kg=0.3,
        transport_base_inr=500.0,
        transport_rate_per_km=18.0,
    )
    price_adj = PriceAdjustmentConfig(tier2_multiplier=1.0, tier3_multiplier=0.70, is_calibrated=False)

    mkt_a = MarketQuoteInput(
        market_id="mkt_x",
        market_name="Local Mandi X",
        latitude=18.30,
        longitude=74.65,
        modal_price_inr_per_kg=22.0,
        min_price_inr_per_kg=14.0,
        base_price_source="observed_agmarknet",
        price_observed_at="2026-11-28",
        commission_pct=4.0,
        cess_pct=1.0,
        market_price_audit={
            "source_name": "AGMARKNET test source",
            "resource_id": "test-resource",
            "modal_price_inr_per_quintal": 2200.0,
            "price_unit_raw": "INR/quintal",
        },
    )
    mkt_b = MarketQuoteInput(
        market_id="mkt_y",
        market_name="Distant Mandi Y",
        latitude=19.07,
        longitude=72.87,
        modal_price_inr_per_kg=32.0,
        min_price_inr_per_kg=18.0,
        base_price_source="observed_agmarknet",
        price_observed_at="2026-11-28",
        commission_pct=4.0,
        cess_pct=1.0,
    )
    mkt_z = MarketQuoteInput(
        market_id="mkt_z",
        market_name="Mandi Z",
        latitude=18.52,
        longitude=73.85,
        modal_price_inr_per_kg=30.0,
        min_price_inr_per_kg=18.0,
        base_price_source="observed_agmarknet",
        price_observed_at="2026-11-28",
        commission_pct=4.0,
        cess_pct=1.0,
    )
    hub_h = ColdHubInput(
        facility_id="hub_h",
        facility_name="Verified Hub H",
        latitude=18.20,
        longitude=74.50,
        chamber_temp_c=9.0,
        chamber_rh_pct=88.0,
        available_capacity_kg=5000.0,
        operational_status="active",
        ethylene_zone="compatible",
        daily_fee_inr_per_kg=0.50,
        handling_fee_inr_per_kg=0.40,
        is_verified=True,
        verification_source="FPO Cold Registry",
        verified_at="2026-11-20T08:00:00Z",
        capacity_confirmed_at="2026-11-28T02:00:00Z",
        capacity_ttl_hours=24,
    )

    # Without an explicit HumanThresholdException, unknown freezing threshold blocks Option C.
    unconfirmed = run_dispatch_optimization(
        actor=_DISPATCH_ACTOR,
        batch=batch,
        profile=entry.profile,
        params=entry.parameters,
        crop_param_id=entry.param_id,
        candidates=[
            DispatchCandidateInput(
                strategy_type="precool_and_hold_dispatch",
                market=mkt_z,
                cold_hub=hub_h,
                hold_hours=12.0,
                ambient_segments=[WeatherSegment(duration_hours=3.0, air_temp_c=32.0, relative_humidity_pct=50.0)],
                transit_time_source="user_override",
                explicit_transit_hours=3.0,
                explicit_road_distance_km=115.0,
            )
        ],
        cost_config=cost_cfg,
        price_adj=price_adj,
        evaluation_time=EVAL_NOW,
    )
    assert len(unconfirmed.ranked_feasible_options) == 0
    assert unconfirmed.blocked_options[0].rejection_reason == "MANUAL_REVIEW_REQUIRED_UNKNOWN_THRESHOLD"
    assert unconfirmed.blocked_options[0].scientific_safety_status == "unknown_threshold_manual_review"

    # Full 3-option comparison with auditable HumanThresholdException on Option C.
    opt_c_exception = HumanThresholdException(
        reviewer_id="fpo_coordinator_01",
        decision="authorize_exception",
        reason="Chamber held at 9.0C with digital thermostat log; safe margin above tissue freezing.",
        authorized_at="2026-11-28T05:30:00Z",
    )
    res = run_dispatch_optimization(
        actor=_DISPATCH_ACTOR,
        batch=batch,
        profile=entry.profile,
        params=entry.parameters,
        crop_param_id=entry.param_id,
        candidates=[
            DispatchCandidateInput(
                strategy_type="direct_dispatch",
                market=mkt_a,
                ambient_segments=[WeatherSegment(duration_hours=2.0, air_temp_c=32.0, relative_humidity_pct=50.0)],
                transit_time_source="user_override",
                explicit_transit_hours=2.0,
                explicit_road_distance_km=25.0,
            ),
            DispatchCandidateInput(
                strategy_type="direct_dispatch",
                market=mkt_b,
                ambient_segments=[WeatherSegment(duration_hours=10.0, air_temp_c=32.0, relative_humidity_pct=50.0)],
                transit_time_source="user_override",
                explicit_transit_hours=10.0,
                explicit_road_distance_km=240.0,
            ),
            DispatchCandidateInput(
                strategy_type="precool_and_hold_dispatch",
                market=mkt_z,
                cold_hub=hub_h,
                hold_hours=12.0,
                ambient_segments=[WeatherSegment(duration_hours=3.0, air_temp_c=32.0, relative_humidity_pct=50.0)],
                transit_time_source="user_override",
                explicit_transit_hours=3.0,
                explicit_road_distance_km=115.0,
                human_threshold_exception=opt_c_exception,
            ),
        ],
        cost_config=cost_cfg,
        price_adj=price_adj,
        evaluation_time=EVAL_NOW,
    )

    assert len(res.ranked_feasible_options) == 3
    snapshot = json.loads(res.input_snapshot_json)
    quote_audit = next(
        item for item in snapshot["candidate_market_quotes"]
        if item["target_market_id"] == "mkt_x"
    )
    assert quote_audit["market_price_audit"]["resource_id"] == "test-resource"
    assert quote_audit["market_quote"]["modal_price_inr_per_kg"] == 22.0
    opt_c, opt_a, opt_b = res.ranked_feasible_options

    assert opt_c.target_market_id == "mkt_z"
    assert opt_c.rank_order == 1
    assert opt_c.manual_review_required is True
    assert opt_c.scientific_safety_status == "human_authorized_exception"
    assert opt_c.human_exception_audit is not None
    assert opt_c.human_exception_audit["reviewer_id"] == "fpo_coordinator_01"
    assert opt_c.human_exception_audit["original_freezing_threshold_status"] == "unknown"
    assert any("NOT Scientifically Verified Safe" in b for b in opt_c.safety_badges)
    assert opt_c.cold_hub_phone_confirmation_notice is not None
    assert opt_c.spoilage.f_mass == pytest.approx(0.9930, abs=0.0001)
    assert opt_c.spoilage.cumulative_d == pytest.approx(0.3251, abs=0.0001)
    assert opt_c.spoilage.f_cull == pytest.approx(0.0317, abs=0.0001)
    assert opt_c.spoilage.est_marketable_qty_kg == pytest.approx(961.52, abs=0.01)
    assert opt_c.costs.gross_revenue_inr == pytest.approx(28845.61, abs=0.02)
    assert opt_c.costs.total_cost_inr == pytest.approx(8512.28, abs=0.02)
    assert opt_c.costs.net_return_inr == pytest.approx(20333.33, abs=0.02)
    assert "BELOW_Q10_CALIBRATION_INTERVAL" in opt_c.warnings

    assert opt_a.target_market_id == "mkt_x"
    assert opt_a.rank_order == 2
    assert opt_a.scientific_safety_status == "unknown_threshold_manual_review"
    assert opt_a.spoilage.est_marketable_qty_kg == pytest.approx(996.20, abs=0.01)
    assert opt_a.costs.gross_revenue_inr == pytest.approx(21916.47, abs=0.02)
    assert opt_a.costs.total_cost_inr == pytest.approx(3645.82, abs=0.02)
    assert opt_a.costs.net_return_inr == pytest.approx(18270.65, abs=0.02)

    assert opt_b.target_market_id == "mkt_y"
    assert opt_b.rank_order == 3
    assert opt_b.scientific_safety_status == "unknown_threshold_manual_review"
    assert opt_b.spoilage.arrival_condition_tier == "Tier 3 (Degraded)"
    assert opt_b.effective_price_inr_per_kg == pytest.approx(18.00, abs=0.01)
    assert opt_b.spoilage.est_marketable_qty_kg == pytest.approx(590.57, abs=0.01)
    assert opt_b.costs.gross_revenue_inr == pytest.approx(10630.21, abs=0.02)
    assert opt_b.costs.total_cost_inr == pytest.approx(6951.51, abs=0.02)
    assert opt_b.costs.net_return_inr == pytest.approx(3678.70, abs=0.02)


def test_golden_example_2_onion_humidity_and_hub_rejections(seeded_conn: sqlite3.Connection) -> None:
    entry = CropRegistry.get_active_entry(seeded_conn, "onion_cured_dry")
    batch = BatchInput(
        batch_id="ex2_onion",
        crop_id="onion_cured_dry",
        initial_weight_kg=2000.0,
        origin_lat=20.00,
        origin_lon=73.78,
        effective_quality_factor=0.85,
        defect_severity="low",
    )
    cost_cfg = CostConfigInput(
        pack_cost_per_kg=1.0,
        precool_cost_per_kg=0.5,
        loading_cost_per_kg=0.25,
        unloading_cost_per_kg=0.25,
        hub_transfer_cost_per_kg=0.3,
        transport_base_inr=500.0,
        transport_rate_per_km=22.0,
    )
    price_adj = PriceAdjustmentConfig(tier2_multiplier=0.90, tier3_multiplier=0.70, is_calibrated=False)
    mkt = MarketQuoteInput(
        market_id="mkt_onion",
        market_name="Distant Onion Mandi",
        latitude=19.07,
        longitude=72.87,
        modal_price_inr_per_kg=26.0,
        min_price_inr_per_kg=16.0,
        base_price_source="observed_agmarknet",
        price_observed_at="2026-11-28",
        commission_pct=4.0,
        cess_pct=1.0,
    )
    hub_c1 = ColdHubInput(
        facility_id="hub_c1",
        facility_name="High RH Hub C1",
        latitude=20.02,
        longitude=73.80,
        chamber_temp_c=2.0,
        chamber_rh_pct=92.0,
        available_capacity_kg=5000.0,
        operational_status="active",
        ethylene_zone="compatible",
        daily_fee_inr_per_kg=0.30,
        handling_fee_inr_per_kg=0.20,
        is_verified=True,
        verification_source="Registry",
        verified_at="2026-11-20T08:00:00Z",
        capacity_confirmed_at="2026-11-28T03:00:00Z",
        capacity_ttl_hours=24,
    )
    hub_c2 = ColdHubInput(
        facility_id="hub_c2",
        facility_name="Stale Capacity Hub C2",
        latitude=20.03,
        longitude=73.82,
        chamber_temp_c=1.0,
        chamber_rh_pct=68.0,
        available_capacity_kg=5000.0,
        operational_status="active",
        ethylene_zone="compatible",
        daily_fee_inr_per_kg=0.30,
        handling_fee_inr_per_kg=0.20,
        is_verified=True,
        verification_source="Registry",
        verified_at="2026-11-20T08:00:00Z",
        capacity_confirmed_at="2026-11-25T00:00:00Z",
        capacity_ttl_hours=24,
    )

    res = run_dispatch_optimization(
        actor=_DISPATCH_ACTOR,
        batch=batch,
        profile=entry.profile,
        params=entry.parameters,
        crop_param_id=entry.param_id,
        candidates=[
            DispatchCandidateInput(
                strategy_type="direct_dispatch",
                market=mkt,
                ambient_segments=[WeatherSegment(duration_hours=24.0, air_temp_c=28.0, relative_humidity_pct=92.0)],
                transit_time_source="user_override",
                explicit_transit_hours=24.0,
                explicit_road_distance_km=350.0,
            ),
            DispatchCandidateInput(
                strategy_type="precool_and_hold_dispatch",
                market=mkt,
                cold_hub=hub_c1,
                hold_hours=24.0,
                ambient_segments=[WeatherSegment(duration_hours=24.0, air_temp_c=28.0, relative_humidity_pct=92.0)],
                transit_time_source="user_override",
                explicit_transit_hours=24.0,
                explicit_road_distance_km=350.0,
            ),
            DispatchCandidateInput(
                strategy_type="precool_and_hold_dispatch",
                market=mkt,
                cold_hub=hub_c2,
                hold_hours=24.0,
                ambient_segments=[WeatherSegment(duration_hours=24.0, air_temp_c=28.0, relative_humidity_pct=92.0)],
                transit_time_source="user_override",
                explicit_transit_hours=24.0,
                explicit_road_distance_km=350.0,
            ),
        ],
        cost_config=cost_cfg,
        price_adj=price_adj,
        evaluation_time=EVAL_NOW,
    )

    assert len(res.ranked_feasible_options) == 1
    winner = res.ranked_feasible_options[0]
    assert winner.scientific_safety_status == "estimated_threshold_warning"
    assert winner.spoilage.f_mass == pytest.approx(0.9989, abs=0.0001)
    assert winner.spoilage.cumulative_d == pytest.approx(0.1693, abs=0.0001)
    assert winner.spoilage.f_cull == pytest.approx(0.0107, abs=0.0001)
    assert winner.spoilage.est_marketable_qty_kg == pytest.approx(1976.51, abs=0.01)
    assert winner.costs.gross_revenue_inr == pytest.approx(51389.15, abs=0.02)
    assert winner.costs.total_cost_inr == pytest.approx(13769.46, abs=0.02)
    assert winner.costs.net_return_inr == pytest.approx(37619.69, abs=0.02)

    assert len(res.blocked_options) == 2
    reasons = {b.cold_facility_id: b.rejection_reason for b in res.blocked_options}
    assert reasons["hub_c1"] is not None and reasons["hub_c1"].startswith("HUMIDITY_INCOMPATIBLE")
    assert reasons["hub_c2"] == "CAPACITY_STALE_UNCONFIRMED"


def test_golden_example_3_spinach_extrapolation_and_ethylene_gate(
    seeded_conn: sqlite3.Connection,
) -> None:
    entry = CropRegistry.get_active_entry(seeded_conn, "spinach_fresh_leafy")
    batch = BatchInput(
        batch_id="ex3_spinach",
        crop_id="spinach_fresh_leafy",
        initial_weight_kg=300.0,
        origin_lat=18.52,
        origin_lon=73.85,
        effective_quality_factor=0.90,
        defect_severity="low",
    )
    cost_cfg = CostConfigInput(
        pack_cost_per_kg=2.0,
        precool_cost_per_kg=0.8,
        loading_cost_per_kg=0.4,
        unloading_cost_per_kg=0.4,
        hub_transfer_cost_per_kg=0.3,
        transport_base_inr=300.0,
        transport_rate_per_km=15.0,
    )
    price_adj = PriceAdjustmentConfig(tier2_multiplier=0.90, tier3_multiplier=0.70, is_calibrated=False)

    mkt_1 = MarketQuoteInput(
        market_id="mkt_s1",
        market_name="Local Spinach Mandi",
        latitude=18.60,
        longitude=73.90,
        modal_price_inr_per_kg=35.0,
        min_price_inr_per_kg=15.0,
        base_price_source="observed_agmarknet",
        price_observed_at="2026-11-28",
        commission_pct=4.0,
        cess_pct=1.0,
    )
    mkt_2 = MarketQuoteInput(
        market_id="mkt_s2",
        market_name="Distant Spinach Mandi",
        latitude=19.07,
        longitude=72.87,
        modal_price_inr_per_kg=48.0,
        min_price_inr_per_kg=20.0,
        base_price_source="observed_agmarknet",
        price_observed_at="2026-11-28",
        commission_pct=4.0,
        cess_pct=1.0,
    )
    hub_s1 = ColdHubInput(
        facility_id="hub_s1",
        facility_name="Mixed Fruit Cold Hub S1",
        latitude=18.55,
        longitude=73.88,
        chamber_temp_c=1.0,
        chamber_rh_pct=95.0,
        available_capacity_kg=2000.0,
        operational_status="active",
        ethylene_zone="mixed_warning",
        daily_fee_inr_per_kg=0.50,
        handling_fee_inr_per_kg=0.40,
        is_verified=True,
        verification_source="Registry",
        verified_at="2026-11-20T08:00:00Z",
        capacity_confirmed_at="2026-11-28T03:00:00Z",
        capacity_ttl_hours=24,
    )

    res = run_dispatch_optimization(
        actor=_DISPATCH_ACTOR,
        batch=batch,
        profile=entry.profile,
        params=entry.parameters,
        crop_param_id=entry.param_id,
        candidates=[
            DispatchCandidateInput(
                strategy_type="direct_dispatch",
                market=mkt_1,
                ambient_segments=[
                    WeatherSegment(
                        duration_hours=1.5,
                        air_temp_c=30.0,
                        relative_humidity_pct=40.0,
                        crate_heat_offset_c=2.0,
                    )
                ],
                transit_time_source="user_override",
                explicit_transit_hours=1.5,
                explicit_road_distance_km=15.0,
            ),
            DispatchCandidateInput(
                strategy_type="direct_dispatch",
                market=mkt_2,
                ambient_segments=[
                    WeatherSegment(
                        duration_hours=5.0,
                        air_temp_c=30.0,
                        relative_humidity_pct=40.0,
                        crate_heat_offset_c=2.0,
                    )
                ],
                transit_time_source="user_override",
                explicit_transit_hours=5.0,
                explicit_road_distance_km=120.0,
            ),
            DispatchCandidateInput(
                strategy_type="precool_and_hold_dispatch",
                market=mkt_2,
                cold_hub=hub_s1,
                hold_hours=6.0,
                ambient_segments=[
                    WeatherSegment(
                        duration_hours=5.0,
                        air_temp_c=30.0,
                        relative_humidity_pct=40.0,
                        crate_heat_offset_c=2.0,
                    )
                ],
                transit_time_source="user_override",
                explicit_transit_hours=5.0,
                explicit_road_distance_km=120.0,
            ),
        ],
        cost_config=cost_cfg,
        price_adj=price_adj,
        evaluation_time=EVAL_NOW,
    )

    assert len(res.ranked_feasible_options) == 2
    opt1, opt2 = res.ranked_feasible_options

    assert opt1.target_market_id == "mkt_s1"
    assert opt1.rank_order == 1
    assert opt1.spoilage.f_mass == pytest.approx(0.9465, abs=0.0001)
    assert opt1.spoilage.cumulative_d == pytest.approx(0.1561, abs=0.0001)
    assert opt1.spoilage.f_cull == pytest.approx(0.0, abs=0.0001)
    assert opt1.spoilage.est_marketable_qty_kg == pytest.approx(283.94, abs=0.01)
    assert opt1.costs.gross_revenue_inr == pytest.approx(9937.74, abs=0.02)
    assert opt1.costs.total_cost_inr == pytest.approx(1861.89, abs=0.02)
    assert opt1.costs.net_return_inr == pytest.approx(8075.85, abs=0.02)

    assert opt2.target_market_id == "mkt_s2"
    assert opt2.rank_order == 2
    assert opt2.spoilage.f_mass == pytest.approx(0.8324, abs=0.0001)
    assert opt2.spoilage.cumulative_d == pytest.approx(0.5203, abs=0.0001)
    assert opt2.spoilage.f_cull == pytest.approx(0.2776, abs=0.0001)
    assert opt2.spoilage.est_marketable_qty_kg == pytest.approx(180.40, abs=0.01)
    assert opt2.price_basis_type == "estimated_condition_adjusted"
    assert opt2.effective_price_inr_per_kg == pytest.approx(43.20, abs=0.01)
    assert opt2.costs.gross_revenue_inr == pytest.approx(7793.07, abs=0.02)
    assert opt2.costs.total_cost_inr == pytest.approx(3329.65, abs=0.02)
    assert opt2.costs.net_return_inr == pytest.approx(4463.41, abs=0.02)
    assert opt2.spoilage.q10_above_interval_hours == 5.0
    assert "ABOVE_Q10_CALIBRATION_INTERVAL" in opt2.warnings
    assert any("Uncertain High-Temperature Extrapolation" in b for b in opt2.safety_badges)

    assert len(res.blocked_options) == 1
    assert res.blocked_options[0].cold_facility_id == "hub_s1"
    assert res.blocked_options[0].rejection_reason is not None
    assert "ETHYLENE_INCOMPATIBLE" in res.blocked_options[0].rejection_reason
