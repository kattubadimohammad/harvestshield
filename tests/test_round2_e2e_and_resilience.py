"""Round 2 end-to-end workflow and database-resilience regression tests."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from streamlit.testing.v1 import AppTest

from harvestshield.auth import authenticate_user, create_user
from harvestshield.authz import (
    DEFAULT_PILOT_ORG_ID,
    Role,
    assign_organization_role,
    resolve_authorization_context,
)
from harvestshield.db.schema import initialize_database
from harvestshield.domain.crop_registry import CropRegistry
from harvestshield.engine import (
    ColdHubInput,
    CostConfigInput,
    DispatchCandidateInput,
    MarketQuoteInput,
    PriceAdjustmentConfig,
    WeatherSegment,
)
from harvestshield.engine.optimizer import run_dispatch_optimization, save_recommendation_run
from harvestshield.integrations.market_prices.models import RawMandiRecord
from harvestshield.integrations.market_prices.normalizer import normalise_record
from harvestshield.integrations.market_prices.repository import MandiPriceRepository
from harvestshield.integrations.vision.models import (
    GeminiVisionRawAssessment,
    HumanQualityReview,
    ValidatedVisionAssessment,
)
from harvestshield.integrations.vision.q_eff_mapper import propose_uncalibrated_q_eff
from harvestshield.integrations.vision.repository import (
    apply_human_vision_review,
    build_batch_input_from_stored_batch,
)
from harvestshield.ui.vision import persist_vision_assessment_for_batch
from harvestshield.integrations.weather.models import HourlyWeatherPoint, WeatherFetchResult
from harvestshield.integrations.weather.repository import save_weather_observations
from harvestshield.ui.auth_gate import SESSION_TOKEN_STATE_KEY
from harvestshield.ui.batches import BatchRegistrationError, register_batch
from harvestshield.ui.reports import load_organization_reports
from authz_test_utils import _HASHER, create_test_admin_context


@pytest.mark.parametrize(
    "page_rel_path",
    [
        "pages/5_Dispatch_Optimizer.py",
        "pages/1_Overview.py",
        "pages/4_Market_Weather.py",
        "pages/6_Reports_History.py",
        "pages/7_Human_Review.py",
    ],
)
def test_pages_handle_database_connection_failure_without_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    auth_token_factory,
    page_rel_path: str,
) -> None:
    """Pages must never leak uncaught RuntimeError tracebacks when DB connections fail."""
    db_path = tmp_path / "ui_db_fail.db"
    conn = initialize_database(db_path)
    conn.close()
    monkeypatch.setenv("HARVESTSHIELD_DB_PATH", str(db_path))
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)
    token = auth_token_factory(db_path, username="resilience_manager", role=Role.FPO_MANAGER)

    from harvestshield.ui import auth_gate, db_session

    real_ui_db_session = db_session.ui_db_session
    call_count = {"n": 0}

    @contextmanager
    def _flaky_ui_db_session(config=None):
        call_count["n"] += 1
        # First call validates the session in get_authenticated_session_if_present;
        # subsequent calls simulate PostgreSQL outage during auth/page load.
        if call_count["n"] >= 2:
            raise RuntimeError("PostgreSQL connection failed: postgresql://secret_user:secret_pw@db.local/prod")
        with real_ui_db_session(config) as c:
            yield c

    monkeypatch.setattr(auth_gate, "ui_db_session", _flaky_ui_db_session)

    page_path = str(Path(__file__).resolve().parents[1] / page_rel_path)
    at = AppTest.from_file(page_path, default_timeout=60)
    at.session_state[SESSION_TOKEN_STATE_KEY] = token
    at.run(timeout=60)

    assert not at.exception
    assert at.error
    combined_errors = " ".join(e.value for e in at.error)
    assert "secret_pw" not in combined_errors
    assert "postgresql://" not in combined_errors


def test_dispatch_optimizer_page_handles_secondary_db_failure_gracefully(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    auth_token_factory,
) -> None:
    """Dispatch Optimizer must catch DB failures in its main data-loading block as well."""
    db_path = tmp_path / "opt_db_fail.db"
    conn = initialize_database(db_path)
    conn.close()
    monkeypatch.setenv("HARVESTSHIELD_DB_PATH", str(db_path))
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)
    token = auth_token_factory(db_path, username="opt_manager", role=Role.FPO_MANAGER)

    def _raise_db_err(*args, **kwargs):
        raise RuntimeError("PostgreSQL connection failed (OperationalError)")

    monkeypatch.setattr("harvestshield.ui.batches.list_batches", _raise_db_err)
    opt_path = str(Path(__file__).resolve().parents[1] / "pages" / "5_Dispatch_Optimizer.py")
    at = AppTest.from_file(opt_path, default_timeout=60)
    at.session_state[SESSION_TOKEN_STATE_KEY] = token
    at.run(timeout=60)

    assert not at.exception
    assert any("Dispatch inputs could not be loaded" in e.value for e in at.error)


def test_end_to_end_10_step_fpo_dispatch_workflow(tmp_path: Path) -> None:
    """Verify full FPO workflow from org/user setup through reports, outcomes, and audit logs."""
    db_path = tmp_path / "e2e_workflow.db"
    conn = initialize_database(db_path)
    try:
        CropRegistry.seed_defaults(conn)
        now = datetime.now(timezone.utc)
        admin = create_test_admin_context(conn)

        # 1. Create a second isolated FPO organization and users across roles
        with conn:
            conn.execute(
                "INSERT INTO organizations (org_id, slug, name, status) VALUES ('org_nasik', 'nasik-fpo', 'Nasik FPO', 'active')"
            )

        def _make_actor(username: str, org_id: str, role: Role):
            created = create_user(
                conn,
                username=username,
                display_name=username.title(),
                password="Round2UserPass#2026",
                actor=admin,
                hasher=_HASHER,
            )
            assign_organization_role(
                conn,
                organization_id=org_id,
                target_user_id=created.user_id,
                role=role,
                actor=admin,
            )
            auth = authenticate_user(
                conn,
                username=username,
                password="Round2UserPass#2026",
                hasher=_HASHER,
            )
            assert auth.session is not None
            ctx = resolve_authorization_context(conn, auth.session, organization_id=org_id)
            assert ctx is not None and ctx.organization_id == org_id
            return ctx

        operator = _make_actor("kolar_operator", DEFAULT_PILOT_ORG_ID, Role.OPERATOR)
        reviewer = _make_actor("kolar_reviewer", DEFAULT_PILOT_ORG_ID, Role.HUMAN_REVIEWER)
        viewer = _make_actor("kolar_viewer", DEFAULT_PILOT_ORG_ID, Role.VIEWER)
        other_org_manager = _make_actor("nasik_manager", "org_nasik", Role.FPO_MANAGER)

        # Verify VIEWER denial is audited in auth_events
        with pytest.raises(PermissionError):
            register_batch(
                conn,
                batch_label="UNAUTHORIZED-001",
                crop_id="tomato_firm_ripe",
                initial_weight_kg=250.0,
                origin_label="Kolar",
                origin_lat=13.136,
                origin_lon=78.129,
                harvest_timestamp=now.isoformat(),
                actor=viewer,
            )
        denials = conn.execute(
            "SELECT event_type FROM auth_events WHERE event_type = 'authorization_denied'"
        ).fetchall()
        assert len(denials) >= 1

        # 2. Register harvest batch as OPERATOR
        batch_id = register_batch(
            conn,
            batch_label="E2E-TOMATO-001",
            crop_id="tomato_firm_ripe",
            initial_weight_kg=500.0,
            origin_label="Kolar, Karnataka",
            origin_lat=13.136,
            origin_lon=78.129,
            harvest_timestamp=(now - timedelta(hours=2)).isoformat(),
            actor=operator,
        )

        # 3. Persist Gemini-assisted surface quality assessment
        raw_assessment = GeminiVisionRawAssessment(
            is_produce_image=True,
            identified_crop_name="Tomato",
            crop_identification_confidence=0.92,
            visible_observations=["Uniform red-orange skin", "No visible mold or splitting"],
            ai_inferences=["Suitable for same-day or cold-hub dispatch"],
            maturity_indicator="firm_ripe",
            maturity_confidence=0.88,
            defect_severity="low",
            visible_defect_indicators=[],
            defect_confidence=0.86,
            visual_quality_category="high_visual_uniformity",
            overall_confidence=0.88,
            image_limitations=["Top crate layer only"],
        )
        validated = ValidatedVisionAssessment(
            assessment_id="assess-e2e-001",
            batch_id=batch_id,
            selected_crop_id="tomato_firm_ripe",
            selected_crop_name="Tomato (Firm Ripe)",
            model_name="gemini-3.8-flash",
            model_version="3.8",
            assessed_at=now.isoformat().replace("+00:00", "Z"),
            image_sha256="a" * 64,
            image_reference="e2e_sample_crate.jpg",
            raw_assessment=raw_assessment,
            crop_match_status="matched",
            maturity_validation_status="supported",
            validated_ripeness_stage="ripe",
            human_review_required=True,
            human_review_recommendation="HUMAN_VERIFICATION_RECOMMENDED",
        )
        proposal = propose_uncalibrated_q_eff(validated)
        persist_vision_assessment_for_batch(
            conn,
            actor=operator,
            batch_id=batch_id,
            assessment=validated,
            proposal=proposal,
        )

        # 4. Mandatory human review: self-approval blocked, reviewer approves
        with pytest.raises(PermissionError):
            apply_human_vision_review(
                conn,
                batch_id=batch_id,
                review=HumanQualityReview(
                    reviewer_id=operator.user_id,
                    decision="accept_unmodified",
                    effective_quality_factor=proposal.proposed_q_eff,
                    defect_severity="low",
                    notes="Self-approval attempt",
                    reviewed_at=now.isoformat().replace("+00:00", "Z"),
                ),
                actor=operator,
            )
        apply_human_vision_review(
            conn,
            batch_id=batch_id,
            review=HumanQualityReview(
                reviewer_id=reviewer.user_id,
                decision="manual_override",
                effective_quality_factor=0.90,
                defect_severity="low",
                notes="Verified surface quality observations and approved Q_eff=0.90",
                reviewed_at=now.isoformat().replace("+00:00", "Z"),
            ),
            actor=reviewer,
        )

        # 5. Persist verified mandi, AGMARKNET 2.0 price, Open-Meteo weather, and cold hubs
        conn.execute(
            """
            INSERT INTO market_locations (
                market_id, market_name, agmarknet_market_name, district, state,
                latitude, longitude, default_commission_pct, default_cess_pct, is_verified
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("mkt_bengaluru", "Bengaluru APMC", "Bengaluru", "Bengaluru", "Karnataka", 12.9716, 77.5946, 0.04, 0.01, 1),
        )
        conn.execute(
            """
            INSERT INTO cold_storage_facilities (
                facility_id, facility_name, district, state, latitude, longitude,
                chamber_temp_c, chamber_rh_pct, available_capacity_kg,
                operational_status, ethylene_zone, daily_fee_inr_per_kg,
                handling_fee_inr_per_kg, is_verified
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "hub_unverified", "Unverified Depot", "Kolar", "Karnataka", 13.10, 78.10,
                13.0, 88.0, 2000.0, "active", "compatible", 0.80, 0.30, 0,
            ),
        )
        norm_price = normalise_record(
            RawMandiRecord(
                state="Karnataka",
                district="Bengaluru",
                market="Bengaluru",
                commodity="Tomato",
                variety="Local",
                grade="FAQ",
                arrival_date=now.strftime("%d/%m/%Y"),
                min_price=2800.0,
                max_price=3600.0,
                modal_price=3200.0,
            ),
            fetch_timestamp_utc=now,
            target_crop_id="tomato_firm_ripe",
        ).model_copy(update={"market_id": "mkt_bengaluru"})
        MandiPriceRepository(conn).upsert_many([norm_price], actor=operator)
        save_weather_observations(
            conn,
            WeatherFetchResult(
                origin_latitude=13.136,
                origin_longitude=78.129,
                grid_latitude=13.125,
                grid_longitude=78.125,
                fetched_at=now,
                weather_source_mode="api_observed_forecast",
                freshness_status="live",
                observations=(
                    HourlyWeatherPoint(
                        forecast_hour_utc=now,
                        temperature_2m_c=31.0,
                        relative_humidity_pct=58.0,
                    ),
                ),
            ),
            actor=operator,
            batch_id=batch_id,
        )
        conn.commit()

        # 6. Run deterministic dispatch optimization with both eligible & unverified cold hubs
        entry = CropRegistry.get_active_entry(conn, "tomato_firm_ripe")
        profile = entry.profile
        params = entry.parameters
        batch_input = build_batch_input_from_stored_batch(conn, batch_id, actor=operator)

        eligible_hub = ColdHubInput(
            facility_id="hub_verified",
            facility_name="Kolar Pre-Cool Hub",
            latitude=13.14,
            longitude=78.13,
            chamber_temp_c=13.0,
            chamber_rh_pct=88.0,
            available_capacity_kg=2000.0,
            operational_status="active",
            ethylene_zone="compatible",
            daily_fee_inr_per_kg=1.20,
            handling_fee_inr_per_kg=0.50,
            is_verified=True,
            verified_at=now.isoformat(),
            verification_source="fpo_audit",
            capacity_confirmed_at=now.isoformat(),
            capacity_ttl_hours=24.0,
        )
        unverified_hub = ColdHubInput(
            facility_id="hub_unverified",
            facility_name="Unverified Depot",
            latitude=13.10,
            longitude=78.10,
            chamber_temp_c=13.0,
            chamber_rh_pct=88.0,
            available_capacity_kg=2000.0,
            operational_status="active",
            ethylene_zone="compatible",
            daily_fee_inr_per_kg=0.80,
            handling_fee_inr_per_kg=0.30,
            is_verified=False,
            verified_at=None,
            verification_source=None,
            capacity_confirmed_at=None,
            capacity_ttl_hours=24.0,
        )
        weather_seg = WeatherSegment(
            segment_name="origin_to_mandi",
            duration_hours=3.0,
            air_temp_c=31.0,
            relative_humidity_pct=58.0,
        )
        market_quote = MarketQuoteInput(
            market_id="mkt_bengaluru",
            market_name="Bengaluru APMC",
            latitude=12.9716,
            longitude=77.5946,
            modal_price_inr_per_kg=32.0,
            min_price_inr_per_kg=28.0,
            max_price_inr_per_kg=36.0,
            base_price_source="observed_agmarknet",
            price_observed_at=now.isoformat(),
            commission_pct=4.0,
            cess_pct=1.0,
        )
        cost_cfg = CostConfigInput(
            pack_cost_per_kg=1.0,
            precool_cost_per_kg=0.5,
            loading_cost_per_kg=0.3,
            unloading_cost_per_kg=0.3,
            hub_transfer_cost_per_kg=0.4,
            transport_base_inr=500.0,
            transport_rate_per_km=12.0,
        )
        candidates = [
            DispatchCandidateInput(
                strategy_type="direct_dispatch",
                market=market_quote,
                ambient_segments=[weather_seg],
            ),
            DispatchCandidateInput(
                strategy_type="precool_and_hold_dispatch",
                market=market_quote,
                cold_hub=unverified_hub,
                hold_hours=24.0,
                ambient_segments=[weather_seg],
            ),
        ]

        run_result = run_dispatch_optimization(
            batch=batch_input,
            profile=profile,
            params=params,
            crop_param_id=entry.param_id,
            candidates=candidates,
            cost_config=cost_cfg,
            price_adj=PriceAdjustmentConfig(),
            evaluation_time=now,
            conn=conn,
            actor=operator,
        )
        assert len(run_result.ranked_feasible_options) == 1
        assert len(run_result.blocked_options) == 1
        assert run_result.blocked_options[0].rejection_reason == "UNVERIFIED_FACILITY"

        rec_ids = save_recommendation_run(conn, run_result, actor=operator)
        assert len(rec_ids) == 2

        # 7. Record actual outcome and verify tenant-scoped Reports & History
        conn.execute(
            """
            INSERT INTO actual_batch_outcomes (
                organization_id, batch_id, chosen_rec_id,
                actual_market_id, actual_sold_weight_kg, actual_spoilage_kg,
                actual_sale_price_inr_per_kg, actual_total_costs_inr,
                actual_net_return_inr, farmer_notes, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                DEFAULT_PILOT_ORG_ID,
                batch_id,
                rec_ids[0],
                "mkt_bengaluru",
                470.0,
                30.0,
                31.5,
                1850.0,
                12955.0,
                "E2E verified outcome",
                now.isoformat(),
            ),
        )
        conn.commit()

        kolar_reports = load_organization_reports(conn, actor=operator)
        assert len(kolar_reports.batches) == 1
        assert len(kolar_reports.recommendations) == 2
        assert len(kolar_reports.outcomes) == 1

        nasik_reports = load_organization_reports(conn, actor=other_org_manager)
        assert nasik_reports.batches == []
        assert nasik_reports.recommendations == []
        assert nasik_reports.outcomes == []
        assert eligible_hub.is_verified is True
    finally:
        conn.close()
