"""Stage 2 tests: multi-market variety selection, explainability card, and review diff."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from authz_test_utils import create_test_context
from harvestshield.authz import Role
from harvestshield.db.schema import initialize_database
from harvestshield.domain.crop_registry import CropRegistry
from harvestshield.integrations.market_prices.exceptions import MarketPriceUnavailableError
from harvestshield.integrations.market_prices.models import NormalizedMandiPrice
from harvestshield.integrations.market_prices.service import MandiPriceService
from harvestshield.ui.explainability import (
    build_explainable_quality_card,
    build_human_review_diff,
)


def _seed_two_markets_and_prices(db_path: Path) -> None:
    conn = initialize_database(db_path)
    try:
        CropRegistry.seed_defaults(conn)
        conn.executemany(
            """
            INSERT INTO market_locations (
                market_id, market_name, agmarknet_market_name, district, state,
                latitude, longitude, default_commission_pct, default_cess_pct, is_verified
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0.0, 0.0, 1)
            """,
            [
                ("kolar_apmc", "Kolar APMC", "Kolar APMC", "Kolar", "Karnataka", 13.13, 78.13),
                ("bengaluru_apmc", "Bengaluru APMC", "Bengaluru", "Bengaluru", "Karnataka", 12.9716, 77.5946),
            ],
        )
        actor = create_test_context(
            conn, username="stage2_market_operator", role=Role.OPERATOR
        )
        conn.execute(
            """
            INSERT INTO harvest_batches (
                organization_id, batch_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
                origin_label, origin_lat, origin_lon, ai_assessment_id,
                ai_quality_factor, ai_confidence, ai_defect_severity,
                human_review_status, effective_quality_factor
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'accepted_unmodified', ?)
            """,
            (
                actor.organization_id,
                "batch-stage2-001",
                "tomato_firm_ripe",
                "Stage 2 Tomato Lot",
                "2026-12-05T08:00:00+05:30",
                100.0,
                "Kolar, Karnataka",
                13.1367,
                78.1292,
                "assess-stage2-001",
                0.90,
                0.85,
                "low",
                0.90,
            ),
        )
        now_utc = datetime.now(timezone.utc)
        fresh_date = now_utc.date().isoformat()
        stale_date = (now_utc.date() - timedelta(days=14)).isoformat()

        service = MandiPriceService(conn, actor=actor)
        for market_id, market_name, district, variety, arr_date, modal_q in [
            ("kolar_apmc", "Kolar APMC", "Kolar", "Local", fresh_date, 1800.0),
            ("kolar_apmc", "Kolar APMC", "Kolar", "Hybrid", fresh_date, 2200.0),
            ("bengaluru_apmc", "Bengaluru APMC", "Bengaluru", "Hybrid", fresh_date, 2600.0),
            ("bengaluru_apmc", "Bengaluru APMC", "Bengaluru", "Desi", stale_date, 1500.0),
        ]:
            service._repo.upsert(
                NormalizedMandiPrice(
                    state="Karnataka",
                    district=district,
                    agmarknet_market_name=market_name,
                    market_id=market_id,
                    agmarknet_commodity="Tomato",
                    variety=variety,
                    grade="Not reported",
                    crop_id="tomato_firm_ripe",
                    commodity_mapping_status="matched",
                    arrival_date_raw=arr_date,
                    arrival_date_iso=arr_date,
                    modal_price_inr_per_quintal=modal_q,
                    modal_price_inr_per_kg=modal_q / 100.0,
                    price_unit_raw="Rs./Quintal",
                    source_name="AGMARKNET 2.0",
                    resource_id="agmarknet-v2-public",
                    source_identifier="agmarknet-v2-public",
                    source_endpoint="https://api.agmarknet.gov.in/v1/prices-and-arrivals/market-price/lastweek",
                    fetch_timestamp_utc=now_utc,
                )
            )
        conn.commit()
    finally:
        conn.close()


def test_multi_market_variety_listing_and_explicit_variety_selection(tmp_path: Path) -> None:
    db_path = tmp_path / "stage2_prices.db"
    _seed_two_markets_and_prices(db_path)

    conn = initialize_database(db_path)
    try:
        service = MandiPriceService(conn)
        now_utc = datetime.now(timezone.utc)
        obs = service.list_crop_market_observations(crop_id="tomato_firm_ripe", now_utc=now_utc)
        assert len(obs) == 4
        stale_items = [item for item in obs if item["variety"] == "Desi"]
        assert len(stale_items) == 1
        assert stale_items[0]["freshness_status"] == "stale"
        assert stale_items[0]["is_historical"] is True

        # Without variety on Kolar APMC (which has Local & Hybrid on same date), fail closed.
        with pytest.raises(MarketPriceUnavailableError, match="Multiple varieties"):
            service.get_market_quote_input_for_optimizer(
                market_id="kolar_apmc", crop_id="tomato_firm_ripe", now_utc=now_utc
            )

        # With explicit variety="Hybrid", both Kolar & Bengaluru resolve cleanly.
        kolar_quote = service.get_market_quote_input_for_optimizer(
            market_id="kolar_apmc", crop_id="tomato_firm_ripe", variety="Hybrid", now_utc=now_utc
        )
        blr_quote = service.get_market_quote_input_for_optimizer(
            market_id="bengaluru_apmc", crop_id="tomato_firm_ripe", variety="Hybrid", now_utc=now_utc
        )
        assert kolar_quote.modal_price_inr_per_kg == pytest.approx(22.0)
        assert blr_quote.modal_price_inr_per_kg == pytest.approx(26.0)
    finally:
        conn.close()


def test_explainable_quality_card_and_human_review_diff() -> None:
    payload = {
        "assessment": {
            "assessment_id": "assess-001",
            "model_name": "gemini-3.8-flash",
            "assessed_at": "2026-12-06T05:00:00Z",
            "crop_match_status": "matched",
            "validated_ripeness_stage": "ripe",
            "uncertainty_flags": ["LOW_CONFIDENCE"],
            "raw_assessment": {
                "identified_crop_name": "Tomato",
                "visual_quality_category": "moderate_visual_wear",
                "maturity_indicator": "firm_ripe",
                "defect_severity": "low",
                "overall_confidence": 0.58,
                "visible_observations": ["Uniform red-orange skin on top crate layer"],
                "visible_defect_indicators": ["Minor surface scuffing on 2 fruits"],
                "ai_inferences": ["Likely harvested within last 24 hours"],
                "image_limitations": ["Lower crate layers occluded"],
            },
        },
        "q_eff_proposal": {
            "proposed_q_eff": 0.75,
            "auto_apply_blocked": True,
            "block_reasons": ["LOW_CONFIDENCE"],
            "mapping_rationale": "Uncalibrated heuristic = 0.80 - 0.05 = 0.75",
        },
    }
    card = build_explainable_quality_card(payload, low_confidence_threshold=0.65)
    assert card.overall_confidence == pytest.approx(0.58)
    assert "Low (< 65%)" in card.confidence_band
    assert card.visible_observations == ("Uniform red-orange skin on top crate layer",)
    assert card.ai_inferences == ("Likely harvested within last 24 hours",)
    assert "never as a mathematical" in card.confidence_guardrail_note
    assert "Not food-safety certification" in card.scope_disclaimer

    batch_row = {
        "human_review_status": "manually_overridden",
        "human_reviewer_id": "rev-01",
        "human_reviewed_at": "2026-12-06T05:10:00Z",
        "human_review_notes": "Checked lower crate layer in person; firmness is higher.",
        "human_override_used": 1,
        "effective_quality_factor": 0.85,
        "ai_defect_severity": "none",
    }
    diff = build_human_review_diff(batch_row, audit={"ai_assessment_payload": payload})
    assert diff.ai_proposed_q_eff == pytest.approx(0.75)
    assert diff.human_effective_q_eff == pytest.approx(0.85)
    assert diff.q_eff_delta == pytest.approx(0.10)
    assert diff.ai_defect_severity == "low"
    assert diff.human_defect_severity == "none"
    assert diff.human_override_used is True


def test_dispatch_optimizer_ui_populates_variety_selector(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, auth_token_factory
) -> None:
    db_path = tmp_path / "stage2_ui.db"
    _seed_two_markets_and_prices(db_path)

    monkeypatch.setenv("HARVESTSHIELD_DB_PATH", str(db_path))
    page_path = Path(__file__).resolve().parents[1] / "pages" / "5_Dispatch_Optimizer.py"
    app = AppTest.from_file(str(page_path), default_timeout=60)
    app.session_state["auth_session_token"] = auth_token_factory(
        db_path, role=Role.OPERATOR
    )
    app.run(timeout=60)

    assert not app.exception
    variety_box = next(
        box for box in app.selectbox if "Crop variety filter" in box.label
    )
    assert "Hybrid" in variety_box.options
    assert "Local" in variety_box.options
    assert "Desi" in variety_box.options


def test_human_review_diff_for_rejected_and_accepted_batches() -> None:
    payload = {
        "assessment": {"raw_assessment": {"defect_severity": "none"}},
        "q_eff_proposal": {"proposed_q_eff": 0.95},
    }
    rejected_row = {
        "human_review_status": "rejected_mismatch_or_invalid",
        "human_reviewer_id": "rev-01",
        "human_reviewed_at": "2026-12-06T09:00:00Z",
        "human_review_notes": "Image showed wrong crop.",
        "human_override_used": 1,  # Legacy DB value should still not display as override.
        "ai_quality_factor": 0.95,
        "effective_quality_factor": 1.00,
        "ai_defect_severity": "none",
    }
    rej_diff = build_human_review_diff(rejected_row, audit={"ai_assessment_payload": payload})
    assert rej_diff.ai_proposed_q_eff == pytest.approx(0.95)
    assert rej_diff.human_effective_q_eff is None
    assert rej_diff.q_eff_delta is None
    assert rej_diff.human_override_used is False
    assert rej_diff.human_defect_severity == "Not approved"

    accepted_row = {
        "human_review_status": "accepted_unmodified",
        "human_reviewer_id": "rev-01",
        "human_reviewed_at": "2026-12-06T09:05:00Z",
        "human_review_notes": "Matches crate surface.",
        "human_override_used": 0,
        "ai_quality_factor": 0.95,
        "effective_quality_factor": 0.95,
        "ai_defect_severity": "none",
    }
    acc_diff = build_human_review_diff(accepted_row, audit={"ai_assessment_payload": payload})
    assert acc_diff.ai_proposed_q_eff == pytest.approx(0.95)
    assert acc_diff.human_effective_q_eff == pytest.approx(0.95)
    assert acc_diff.q_eff_delta == pytest.approx(0.0)
    assert acc_diff.human_override_used is False


def test_reports_history_masks_unapproved_q_eff_for_rejected_batch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, auth_token_factory
) -> None:
    db_path = tmp_path / "rejected_history.db"
    conn = initialize_database(db_path)
    try:
        CropRegistry.seed_defaults(conn)
        actor = create_test_context(
            conn, username="stage2_report_operator", role=Role.OPERATOR
        )
        conn.execute(
            """
            INSERT INTO harvest_batches (
                organization_id, batch_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
                origin_label, origin_lat, origin_lon, ai_assessment_id,
                ai_quality_factor, ai_confidence, ai_defect_severity,
                human_review_status, human_override_used, effective_quality_factor
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'rejected_mismatch_or_invalid', 1, 1.0)
            """,
            (
                actor.organization_id,
                "batch-rej-hist-001",
                "tomato_firm_ripe",
                "HS-MK-TOMATO-TEST-001",
                "2026-12-06T08:00:00+05:30",
                100.0,
                "Kolar, Karnataka",
                13.1367,
                78.1292,
                "assess-rej-001",
                0.95,
                0.92,
                "none",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setenv("HARVESTSHIELD_DB_PATH", str(db_path))
    page_path = Path(__file__).resolve().parents[1] / "pages" / "6_Reports_History.py"
    app = AppTest.from_file(str(page_path), default_timeout=60)
    app.session_state["auth_session_token"] = auth_token_factory(
        db_path, role=Role.OPERATOR
    )
    app.run(timeout=60)

    assert not app.exception
    batch_df = app.dataframe[0].value
    assert batch_df.loc[0, "Effective quality factor"] == "Not approved (Rejected)"
    assert any(
        m.label == "Human effective Q_eff" and m.value == "Not approved"
        for m in app.metric
    )
    assert any("Override used: `No (rejected)`" in c.value for c in app.caption)


def _seed_fresh_weather_for_origin(db_path: Path, batch_id: str) -> None:
    from authz_test_utils import create_test_context
    from harvestshield.integrations.weather.models import HourlyWeatherPoint, WeatherFetchResult
    from harvestshield.integrations.weather.repository import save_weather_observations

    now_utc = datetime.now(timezone.utc)
    base_hour = now_utc.replace(minute=0, second=0, microsecond=0)
    conn = initialize_database(db_path)
    try:
        actor = create_test_context(conn, username="weather_operator", role=Role.OPERATOR)
        save_weather_observations(
            conn,
            WeatherFetchResult(
                origin_latitude=13.1367,
                origin_longitude=78.1292,
                fetched_at=now_utc,
                freshness_status="live",
                weather_source_mode="api_observed_forecast",
                observations=[
                    HourlyWeatherPoint(
                        forecast_hour_utc=base_hour + timedelta(hours=i),
                        temperature_2m_c=28.0,
                        relative_humidity_pct=65.0,
                    )
                    for i in range(6)
                ],
            ),
            actor=actor,
            batch_id=batch_id,
        )
        conn.commit()
    finally:
        conn.close()


def test_dispatch_optimizer_submission_succeeds_without_contradictory_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_token_factory
) -> None:
    db_path = tmp_path / "dispatch_submit.sqlite3"
    _seed_two_markets_and_prices(db_path)
    _seed_fresh_weather_for_origin(db_path, batch_id="batch-stage2-001")

    monkeypatch.setenv("HARVESTSHIELD_DB_PATH", str(db_path))
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)

    page_path = Path(__file__).resolve().parents[1] / "pages" / "5_Dispatch_Optimizer.py"
    app = AppTest.from_file(str(page_path), default_timeout=60)
    app.session_state["auth_session_token"] = auth_token_factory(
        db_path, role=Role.OPERATOR
    )
    app.run(timeout=60)
    assert not app.exception

    app.button(key="load_cost_preset").click().run(timeout=60)
    assert not app.exception

    run_buttons = [b for b in app.button if b.label == "Run dispatch optimization"]
    assert len(run_buttons) == 1
    run_buttons[0].click().run(timeout=60)

    assert not app.exception
    assert any("Optimization completed and saved" in s.value for s in app.success)
    assert not app.error

    expected_date = datetime.now(timezone.utc).date().isoformat()
    price_date_dfs = [df.value for df in app.dataframe if "Price date" in df.value.columns]
    assert len(price_date_dfs) == 1
    rankings_df = price_date_dfs[0]
    assert all(val == expected_date for val in rankings_df["Price date"])

    conn = initialize_database(db_path)
    try:
        count = conn.execute("SELECT COUNT(*) FROM dispatch_recommendations").fetchone()[0]
        assert count == 1
    finally:
        conn.close()


def test_dispatch_optimizer_handles_missing_price_date_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_token_factory
) -> None:
    db_path = tmp_path / "dispatch_missing_date.sqlite3"
    _seed_two_markets_and_prices(db_path)
    _seed_fresh_weather_for_origin(db_path, batch_id="batch-stage2-001")

    original_get_quote = MandiPriceService.get_market_quote_input_for_optimizer

    def _quote_with_missing_date(
        self: MandiPriceService,
        *,
        market_id: str,
        crop_id: str,
        grade: str = "FAQ",
        variety: str | None = None,
        now_utc: datetime | None = None,
    ):
        quote = original_get_quote(
            self,
            market_id=market_id,
            crop_id=crop_id,
            grade=grade,
            variety=variety,
            now_utc=now_utc,
        )
        return quote.model_copy(update={"price_observed_at": ""})

    monkeypatch.setattr(
        MandiPriceService,
        "get_market_quote_input_for_optimizer",
        _quote_with_missing_date,
    )
    monkeypatch.setenv("HARVESTSHIELD_DB_PATH", str(db_path))
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)

    page_path = Path(__file__).resolve().parents[1] / "pages" / "5_Dispatch_Optimizer.py"
    app = AppTest.from_file(str(page_path), default_timeout=60)
    app.session_state["auth_session_token"] = auth_token_factory(
        db_path, role=Role.OPERATOR
    )
    app.run(timeout=60)
    assert not app.exception

    app.button(key="load_cost_preset").click().run(timeout=60)
    assert not app.exception

    run_buttons = [b for b in app.button if b.label == "Run dispatch optimization"]
    assert len(run_buttons) == 1
    run_buttons[0].click().run(timeout=60)

    assert not app.exception
    assert any("Optimization completed and saved" in s.value for s in app.success)
    assert not app.error

    price_date_dfs = [df.value for df in app.dataframe if "Price date" in df.value.columns]
    assert len(price_date_dfs) == 1
    rankings_df = price_date_dfs[0]
    assert all(val == "Unavailable" for val in rankings_df["Price date"])
