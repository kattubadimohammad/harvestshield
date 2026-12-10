"""Tests for cold-hub 5-gate enforcement, deterministic ranking, and SQLite audit persistence."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

from authz_test_utils import create_test_context
from harvestshield.authz import DEFAULT_PILOT_ORG_ID, Role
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
    evaluate_cold_hub_eligibility,
    run_dispatch_optimization,
    save_recommendation_run,
)

EVAL_NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


def _base_hub(**overrides: object) -> ColdHubInput:
    payload: dict[str, object] = {
        "facility_id": "hub_1",
        "facility_name": "Test Verified Hub",
        "latitude": 18.50,
        "longitude": 73.80,
        "chamber_temp_c": 1.0,
        "chamber_rh_pct": 70.0,
        "available_capacity_kg": 3000.0,
        "operational_status": "active",
        "ethylene_zone": "compatible",
        "daily_fee_inr_per_kg": 0.4,
        "handling_fee_inr_per_kg": 0.3,
        "is_verified": True,
        "verification_source": "FPO Verified",
        "verified_at": "2026-11-20T08:00:00Z",
        "capacity_confirmed_at": "2026-11-28T06:00:00Z",
        "capacity_ttl_hours": 24,
    }
    payload.update(overrides)
    return ColdHubInput(**payload)  # type: ignore[arg-type]


def test_cold_hub_five_gates_rejections(seeded_conn: sqlite3.Connection) -> None:
    onion = CropRegistry.get_active_entry(seeded_conn, "onion_cured_dry")

    unverified = evaluate_cold_hub_eligibility(
        hub=_base_hub(is_verified=False),
        batch_weight_kg=1000.0,
        profile=onion.profile,
        params=onion.parameters,
        evaluation_time=EVAL_NOW,
    )
    assert not unverified.is_eligible
    assert unverified.rejection_reason == "UNVERIFIED_FACILITY"

    inactive = evaluate_cold_hub_eligibility(
        hub=_base_hub(operational_status="maintenance"),
        batch_weight_kg=1000.0,
        profile=onion.profile,
        params=onion.parameters,
        evaluation_time=EVAL_NOW,
    )
    assert not inactive.is_eligible
    assert inactive.rejection_reason == "FACILITY_NOT_ACTIVE (maintenance)"

    no_cap_ts = evaluate_cold_hub_eligibility(
        hub=_base_hub(capacity_confirmed_at=None),
        batch_weight_kg=1000.0,
        profile=onion.profile,
        params=onion.parameters,
        evaluation_time=EVAL_NOW,
    )
    assert not no_cap_ts.is_eligible
    assert no_cap_ts.rejection_reason == "CAPACITY_UNCONFIRMED"

    low_cap = evaluate_cold_hub_eligibility(
        hub=_base_hub(available_capacity_kg=500.0),
        batch_weight_kg=1000.0,
        profile=onion.profile,
        params=onion.parameters,
        evaluation_time=EVAL_NOW,
    )
    assert not low_cap.is_eligible
    assert low_cap.rejection_reason is not None and low_cap.rejection_reason.startswith("INSUFFICIENT_CAPACITY")


def test_optimization_run_persists_full_audit_snapshot_to_sqlite(
    seeded_conn: sqlite3.Connection,
) -> None:
    actor = create_test_context(seeded_conn, username="dispatch_operator", role=Role.OPERATOR)
    entry = CropRegistry.get_active_entry(seeded_conn, "onion_cured_dry")
    seeded_conn.execute(
        """
        INSERT INTO market_locations (
            market_id, market_name, agmarknet_market_name, district, state,
            latitude, longitude, default_commission_pct, default_cess_pct, is_verified
        ) VALUES
            ('mkt_pune', 'Pune APMC', 'Pune', 'Pune', 'Maharashtra', 18.52, 73.85, 4.0, 1.0, 1),
            ('mkt_mumbai', 'Vashi APMC', 'Mumbai', 'Mumbai', 'Maharashtra', 19.07, 72.99, 4.0, 1.0, 1)
        """
    )
    seeded_conn.execute(
        """
        INSERT INTO cold_storage_facilities (
            facility_id, facility_name, district, state, latitude, longitude,
            chamber_temp_c, chamber_rh_pct, available_capacity_kg,
            operational_status, ethylene_zone, daily_fee_inr_per_kg,
            handling_fee_inr_per_kg, verification_source, is_verified,
            verified_at, capacity_confirmed_at, capacity_ttl_hours
        ) VALUES (
            'hub_unverified', 'Unverified Local Hub', 'Pune', 'Maharashtra', 18.45, 73.90,
            1.0, 70.0, 5000.0,
            'active', 'compatible', 0.4,
            0.3, NULL, 0,
            NULL, '2026-11-28T08:00:00Z', 24
        )
        """
    )
    seeded_conn.execute(
        """
        INSERT INTO harvest_batches (
            batch_id, organization_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
            origin_label, origin_lat, origin_lon, effective_quality_factor
        ) VALUES (
            'batch_audit_1', ?, 'onion_cured_dry', 'Audit Lot', '2026-11-28T06:00:00Z', 1000.0,
            'Baramati', 18.15, 74.58, 0.90
        )
        """,
        (DEFAULT_PILOT_ORG_ID,),
    )

    batch = BatchInput(
        batch_id="batch_audit_1",
        crop_id="onion_cured_dry",
        initial_weight_kg=1000.0,
        origin_lat=18.15,
        origin_lon=74.58,
        effective_quality_factor=0.90,
        defect_severity="none",
    )
    cost_cfg = CostConfigInput(
        pack_cost_per_kg=1.0,
        precool_cost_per_kg=0.5,
        loading_cost_per_kg=0.25,
        unloading_cost_per_kg=0.25,
        hub_transfer_cost_per_kg=0.3,
        transport_base_inr=500.0,
        transport_rate_per_km=20.0,
    )
    price_adj = PriceAdjustmentConfig(tier2_multiplier=0.90, tier3_multiplier=0.70, is_calibrated=False)

    mkt_pune = MarketQuoteInput(
        market_id="mkt_pune",
        market_name="Pune APMC",
        latitude=18.52,
        longitude=73.85,
        modal_price_inr_per_kg=25.0,
        min_price_inr_per_kg=18.0,
        base_price_source="observed_agmarknet",
        price_observed_at="2026-11-28",
        commission_pct=4.0,
        cess_pct=1.0,
    )
    mkt_mumbai = MarketQuoteInput(
        market_id="mkt_mumbai",
        market_name="Vashi APMC",
        latitude=19.07,
        longitude=72.99,
        modal_price_inr_per_kg=30.0,
        min_price_inr_per_kg=20.0,
        base_price_source="observed_agmarknet",
        price_observed_at="2026-11-28",
        commission_pct=4.0,
        cess_pct=1.0,
    )
    unverified_hub = _base_hub(
        facility_id="hub_unverified",
        is_verified=False,
        verification_source=None,
        verified_at=None,
    )

    run_res = run_dispatch_optimization(
        actor=actor,
        conn=seeded_conn,
        batch=batch,
        profile=entry.profile,
        params=entry.parameters,
        crop_param_id=entry.param_id,
        candidates=[
            DispatchCandidateInput(
                strategy_type="direct_dispatch",
                market=mkt_pune,
                ambient_segments=[WeatherSegment(duration_hours=3.0, air_temp_c=28.0, relative_humidity_pct=65.0)],
            ),
            DispatchCandidateInput(
                strategy_type="direct_dispatch",
                market=mkt_mumbai,
                ambient_segments=[WeatherSegment(duration_hours=6.0, air_temp_c=28.0, relative_humidity_pct=70.0)],
            ),
            DispatchCandidateInput(
                strategy_type="precool_and_hold_dispatch",
                market=mkt_mumbai,
                cold_hub=unverified_hub,
                hold_hours=24.0,
                ambient_segments=[WeatherSegment(duration_hours=6.0, air_temp_c=28.0, relative_humidity_pct=70.0)],
            ),
        ],
        cost_config=cost_cfg,
        price_adj=price_adj,
        evaluation_time=EVAL_NOW,
        run_id="run_audit_001",
    )

    inserted_ids = save_recommendation_run(seeded_conn, run_res, actor=actor)
    assert len(inserted_ids) == 3
    assert {
        row["organization_id"]
        for row in seeded_conn.execute(
            "SELECT organization_id FROM dispatch_recommendations WHERE run_id = ?",
            ("run_audit_001",),
        ).fetchall()
    } == {actor.organization_id}

    rows = seeded_conn.execute(
        """
        SELECT rank_order, is_feasible, rejection_reason, distance_basis,
               crop_param_id, scientific_safety_status, human_exception_json,
               freeze_penalty_per_c, freeze_penalty_units, freeze_penalty_status,
               input_snapshot_json
        FROM dispatch_recommendations
        WHERE run_id = 'run_audit_001'
        ORDER BY is_feasible DESC, rank_order ASC
        """
    ).fetchall()
    assert len(rows) == 3
    assert rows[0]["rank_order"] == 1
    assert rows[0]["distance_basis"] == "haversine_tortuosity_proxy"
    assert rows[0]["crop_param_id"] == entry.param_id
    assert rows[0]["scientific_safety_status"] == "estimated_threshold_warning"
    assert rows[0]["human_exception_json"] is None
    assert rows[0]["freeze_penalty_per_c"] == 1.0
    assert rows[0]["freeze_penalty_units"] == "multiplier_increment_per_C_below_freezing_point"
    assert rows[0]["freeze_penalty_status"] == "uncalibrated_illustrative_assumption"
    assert rows[2]["is_feasible"] == 0
    assert rows[2]["rejection_reason"] == "UNVERIFIED_FACILITY"

    snapshot = json.loads(rows[0]["input_snapshot_json"])
    assert snapshot["crop_parameters"]["param_version"] == "v1.0-illustrative"
    assert snapshot["price_adjustment"]["is_calibrated"] is False
    assert snapshot["freeze_penalty_config"]["freeze_penalty_per_c"] == 1.0
    assert snapshot["freeze_penalty_config"]["is_verified_crop_specific"] is False


def test_human_authorized_exception_persists_to_sqlite(seeded_conn: sqlite3.Connection) -> None:
    actor = create_test_context(seeded_conn, username="dispatch_operator", role=Role.OPERATOR)
    tomato = CropRegistry.get_active_entry(seeded_conn, "tomato_firm_ripe")
    seeded_conn.execute(
        """
        INSERT INTO market_locations (
            market_id, market_name, agmarknet_market_name, district, state,
            latitude, longitude, default_commission_pct, default_cess_pct, is_verified
        ) VALUES ('mkt_z', 'Mandi Z', 'Mandi Z', 'Pune', 'Maharashtra', 18.52, 73.85, 4.0, 1.0, 1)
        """
    )
    seeded_conn.execute(
        """
        INSERT INTO cold_storage_facilities (
            facility_id, facility_name, district, state, latitude, longitude,
            chamber_temp_c, chamber_rh_pct, available_capacity_kg,
            operational_status, ethylene_zone, daily_fee_inr_per_kg,
            handling_fee_inr_per_kg, verification_source, is_verified,
            verified_at, capacity_confirmed_at, capacity_ttl_hours
        ) VALUES (
            'hub_h', 'Verified Hub H', 'Pune', 'Maharashtra', 18.20, 74.50,
            9.0, 88.0, 5000.0,
            'active', 'compatible', 0.50,
            0.40, 'FPO Cold Registry', 1,
            '2026-11-20T08:00:00Z', '2026-11-28T02:00:00Z', 24
        )
        """
    )
    seeded_conn.execute(
        """
        INSERT INTO harvest_batches (
            batch_id, organization_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
            origin_label, origin_lat, origin_lon, effective_quality_factor
        ) VALUES (
            'batch_exc_1', ?, 'tomato_firm_ripe', 'Tomato Lot', '2026-11-28T05:00:00Z', 1000.0,
            'Baramati', 18.15, 74.58, 0.90
        )
        """,
        (DEFAULT_PILOT_ORG_ID,),
    )

    exc = HumanThresholdException(
        reviewer_id="fpo_coordinator_01",
        decision="authorize_exception",
        reason="Thermostat calibrated at 9.0C for 12h hold.",
        authorized_at="2026-11-28T05:30:00Z",
    )
    run_res = run_dispatch_optimization(
        actor=actor,
        conn=seeded_conn,
        batch=BatchInput(
            batch_id="batch_exc_1",
            crop_id="tomato_firm_ripe",
            initial_weight_kg=1000.0,
            origin_lat=18.15,
            origin_lon=74.58,
            effective_quality_factor=0.90,
            defect_severity="low",
        ),
        profile=tomato.profile,
        params=tomato.parameters,
        crop_param_id=tomato.param_id,
        candidates=[
            DispatchCandidateInput(
                strategy_type="precool_and_hold_dispatch",
                market=MarketQuoteInput(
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
                ),
                cold_hub=_base_hub(
                    facility_id="hub_h",
                    chamber_temp_c=9.0,
                    chamber_rh_pct=88.0,
                    capacity_confirmed_at="2026-11-28T08:00:00Z",
                ),
                hold_hours=12.0,
                ambient_segments=[WeatherSegment(duration_hours=3.0, air_temp_c=32.0, relative_humidity_pct=50.0)],
                human_threshold_exception=exc,
            )
        ],
        cost_config=CostConfigInput(
            pack_cost_per_kg=1.0,
            precool_cost_per_kg=1.2,
            loading_cost_per_kg=0.3,
            unloading_cost_per_kg=0.3,
            hub_transfer_cost_per_kg=0.3,
            transport_base_inr=500.0,
            transport_rate_per_km=18.0,
        ),
        price_adj=PriceAdjustmentConfig(tier2_multiplier=1.0, tier3_multiplier=0.70, is_calibrated=False),
        evaluation_time=EVAL_NOW,
        run_id="run_exc_001",
    )
    save_recommendation_run(seeded_conn, run_res, actor=actor)

    row = seeded_conn.execute(
        """
        SELECT scientific_safety_status, human_exception_json
        FROM dispatch_recommendations
        WHERE run_id = 'run_exc_001'
        """
    ).fetchone()
    assert row["scientific_safety_status"] == "human_authorized_exception"
    parsed_exc = json.loads(row["human_exception_json"])
    assert parsed_exc["reviewer_id"] == "fpo_coordinator_01"
    assert parsed_exc["decision"] == "authorize_exception"
    assert parsed_exc["original_freezing_threshold_status"] == "unknown"
