"""Stage A tests: DatabaseConnection contract, PostgreSQL schema parity, and live PG integration."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from harvestshield.config import AppConfig
from harvestshield.db import (
    EXPECTED_TABLES,
    check_database_health,
    execute_backend_sql,
    initialize_database_for_config,
    insert_returning_id_any,
    is_postgres_connection,
    redact_database_url,
    sql_for_backend,
)
from harvestshield.db.postgres_schema import (
    POSTGRES_INITIAL_MIGRATION_VERSION,
    POSTGRES_SCHEMA_STATEMENTS,
    apply_postgres_migrations,
)
from harvestshield.domain.crop_registry import CropRegistry
from harvestshield.engine import (
    BatchInput,
    CostConfigInput,
    DispatchCandidateInput,
    MarketQuoteInput,
    PriceAdjustmentConfig,
    WeatherSegment,
    run_dispatch_optimization,
    save_recommendation_run,
)


def test_redact_database_url_scrubs_credentials() -> None:
    url = "postgresql://postgres.abc:MySecretPass123@aws-0-ap-south-1.pooler.supabase.com:5432/postgres?sslmode=require"
    msg = f"connection failed for {url}"
    redacted = redact_database_url(msg, url)
    assert "MySecretPass123" not in redacted
    assert "[REDACTED_DATABASE_URL]" in redacted

    generic = redact_database_url("could not connect to postgresql://user:AnotherSecret@127.0.0.1:5432/db")
    assert "AnotherSecret" not in generic
    assert "[REDACTED]" in generic


def test_database_connection_sqlite_commit_rollback_and_reuse(tmp_path: Path) -> None:
    db_path = tmp_path / "stage_a_sqlite.db"
    cfg = AppConfig.from_env(db_path_override=db_path, database_url_override="")
    assert cfg.database_backend == "sqlite"

    conn = initialize_database_for_config(cfg)
    try:
        assert conn.backend == "sqlite"
        assert "harvest_batches" in conn.table_columns("harvest_batches") or "batch_id" in conn.table_columns("harvest_batches")

        with conn:
            conn.execute(
                """
                INSERT INTO market_locations (
                    market_id, market_name, agmarknet_market_name, district, state,
                    latitude, longitude, is_verified
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1)
                """,
                ("mkt_a", "Market A", "Market A", "Kolar", "Karnataka", 13.13, 78.13),
            )

        # Deliberate FK error inside transaction must roll back without breaking connection reuse.
        with pytest.raises(sqlite3.IntegrityError):
            with conn:
                conn.execute(
                    """
                    INSERT INTO market_locations (
                        market_id, market_name, agmarknet_market_name, district, state,
                        latitude, longitude, is_verified
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 1)
                    """,
                    ("mkt_b", "Market B", "Market B", "Kolar", "Karnataka", 13.14, 78.14),
                )
                conn.execute(
                    """
                    INSERT INTO harvest_batches (
                        batch_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
                        origin_label, origin_lat, origin_lon, effective_quality_factor
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    ("b_bad", "nonexistent_crop", "Bad", "2026-12-06T08:00:00Z", 10.0, "Kolar", 13.13, 78.13, 1.0),
                )

        # mkt_b must have been rolled back; mkt_a remains; connection is still usable.
        rows = conn.execute("SELECT market_id FROM market_locations ORDER BY market_id").fetchall()
        assert [r["market_id"] for r in rows] == ["mkt_a"]

        with conn:
            conn.execute(
                """
                INSERT INTO market_locations (
                    market_id, market_name, agmarknet_market_name, district, state,
                    latitude, longitude, is_verified
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1)
                """,
                ("mkt_c", "Market C", "Market C", "Kolar", "Karnataka", 13.15, 78.15),
            )
        rows_after = conn.execute("SELECT market_id FROM market_locations ORDER BY market_id").fetchall()
        assert [r["market_id"] for r in rows_after] == ["mkt_a", "mkt_c"]
    finally:
        conn.close()


def test_health_check_sqlite_and_redacted_postgres_failure(tmp_path: Path) -> None:
    ok_status = check_database_health(db_path=tmp_path / "health.db")
    assert ok_status.backend == "sqlite"
    assert ok_status.ok is True
    assert ok_status.error_summary is None

    bad_url = "postgresql://postgres:TopSecretPw99@127.0.0.1:1/nonexistent?sslmode=disable"
    bad_status = check_database_health(database_url=bad_url, connect_timeout_seconds=1)
    assert bad_status.backend == "postgresql"
    assert bad_status.ok is False
    assert bad_status.error_summary is not None
    assert "TopSecretPw99" not in bad_status.error_summary


def test_postgres_schema_covers_all_expected_tables_and_indexes() -> None:
    joined = "\n".join(POSTGRES_SCHEMA_STATEMENTS)
    for table in EXPECTED_TABLES:
        assert f"CREATE TABLE IF NOT EXISTS {table}" in joined
    assert "CREATE TABLE IF NOT EXISTS schema_migrations" in joined
    assert "idx_crop_params_active" in joined
    assert "idx_rec_unique_scenario" in joined
    assert "DOUBLE PRECISION" in joined
    assert "GENERATED BY DEFAULT AS IDENTITY" in joined
    assert "AUTOINCREMENT" not in joined


def test_live_postgres_integration_if_configured() -> None:
    pg_url = os.environ.get("HARVESTSHIELD_TEST_POSTGRES_URL", "").strip()
    if not pg_url:
        pytest.skip("HARVESTSHIELD_TEST_POSTGRES_URL is not set; live PostgreSQL test skipped.")

    # 6. Health check & credential redaction on live PG
    health = check_database_health(database_url=pg_url, connect_timeout_seconds=10)
    assert health.backend == "postgresql"
    assert health.ok is True
    assert health.error_summary is None

    cfg = AppConfig.from_env(database_url_override=pg_url)
    conn = initialize_database_for_config(cfg)
    try:
        assert conn.backend == "postgresql"

        # 1. Repeated initialization is idempotent
        second_run = apply_postgres_migrations(conn)
        assert second_run == []
        conn2 = initialize_database_for_config(cfg)
        conn2.close()

        mig = conn.execute(
            "SELECT version FROM schema_migrations WHERE version = %s",
            (POSTGRES_INITIAL_MIGRATION_VERSION,),
        ).fetchone()
        assert mig is not None

        # 2. All 9 tables & key indexes exist in PostgreSQL
        table_rows = conn.execute(
            """
            SELECT table_name FROM information_schema.tables
            WHERE table_schema = current_schema()
            """
        ).fetchall()
        existing_tables = {str(r["table_name"]) for r in table_rows}
        for tbl in EXPECTED_TABLES:
            assert tbl in existing_tables

        idx_rows = conn.execute(
            """
            SELECT indexname FROM pg_indexes
            WHERE schemaname = current_schema()
            """
        ).fetchall()
        idx_names = {str(r["indexname"]) for r in idx_rows}
        assert "idx_crop_params_active" in idx_names
        assert "idx_rec_unique_scenario" in idx_names

        # 3 & 4 & 5. Synthetic insert, commit, FK-error rollback, and connection reuse
        test_mkt_id = "pg_test_mkt_001"
        with conn:
            conn.execute(
                """
                INSERT INTO market_locations (
                    market_id, market_name, agmarknet_market_name, district, state,
                    latitude, longitude, is_verified
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, 1)
                ON CONFLICT (market_id) DO NOTHING
                """,
                (test_mkt_id, "PG Test Mandi", "PG Test Mandi", "Kolar", "Karnataka", 13.13, 78.13),
            )

        with pytest.raises(Exception):
            with conn:
                conn.execute(
                    """
                    INSERT INTO market_locations (
                        market_id, market_name, agmarknet_market_name, district, state,
                        latitude, longitude, is_verified
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, 1)
                    """,
                    ("pg_test_mkt_rolled_back", "Rolled Back", "Rolled Back", "Kolar", "Karnataka", 13.14, 78.14),
                )
                # Deliberate FK violation: nonexistent crop_id
                conn.execute(
                    """
                    INSERT INTO harvest_batches (
                        batch_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
                        origin_label, origin_lat, origin_lon, effective_quality_factor
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    ("pg_bad_batch", "nonexistent_crop", "Bad", "2026-12-06T08:00:00Z", 10.0, "Kolar", 13.13, 78.13, 1.0),
                )

        rolled_back = conn.execute(
            "SELECT market_id FROM market_locations WHERE market_id = %s",
            ("pg_test_mkt_rolled_back",),
        ).fetchone()
        assert rolled_back is None

        # Connection remains usable after rollback; clean up synthetic row
        with conn:
            conn.execute("DELETE FROM market_locations WHERE market_id = %s", (test_mkt_id,))
        row = conn.execute("SELECT 1 AS ok").fetchone()
        assert row is not None and row["ok"] == 1

        # Stage B1 live PG test: CropRegistry + save_recommendation_run with RETURNING
        CropRegistry.seed_defaults(conn)
        entry = CropRegistry.get_active_entry(conn, "tomato_firm_ripe")
        assert entry.param_id > 0

        from datetime import datetime, timezone
        now_utc = datetime.now(timezone.utc)
        synth_batch_id = "pg_b1_synth_batch"
        synth_mkt_id = "pg_b1_synth_mkt"
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO market_locations (
                        market_id, market_name, agmarknet_market_name, district, state,
                        latitude, longitude, is_verified
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, 1)
                    ON CONFLICT (market_id) DO NOTHING
                    """,
                    (synth_mkt_id, "PG B1 Mandi", "PG B1 Mandi", "Kolar", "Karnataka", 13.13, 78.13),
                )
                conn.execute(
                    """
                    INSERT INTO harvest_batches (
                        batch_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
                        origin_label, origin_lat, origin_lon, effective_quality_factor,
                        ai_defect_severity, human_review_status
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (batch_id) DO NOTHING
                    """,
                    (
                        synth_batch_id,
                        "tomato_firm_ripe",
                        "PG B1 Synth Lot",
                        now_utc.isoformat(),
                        100.0,
                        "Kolar",
                        13.1367,
                        78.1292,
                        0.90,
                        "low",
                        "accepted_unmodified",
                    ),
                )
            opt_res = run_dispatch_optimization(
                batch=BatchInput(
                    batch_id=synth_batch_id,
                    crop_id="tomato_firm_ripe",
                    initial_weight_kg=100.0,
                    origin_lat=13.1367,
                    origin_lon=78.1292,
                    effective_quality_factor=0.90,
                    defect_severity="low",
                    source_review_status="accepted_unmodified",
                ),
                profile=entry.profile,
                params=entry.parameters,
                crop_param_id=entry.param_id,
                candidates=[
                    DispatchCandidateInput(
                        strategy_type="direct_dispatch",
                        market=MarketQuoteInput(
                            market_id=synth_mkt_id,
                            market_name="PG B1 Mandi",
                            latitude=13.13,
                            longitude=78.13,
                            modal_price_inr_per_kg=20.0,
                            base_price_source="observed_agmarknet",
                            price_observed_at=now_utc.date().isoformat(),
                            commission_pct=0.0,
                            cess_pct=0.0,
                        ),
                        ambient_segments=[
                            WeatherSegment(
                                duration_hours=2.0,
                                air_temp_c=28.0,
                                relative_humidity_pct=65.0,
                                crate_heat_offset_c=1.0,
                                segment_kind="ambient_transit",
                            )
                        ],
                    )
                ],
                cost_config=CostConfigInput(
                    pack_cost_per_kg=1.0,
                    precool_cost_per_kg=0.5,
                    loading_cost_per_kg=0.3,
                    unloading_cost_per_kg=0.3,
                    hub_transfer_cost_per_kg=0.4,
                    transport_base_inr=300.0,
                    transport_rate_per_km=15.0,
                ),
                price_adj=PriceAdjustmentConfig(is_calibrated=False),
                evaluation_time=now_utc,
            )
            rec_ids = save_recommendation_run(conn, opt_res)
            assert len(rec_ids) == 1
            assert isinstance(rec_ids[0], int) and rec_ids[0] > 0
        finally:
            with conn:
                conn.execute("DELETE FROM dispatch_recommendations WHERE batch_id = %s", (synth_batch_id,))
                conn.execute("DELETE FROM harvest_batches WHERE batch_id = %s", (synth_batch_id,))
                conn.execute("DELETE FROM market_locations WHERE market_id = %s", (synth_mkt_id,))
    finally:
        conn.close()


def test_stage_b1_backend_helpers_and_sqlite_wrapper_parity(tmp_path: Path) -> None:
    from datetime import datetime, timezone

    db_path = tmp_path / "b1_wrapper.db"
    cfg = AppConfig.from_env(db_path_override=db_path, database_url_override="")
    conn = initialize_database_for_config(cfg)
    try:
        assert is_postgres_connection(conn) is False
        assert sql_for_backend(conn, sqlite_sql="SELECT ?", postgres_sql="SELECT %s") == "SELECT ?"

        CropRegistry.seed_defaults(conn)
        entries = CropRegistry.list_active_entries(conn)
        assert len(entries) == 5
        entry = CropRegistry.get_active_entry(conn, "tomato_firm_ripe")
        assert entry.param_id > 0

        now_utc = datetime.now(timezone.utc)
        with conn:
            execute_backend_sql(
                conn,
                sqlite_sql="""
                INSERT INTO market_locations (
                    market_id, market_name, agmarknet_market_name, district, state,
                    latitude, longitude, is_verified
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1)
                """,
                postgres_sql="SELECT 1",
                params=("b1_mkt", "B1 Mandi", "B1 Mandi", "Kolar", "Karnataka", 13.13, 78.13),
            )
            execute_backend_sql(
                conn,
                sqlite_sql="""
                INSERT INTO harvest_batches (
                    batch_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
                    origin_label, origin_lat, origin_lon, effective_quality_factor,
                    ai_defect_severity, human_review_status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                postgres_sql="SELECT 1",
                params=(
                    "b1_batch",
                    "tomato_firm_ripe",
                    "B1 Lot",
                    now_utc.isoformat(),
                    100.0,
                    "Kolar",
                    13.1367,
                    78.1292,
                    0.90,
                    "low",
                    "accepted_unmodified",
                ),
            )
            pk = insert_returning_id_any(
                conn,
                sqlite_sql="""
                INSERT INTO mandi_prices (
                    market_id, crop_id, variety, grade, arrival_date,
                    modal_price_inr_per_kg, source_type, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                postgres_sql="SELECT 1",
                params=(
                    "b1_mkt",
                    "tomato_firm_ripe",
                    "Local",
                    "Not reported",
                    now_utc.date().isoformat(),
                    20.0,
                    "observed_agmarknet_api",
                    now_utc.isoformat(),
                ),
            )
            assert isinstance(pk, int) and pk > 0

        opt_res = run_dispatch_optimization(
            batch=BatchInput(
                batch_id="b1_batch",
                crop_id="tomato_firm_ripe",
                initial_weight_kg=100.0,
                origin_lat=13.1367,
                origin_lon=78.1292,
                effective_quality_factor=0.90,
                defect_severity="low",
                source_review_status="accepted_unmodified",
            ),
            profile=entry.profile,
            params=entry.parameters,
            crop_param_id=entry.param_id,
            candidates=[
                DispatchCandidateInput(
                    strategy_type="direct_dispatch",
                    market=MarketQuoteInput(
                        market_id="b1_mkt",
                        market_name="B1 Mandi",
                        latitude=13.13,
                        longitude=78.13,
                        modal_price_inr_per_kg=20.0,
                        base_price_source="observed_agmarknet",
                        price_observed_at=now_utc.date().isoformat(),
                        commission_pct=0.0,
                        cess_pct=0.0,
                    ),
                    ambient_segments=[
                        WeatherSegment(
                            duration_hours=2.0,
                            air_temp_c=28.0,
                            relative_humidity_pct=65.0,
                            crate_heat_offset_c=1.0,
                            segment_kind="ambient_transit",
                        )
                    ],
                )
            ],
            cost_config=CostConfigInput(
                pack_cost_per_kg=1.0,
                precool_cost_per_kg=0.5,
                loading_cost_per_kg=0.3,
                unloading_cost_per_kg=0.3,
                hub_transfer_cost_per_kg=0.4,
                transport_base_inr=300.0,
                transport_rate_per_km=15.0,
            ),
            price_adj=PriceAdjustmentConfig(is_calibrated=False),
            evaluation_time=now_utc,
        )
        rec_ids = save_recommendation_run(conn, opt_res)
        assert len(rec_ids) == 1
        assert isinstance(rec_ids[0], int) and rec_ids[0] > 0
    finally:
        conn.close()


def test_stage_b2_repositories_and_ui_helpers_dual_backend(tmp_path: Path) -> None:
    """Verify Stage B2 repositories/helpers on SQLite DatabaseConnection and live PG if configured."""
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from harvestshield.integrations.market_prices.market_registry import verify_and_register_market
    from harvestshield.integrations.market_prices.models import NormalizedMandiPrice
    from harvestshield.integrations.market_prices.service import MandiPriceService
    from harvestshield.integrations.vision.models import (
        GeminiVisionRawAssessment,
        HumanQualityReview,
        ValidatedVisionAssessment,
    )
    from harvestshield.integrations.vision.q_eff_mapper import propose_uncalibrated_q_eff
    from harvestshield.integrations.vision.repository import (
        apply_human_vision_review,
        get_batch_vision_audit,
    )
    from harvestshield.integrations.weather.models import HourlyWeatherPoint, WeatherFetchResult
    from harvestshield.integrations.weather.repository import (
        load_cached_weather,
        save_weather_observations,
    )
    from harvestshield.ui.batches import register_batch
    from harvestshield.ui.vision import (
        list_batches_pending_vision,
        persist_vision_assessment_for_batch,
    )

    class _FakeCat:
        def resolve_market(self, *, state_name: str, market_name: str, commodity_name: str):
            return (
                SimpleNamespace(
                    market_id=991,
                    market_name=market_name,
                    state_name=state_name,
                    district_name="Kolar",
                ),
                {"cmdt_id": 65, "cmdt_name": commodity_name},
            )

    def _run_b2_workflow(conn):
        now_utc = datetime.now(timezone.utc)
        CropRegistry.seed_defaults(conn)
        mkt_id = "b2_test_mkt"
        verify_and_register_market(
            conn,
            _FakeCat(),
            market_id=mkt_id,
            market_name="B2 Test Mandi",
            state_name="Karnataka",
            district_name="Kolar",
            latitude=13.13,
            longitude=78.13,
        )

        batch_id = register_batch(
            conn,
            crop_id="tomato_firm_ripe",
            batch_label="B2 Synth Lot",
            harvest_timestamp=now_utc.isoformat(),
            initial_weight_kg=120.0,
            origin_label="Kolar",
            origin_lat=13.1367,
            origin_lon=78.1292,
        )
        pending = list_batches_pending_vision(conn)
        assert any(b["batch_id"] == batch_id for b in pending)

        raw = GeminiVisionRawAssessment(
            is_produce_image=True,
            identified_crop_name="Tomato",
            crop_identification_confidence=0.95,
            visual_quality_category="high_visual_uniformity",
            maturity_indicator="firm_ripe",
            maturity_confidence=0.90,
            defect_severity="none",
            defect_confidence=0.92,
            overall_confidence=0.92,
            visible_observations=["Uniform red surface"],
            visible_defect_indicators=[],
            ai_inferences=["Appears firm"],
            image_limitations=["Top crate layer only"],
        )
        assessed = ValidatedVisionAssessment(
            assessment_id="assess-b2-001",
            batch_id=batch_id,
            selected_crop_id="tomato_firm_ripe",
            selected_crop_name="Tomato (Firm Ripe)",
            model_name="gemini-3.8-flash",
            model_version="gemini-3.8-flash-001",
            assessed_at=now_utc.isoformat(),
            image_sha256="a" * 64,
            image_reference="sanitized://b2_test.jpg",
            crop_match_status="matched",
            maturity_validation_status="supported",
            validated_ripeness_stage="ripe",
            raw_assessment=raw,
            human_review_required=False,
            human_review_recommendation="HUMAN_VERIFICATION_RECOMMENDED",
            uncertainty_flags=[],
            disclaimers=["Not food safety certification."],
        )
        proposal = propose_uncalibrated_q_eff(assessed)
        persist_vision_assessment_for_batch(
            conn, batch_id=batch_id, assessment=assessed, proposal=proposal
        )
        apply_human_vision_review(
            conn,
            batch_id=batch_id,
            review=HumanQualityReview(
                reviewer_id="rev-b2",
                decision="manual_override",
                effective_quality_factor=0.88,
                defect_severity="low",
                notes="Verified lower crate layer.",
                reviewed_at=now_utc.isoformat(),
            ),
        )
        audit = get_batch_vision_audit(conn, batch_id)
        assert audit["human_review_status"] == "manually_overridden"
        assert audit["human_override_used"] == 1
        assert audit["effective_quality_factor"] == pytest.approx(0.88)

        price_svc = MandiPriceService(conn)
        price_id = price_svc._repo.upsert(
            NormalizedMandiPrice(
                state="Karnataka",
                district="Kolar",
                agmarknet_market_name="B2 Test Mandi",
                market_id=mkt_id,
                agmarknet_commodity="Tomato",
                variety="Local",
                grade="Not reported",
                crop_id="tomato_firm_ripe",
                commodity_mapping_status="matched",
                arrival_date_raw=now_utc.date().isoformat(),
                arrival_date_iso=now_utc.date().isoformat(),
                modal_price_inr_per_quintal=2100.0,
                modal_price_inr_per_kg=21.0,
                price_unit_raw="Rs./Quintal",
                source_name="AGMARKNET 2.0",
                resource_id="agmarknet-v2-public",
                source_identifier="agmarknet-v2-public",
                source_endpoint="https://api.agmarknet.gov.in/v1/prices-and-arrivals/market-price/lastweek",
                fetch_timestamp_utc=now_utc,
            )
        )
        assert price_id is not None and price_id > 0
        quote = price_svc.get_market_quote_input_for_optimizer(
            market_id=mkt_id, crop_id="tomato_firm_ripe", variety="Local", now_utc=now_utc
        )
        assert quote.modal_price_inr_per_kg == pytest.approx(21.0)
        obs_list = price_svc.list_crop_market_observations(
            crop_id="tomato_firm_ripe", market_ids=[mkt_id], now_utc=now_utc
        )
        assert len(obs_list) == 1

        saved_w = save_weather_observations(
            conn,
            WeatherFetchResult(
                origin_latitude=13.1367,
                origin_longitude=78.1292,
                fetched_at=now_utc,
                freshness_status="live",
                weather_source_mode="api_observed_forecast",
                observations=[
                    HourlyWeatherPoint(
                        forecast_hour_utc=now_utc.replace(minute=0, second=0, microsecond=0),
                        temperature_2m_c=27.5,
                        relative_humidity_pct=62.0,
                    )
                ],
            ),
            batch_id=batch_id,
        )
        assert saved_w == 1
        cached_w = load_cached_weather(
            conn, latitude=13.1367, longitude=78.1292, now_utc=now_utc
        )
        assert cached_w is not None and len(cached_w.observations) == 1
        return batch_id, mkt_id

    # 1. Always run against SQLite DatabaseConnection
    sqlite_cfg = AppConfig.from_env(db_path_override=tmp_path / "b2_sqlite.db", database_url_override="")
    sqlite_conn = initialize_database_for_config(sqlite_cfg)
    try:
        _run_b2_workflow(sqlite_conn)
    finally:
        sqlite_conn.close()

    # 2. Also run against live PostgreSQL when HARVESTSHIELD_TEST_POSTGRES_URL is configured
    pg_url = os.environ.get("HARVESTSHIELD_TEST_POSTGRES_URL", "").strip()
    if pg_url:
        pg_cfg = AppConfig.from_env(database_url_override=pg_url)
        pg_conn = initialize_database_for_config(pg_cfg)
        try:
            b_id, m_id = _run_b2_workflow(pg_conn)
            with pg_conn:
                pg_conn.execute("DELETE FROM weather_observations WHERE batch_id = %s", (b_id,))
                pg_conn.execute("DELETE FROM mandi_prices WHERE market_id = %s", (m_id,))
                pg_conn.execute("DELETE FROM harvest_batches WHERE batch_id = %s", (b_id,))
                pg_conn.execute("DELETE FROM market_locations WHERE market_id = %s", (m_id,))
        finally:
            pg_conn.close()


def test_stage_b3_ui_db_session_lifecycle_and_pages(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from streamlit.testing.v1 import AppTest

    from harvestshield.ui.db_session import (
        format_backend_label,
        load_ui_config,
        ui_db_session,
    )

    repo_root = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "b3_empty.db"
    monkeypatch.setenv("HARVESTSHIELD_DB_PATH", str(db_path))
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)

    cfg = load_ui_config()
    assert cfg.database_backend == "sqlite"
    assert format_backend_label(cfg) == "SQLite (Local)"

    # Verify ui_db_session closes connection even when an exception occurs.
    captured_conn = None
    with pytest.raises(RuntimeError, match="boom"):
        with ui_db_session(cfg) as conn:
            captured_conn = conn
            raise RuntimeError("boom")
    assert captured_conn is not None and captured_conn._closed is True

    # Verify Overview and empty Reports & History render cleanly without credentials.
    overview = AppTest.from_file(str(repo_root / "pages" / "1_Overview.py"), default_timeout=60).run(timeout=60)
    assert not overview.exception
    assert any("SQLite (Local)" in cap.value for cap in overview.caption)

    history = AppTest.from_file(str(repo_root / "pages" / "6_Reports_History.py"), default_timeout=60).run(timeout=60)
    assert not history.exception
    assert any("No registered batches are available yet." in info.value for info in history.info)

    # Verify label formatting masks PostgreSQL URLs.
    pg_cfg = AppConfig.from_env(
        database_url_override="postgresql://postgres:SecretPass@aws-0-ap-south-1.pooler.supabase.com:5432/postgres?sslmode=require"
    )
    label = format_backend_label(pg_cfg)
    assert label == "PostgreSQL (Persistent)"
    assert "SecretPass" not in label
    assert "supabase.com" not in label

    # If live test PG URL is set, verify Overview & Reports & History against live PostgreSQL.
    live_pg = os.environ.get("HARVESTSHIELD_TEST_POSTGRES_URL", "").strip()
    if live_pg:
        monkeypatch.setenv("HARVESTSHIELD_DATABASE_URL", live_pg)
        pg_overview = AppTest.from_file(str(repo_root / "pages" / "1_Overview.py"), default_timeout=60).run(timeout=60)
        assert not pg_overview.exception
        assert any("PostgreSQL (Persistent)" in cap.value for cap in pg_overview.caption)
        assert not any("pooler.supabase.com" in cap.value for cap in pg_overview.caption)

        pg_history = AppTest.from_file(str(repo_root / "pages" / "6_Reports_History.py"), default_timeout=60).run(timeout=60)
        assert not pg_history.exception
