"""Stage 3 tests: cold-hub eligibility gates, direct-vs-cold-hub comparison, and all 8 pages."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from authz_test_utils import create_synthetic_context
from harvestshield.authz import Role
from harvestshield.db.schema import initialize_database
from harvestshield.domain.crop_registry import (
    CropRegistry,
    DEFAULT_CROP_PARAMETERS,
    DEFAULT_CROP_PROFILES,
)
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
)

REPO_ROOT = Path(__file__).resolve().parents[1]
_DISPATCH_ACTOR = create_synthetic_context(Role.OPERATOR)


def _make_hub(now_utc: datetime, **overrides: object) -> ColdHubInput:
    base: dict[str, object] = {
        "facility_id": "hub_test_01",
        "facility_name": "Verified Kolar Cold Hub",
        "latitude": 13.12,
        "longitude": 78.12,
        "chamber_temp_c": 12.0,
        "chamber_rh_pct": 88.0,
        "available_capacity_kg": 1000.0,
        "operational_status": "active",
        "ethylene_zone": "compatible",
        "daily_fee_inr_per_kg": 0.5,
        "handling_fee_inr_per_kg": 0.4,
        "is_verified": True,
        "verification_source": "verified_registry",
        "verified_at": now_utc.isoformat(),
        "capacity_confirmed_at": now_utc.isoformat(),
        "capacity_ttl_hours": 24,
    }
    base.update(overrides)
    return ColdHubInput(**base)  # type: ignore[arg-type]


def test_cold_hub_five_gates_enforce_safety_and_verification() -> None:
    now_utc = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    tomato_profile = next(p for p in DEFAULT_CROP_PROFILES if p.crop_id == "tomato_firm_ripe")
    tomato_params = next(p for p in DEFAULT_CROP_PARAMETERS if p.crop_id == "tomato_firm_ripe")
    spinach_profile = next(p for p in DEFAULT_CROP_PROFILES if p.crop_id == "spinach_fresh_leafy")
    spinach_params = next(p for p in DEFAULT_CROP_PARAMETERS if p.crop_id == "spinach_fresh_leafy")

    # Gate 1: Unverified facility blocked
    g1 = evaluate_cold_hub_eligibility(
        hub=_make_hub(now_utc, is_verified=False),
        batch_weight_kg=200.0,
        profile=tomato_profile,
        params=tomato_params,
        evaluation_time=now_utc,
    )
    assert g1.is_eligible is False
    assert g1.rejection_reason == "UNVERIFIED_FACILITY"

    # Gate 2: Unconfirmed or stale capacity blocked
    g2_missing = evaluate_cold_hub_eligibility(
        hub=_make_hub(now_utc, capacity_confirmed_at=None),
        batch_weight_kg=200.0,
        profile=tomato_profile,
        params=tomato_params,
        evaluation_time=now_utc,
    )
    assert g2_missing.is_eligible is False
    assert g2_missing.rejection_reason == "CAPACITY_UNCONFIRMED"

    g2_stale = evaluate_cold_hub_eligibility(
        hub=_make_hub(now_utc, capacity_confirmed_at=(now_utc - timedelta(hours=30)).isoformat()),
        batch_weight_kg=200.0,
        profile=tomato_profile,
        params=tomato_params,
        evaluation_time=now_utc,
    )
    assert g2_stale.is_eligible is False
    assert g2_stale.rejection_reason == "CAPACITY_STALE_UNCONFIRMED"

    # Gate 3: Insufficient capacity blocked
    g3 = evaluate_cold_hub_eligibility(
        hub=_make_hub(now_utc, available_capacity_kg=150.0),
        batch_weight_kg=200.0,
        profile=tomato_profile,
        params=tomato_params,
        evaluation_time=now_utc,
    )
    assert g3.is_eligible is False
    assert g3.rejection_reason is not None and "INSUFFICIENT_CAPACITY" in g3.rejection_reason

    # Gate 4: Unknown freezing threshold blocks without HumanThresholdException
    g4_unknown = evaluate_cold_hub_eligibility(
        hub=_make_hub(now_utc, chamber_rh_pct=88.0),
        batch_weight_kg=200.0,
        profile=tomato_profile,
        params=tomato_params,
        evaluation_time=now_utc,
    )
    assert g4_unknown.is_eligible is False
    assert g4_unknown.rejection_reason == "MANUAL_REVIEW_REQUIRED_UNKNOWN_THRESHOLD"

    # Gate 5: With HumanThresholdException, humidity & ethylene checks execute
    exception = HumanThresholdException(
        reviewer_id="rev-gate-test",
        decision="authorize_exception",
        reason="Test authorization for Gate 5 evaluation.",
        authorized_at=now_utc.isoformat(),
    )
    g5_rh = evaluate_cold_hub_eligibility(
        hub=_make_hub(now_utc, chamber_rh_pct=45.0),
        batch_weight_kg=200.0,
        profile=tomato_profile,
        params=tomato_params,
        evaluation_time=now_utc,
        human_exception=exception,
    )
    assert g5_rh.is_eligible is False
    assert g5_rh.rejection_reason is not None and "HUMIDITY_INCOMPATIBLE" in g5_rh.rejection_reason

    g5_eth = evaluate_cold_hub_eligibility(
        hub=_make_hub(now_utc, chamber_temp_c=1.0, chamber_rh_pct=96.0, ethylene_zone="mixed_warning"),
        batch_weight_kg=200.0,
        profile=spinach_profile,
        params=spinach_params,
        evaluation_time=now_utc,
        human_exception=exception,
    )
    assert g5_eth.is_eligible is False
    assert g5_eth.rejection_reason is not None and "ETHYLENE_INCOMPATIBLE" in g5_eth.rejection_reason


def test_direct_dispatch_vs_cold_hub_comparison() -> None:
    now_utc = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    profile = next(p for p in DEFAULT_CROP_PROFILES if p.crop_id == "tomato_firm_ripe")
    params = next(p for p in DEFAULT_CROP_PARAMETERS if p.crop_id == "tomato_firm_ripe")

    batch = BatchInput(
        batch_id="batch-cmp-001",
        crop_id="tomato_firm_ripe",
        initial_weight_kg=500.0,
        origin_lat=13.1367,
        origin_lon=78.1292,
        effective_quality_factor=0.90,
        defect_severity="low",
        source_review_status="accepted_unmodified",
    )
    market = MarketQuoteInput(
        market_id="bengaluru_apmc",
        market_name="Bengaluru APMC",
        latitude=12.9716,
        longitude=77.5946,
        modal_price_inr_per_kg=25.0,
        base_price_source="observed_agmarknet",
        price_observed_at="2026-12-06",
        commission_pct=2.0,
        cess_pct=0.0,
    )
    hot_segment = WeatherSegment(
        duration_hours=6.0,
        air_temp_c=34.0,
        relative_humidity_pct=55.0,
        crate_heat_offset_c=2.0,
        segment_kind="ambient_transit",
    )
    costs = CostConfigInput(
        pack_cost_per_kg=1.0,
        precool_cost_per_kg=0.5,
        loading_cost_per_kg=0.3,
        unloading_cost_per_kg=0.3,
        hub_transfer_cost_per_kg=0.4,
        transport_base_inr=500.0,
        transport_rate_per_km=18.0,
    )
    hub = _make_hub(now_utc)

    result = run_dispatch_optimization(
        actor=_DISPATCH_ACTOR,
        batch=batch,
        profile=profile,
        params=params,
        crop_param_id=1,
        candidates=[
            DispatchCandidateInput(
                strategy_type="direct_dispatch",
                market=market,
                ambient_segments=[hot_segment],
            ),
            DispatchCandidateInput(
                strategy_type="precool_and_hold_dispatch",
                market=market,
                cold_hub=hub,
                hold_hours=24.0,
                ambient_segments=[hot_segment],
                human_threshold_exception=HumanThresholdException(
                    reviewer_id="rev-cmp-01",
                    decision="authorize_exception",
                    reason="Verified 12C chamber setpoint for test comparison.",
                    authorized_at=now_utc.isoformat(),
                ),
            ),
        ],
        cost_config=costs,
        price_adj=PriceAdjustmentConfig(is_calibrated=False),
        evaluation_time=now_utc,
    )

    assert len(result.ranked_feasible_options) == 2
    strategies = {o.strategy_type: o for o in result.ranked_feasible_options}
    assert "direct_dispatch" in strategies
    assert "precool_and_hold_dispatch" in strategies
    cold_opt = strategies["precool_and_hold_dispatch"]
    assert cold_opt.cold_hub_phone_confirmation_notice is not None
    assert cold_opt.costs.cold_storage_cost_inr > 0.0


@pytest.mark.parametrize(
    "page_rel_path",
    [
        "pages/1_Overview.py",
        "pages/2_Register_Batch.py",
        "pages/3_Quality_Assessment.py",
        "pages/4_Market_Weather.py",
        "pages/5_Dispatch_Optimizer.py",
        "pages/6_Reports_History.py",
        "pages/7_Human_Review.py",
        "pages/8_Demo_Walkthrough.py",
    ],
)
def test_all_eight_streamlit_pages_load_without_exception(
    page_rel_path: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    auth_token_factory,
) -> None:
    db_path = tmp_path / "all_pages.db"
    conn = initialize_database(db_path)
    try:
        CropRegistry.seed_defaults(conn)
    finally:
        conn.close()

    monkeypatch.setenv("HARVESTSHIELD_DB_PATH", str(db_path))
    app = AppTest.from_file(str(REPO_ROOT / page_rel_path), default_timeout=60)
    app.session_state["auth_session_token"] = auth_token_factory(db_path)
    app.run(timeout=60)
    assert not app.exception
