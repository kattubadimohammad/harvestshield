"""Stage A tests: DatabaseConnection contract, PostgreSQL schema parity, and live PG integration."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from authz_test_utils import create_test_context
from harvestshield.authz import Role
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
    from harvestshield.db.postgres_schema import POSTGRES_OPERATIONAL_DATA_OWNERSHIP_STATEMENTS

    joined = "\n".join(
        (*POSTGRES_SCHEMA_STATEMENTS, *POSTGRES_OPERATIONAL_DATA_OWNERSHIP_STATEMENTS)
    )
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

        # 2. All expected tables & key indexes exist in PostgreSQL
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
        actor = create_test_context(
            conn, username="dispatch_operator", role=Role.OPERATOR
        )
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
                        organization_id, batch_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
                        origin_label, origin_lat, origin_lon, effective_quality_factor,
                        ai_defect_severity, human_review_status
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (batch_id) DO NOTHING
                    """,
                    (
                        actor.organization_id,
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
                actor=actor,
                conn=conn,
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
            rec_ids = save_recommendation_run(conn, opt_res, actor=actor)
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
        actor = create_test_context(conn, username="dispatch_operator", role=Role.OPERATOR)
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
                    organization_id, batch_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
                    origin_label, origin_lat, origin_lon, effective_quality_factor,
                    ai_defect_severity, human_review_status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                postgres_sql="SELECT 1",
                params=(
                    actor.organization_id,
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
            actor=actor,
            conn=conn,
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
        rec_ids = save_recommendation_run(conn, opt_res, actor=actor)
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
        operator = create_test_context(conn, username="b2_operator", role=Role.OPERATOR)
        reviewer = create_test_context(
            conn, username="b2_reviewer", role=Role.HUMAN_REVIEWER
        )
        now_utc = datetime.now(timezone.utc)
        CropRegistry.seed_defaults(conn)
        mkt_id = "b2_test_mkt"
        verify_and_register_market(
            conn,
            _FakeCat(),
            actor=operator,
            market_id=mkt_id,
            market_name="B2 Test Mandi",
            state_name="Karnataka",
            district_name="Kolar",
            latitude=13.13,
            longitude=78.13,
        )

        batch_id = register_batch(
            conn,
            actor=operator,
            crop_id="tomato_firm_ripe",
            batch_label="B2 Synth Lot",
            harvest_timestamp=now_utc.isoformat(),
            initial_weight_kg=120.0,
            origin_label="Kolar",
            origin_lat=13.1367,
            origin_lon=78.1292,
        )
        pending = list_batches_pending_vision(conn, actor=operator)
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
            conn,
            actor=operator,
            batch_id=batch_id,
            assessment=assessed,
            proposal=proposal,
        )
        apply_human_vision_review(
            conn,
            actor=reviewer,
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
        audit = get_batch_vision_audit(conn, batch_id, actor=reviewer)
        assert audit["human_review_status"] == "manually_overridden"
        assert audit["human_override_used"] == 1
        assert audit["effective_quality_factor"] == pytest.approx(0.88)

        price_svc = MandiPriceService(conn, actor=operator)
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
            actor=operator,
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
                weather_ids = [
                    row["weather_id"]
                    for row in pg_conn.execute(
                        "SELECT weather_id FROM batch_weather_associations WHERE batch_id = %s",
                        (b_id,),
                    ).fetchall()
                ]
                pg_conn.execute(
                    "DELETE FROM batch_weather_associations WHERE batch_id = %s",
                    (b_id,),
                )
                for weather_id in weather_ids:
                    pg_conn.execute(
                        """
                        DELETE FROM weather_observations w
                        WHERE weather_id = %s
                          AND NOT EXISTS (
                              SELECT 1 FROM batch_weather_associations a
                              WHERE a.weather_id = w.weather_id
                          )
                        """,
                        (weather_id,),
                    )
                pg_conn.execute("DELETE FROM mandi_prices WHERE market_id = %s", (m_id,))
                pg_conn.execute("DELETE FROM harvest_batches WHERE batch_id = %s", (b_id,))
                pg_conn.execute("DELETE FROM market_locations WHERE market_id = %s", (m_id,))
        finally:
            pg_conn.close()


def test_stage_b3_ui_db_session_lifecycle_and_pages(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, auth_token_factory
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

    token = auth_token_factory(db_path, role=Role.VIEWER)

    # Verify Overview and empty Reports & History render cleanly without credentials.
    overview = AppTest.from_file(str(repo_root / "pages" / "1_Overview.py"), default_timeout=60)
    overview.session_state["auth_session_token"] = token
    overview.run(timeout=60)
    assert not overview.exception
    assert any("SQLite (Local)" in cap.value for cap in overview.caption)

    history = AppTest.from_file(str(repo_root / "pages" / "6_Reports_History.py"), default_timeout=60)
    history.session_state["auth_session_token"] = token
    history.run(timeout=60)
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
        from authz_test_utils import _USER_PASSWORD
        from harvestshield.auth import authenticate_user, revoke_session

        monkeypatch.setenv("HARVESTSHIELD_DATABASE_URL", live_pg)
        pg_cfg = AppConfig.from_env(database_url_override=live_pg)
        pg_conn = initialize_database_for_config(pg_cfg)
        pg_session_id: str | None = None
        try:
            create_test_context(pg_conn, username="pg_b3_viewer", role=Role.VIEWER)
            pg_auth = authenticate_user(
                pg_conn, username="pg_b3_viewer", password=_USER_PASSWORD
            )
            assert pg_auth.raw_token is not None and pg_auth.session is not None
            pg_session_id = pg_auth.session.session_id

            pg_overview = AppTest.from_file(str(repo_root / "pages" / "1_Overview.py"), default_timeout=60)
            pg_overview.session_state["auth_session_token"] = pg_auth.raw_token
            pg_overview.run(timeout=60)
            assert not pg_overview.exception
            assert any("PostgreSQL (Persistent)" in cap.value for cap in pg_overview.caption)
            assert not any("pooler.supabase.com" in cap.value for cap in pg_overview.caption)

            pg_history = AppTest.from_file(str(repo_root / "pages" / "6_Reports_History.py"), default_timeout=60)
            pg_history.session_state["auth_session_token"] = pg_auth.raw_token
            pg_history.run(timeout=60)
            assert not pg_history.exception
        finally:
            if pg_session_id is not None:
                revoke_session(pg_conn, pg_session_id)
            pg_conn.close()


def test_postgres_migration_initialization_caching_and_restart_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import harvestshield.db.connection as conn_mod
    import harvestshield.db.postgres_schema as pg_schema_mod
    from harvestshield.db.schema import clear_postgres_migration_cache

    clear_postgres_migration_cache()
    pg_url = "postgresql://postgres:SecretPass@db.example.com:5432/postgres"
    cfg = AppConfig.from_env(database_url_override=pg_url)

    opened_conns: list[object] = []
    migration_calls = 0

    class _FakeConn:
        backend = "postgresql"

        def close(self) -> None:
            pass

    def _fake_open(_url: str):
        c = _FakeConn()
        opened_conns.append(c)
        return c

    def _fake_migrate(_conn) -> list[str]:
        nonlocal migration_calls
        migration_calls += 1
        return [POSTGRES_INITIAL_MIGRATION_VERSION]

    monkeypatch.setattr(conn_mod, "open_postgres_connection", _fake_open)
    monkeypatch.setattr(pg_schema_mod, "apply_postgres_migrations", _fake_migrate)

    c1 = initialize_database_for_config(cfg)
    c2 = initialize_database_for_config(cfg)
    assert c1 is not c2
    assert len(opened_conns) == 2
    assert migration_calls == 1

    # Simulated process restart clears the in-process cache.
    clear_postgres_migration_cache()
    initialize_database_for_config(cfg)
    assert migration_calls == 2
    clear_postgres_migration_cache()


def test_postgres_migration_failure_not_cached_and_redacts_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import harvestshield.db.connection as conn_mod
    import harvestshield.db.postgres_schema as pg_schema_mod
    from harvestshield.db.schema import clear_postgres_migration_cache

    clear_postgres_migration_cache()
    pg_url = "postgresql://postgres:SuperSecret99@pg-host.example.com:5432/postgres"
    cfg = AppConfig.from_env(database_url_override=pg_url)

    attempts = 0
    closed_flags: list[bool] = []

    class _FakeConn:
        backend = "postgresql"

        def close(self) -> None:
            closed_flags.append(True)

    def _fake_migrate(_conn) -> list[str]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError(f"DDL error on {pg_url}")
        return [POSTGRES_INITIAL_MIGRATION_VERSION]

    monkeypatch.setattr(conn_mod, "open_postgres_connection", lambda _url: _FakeConn())
    monkeypatch.setattr(pg_schema_mod, "apply_postgres_migrations", _fake_migrate)

    with pytest.raises(RuntimeError) as exc_info:
        initialize_database_for_config(cfg)

    assert "SuperSecret99" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert closed_flags == [True]
    assert attempts == 1

    # Retry must re-run migrations because the failed attempt was not cached.
    initialize_database_for_config(cfg)
    assert attempts == 2
    clear_postgres_migration_cache()


def test_apply_postgres_migrations_acquires_advisory_lock_and_skips_existing_version() -> None:
    from harvestshield.db.postgres_schema import (
        POSTGRES_AUTH_MIGRATION_VERSION,
        POSTGRES_MIGRATION_LOCK_KEY,
        POSTGRES_OPERATIONAL_DATA_OWNERSHIP_MIGRATION_VERSION,
        POSTGRES_ORG_OWNERSHIP_MIGRATION_VERSION,
        POSTGRES_RBAC_MIGRATION_VERSION,
    )

    executed: list[tuple[str, tuple[object, ...]]] = []
    tx_events: list[str] = []

    class _FakeResult:
        def __init__(self, rows: list[dict[str, str]]) -> None:
            self._rows = rows

        def fetchall(self) -> list[dict[str, str]]:
            return self._rows

    class _FakePgConn:
        backend = "postgresql"

        def __enter__(self):
            tx_events.append("enter")
            return self

        def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
            tx_events.append("rollback" if exc_type else "commit")
            return False

        def execute(self, sql: str, params: tuple[object, ...] = ()):
            executed.append((sql.strip(), tuple(params)))
            if "SELECT version FROM schema_migrations" in sql:
                return _FakeResult(
                    [
                        {"version": POSTGRES_INITIAL_MIGRATION_VERSION},
                        {"version": POSTGRES_AUTH_MIGRATION_VERSION},
                        {"version": POSTGRES_RBAC_MIGRATION_VERSION},
                        {"version": POSTGRES_ORG_OWNERSHIP_MIGRATION_VERSION},
                        {"version": POSTGRES_OPERATIONAL_DATA_OWNERSHIP_MIGRATION_VERSION},
                    ]
                )
            return _FakeResult([])

    applied = apply_postgres_migrations(_FakePgConn())  # type: ignore[arg-type]
    assert applied == []
    assert tx_events == ["enter", "commit"]
    assert executed[0] == ("SELECT pg_advisory_xact_lock(%s)", (POSTGRES_MIGRATION_LOCK_KEY,))
    assert "CREATE TABLE IF NOT EXISTS schema_migrations" in executed[1][0]
    assert "SELECT version FROM schema_migrations" in executed[2][0]
    assert len(executed) == 3


def test_apply_postgres_migrations_concurrent_initialization_and_rollback() -> None:
    import threading

    advisory_lock = threading.Lock()
    committed_versions: set[str] = set()
    ddl_runs = 0
    barrier = threading.Barrier(2)

    class _FakeResult:
        def __init__(self, rows: list[dict[str, str]]) -> None:
            self._rows = rows

        def fetchall(self) -> list[dict[str, str]]:
            return self._rows

    class _ConcurrentPgConn:
        backend = "postgresql"

        def __init__(self, *, fail_on_ddl: bool = False) -> None:
            self._fail_on_ddl = fail_on_ddl
            self._pending_versions: set[str] = set()
            self._locked = False

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
            if exc_type is None:
                committed_versions.update(self._pending_versions)
            self._pending_versions.clear()
            if self._locked:
                self._locked = False
                advisory_lock.release()
            return False

        def execute(self, sql: str, params: tuple[object, ...] = ()):
            nonlocal ddl_runs
            if "pg_advisory_xact_lock" in sql:
                advisory_lock.acquire()
                self._locked = True
                return _FakeResult([])
            if "SELECT version FROM schema_migrations" in sql:
                return _FakeResult([{"version": v} for v in committed_versions])
            if "INSERT INTO schema_migrations" in sql and params:
                self._pending_versions.add(str(params[0]))
                return _FakeResult([])
            if "CREATE TABLE IF NOT EXISTS crop_profiles" in sql:
                if self._fail_on_ddl:
                    raise RuntimeError("simulated DDL failure")
                ddl_runs += 1
            return _FakeResult([])

    # First verify rollback on DDL failure leaves committed_versions empty.
    with pytest.raises(RuntimeError, match="simulated DDL failure"):
        apply_postgres_migrations(_ConcurrentPgConn(fail_on_ddl=True))  # type: ignore[arg-type]
    assert committed_versions == set()
    assert ddl_runs == 0

    # Now run two concurrent initializations; advisory lock serializes them.
    results: list[list[str]] = []
    results_lock = threading.Lock()

    def _worker() -> None:
        barrier.wait(timeout=5)
        res = apply_postgres_migrations(_ConcurrentPgConn())  # type: ignore[arg-type]
        with results_lock:
            results.append(res)

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    from harvestshield.db.postgres_schema import (
        POSTGRES_AUTH_MIGRATION_VERSION,
        POSTGRES_OPERATIONAL_DATA_OWNERSHIP_MIGRATION_VERSION,
        POSTGRES_ORG_OWNERSHIP_MIGRATION_VERSION,
        POSTGRES_RBAC_MIGRATION_VERSION,
    )

    assert ddl_runs == 1
    assert sorted(results) == [
        [],
        [
            POSTGRES_INITIAL_MIGRATION_VERSION,
            POSTGRES_AUTH_MIGRATION_VERSION,
            POSTGRES_RBAC_MIGRATION_VERSION,
            POSTGRES_ORG_OWNERSHIP_MIGRATION_VERSION,
            POSTGRES_OPERATIONAL_DATA_OWNERSHIP_MIGRATION_VERSION,
        ],
    ]
    assert POSTGRES_INITIAL_MIGRATION_VERSION in committed_versions
    assert POSTGRES_AUTH_MIGRATION_VERSION in committed_versions
    assert POSTGRES_RBAC_MIGRATION_VERSION in committed_versions
    assert POSTGRES_ORG_OWNERSHIP_MIGRATION_VERSION in committed_versions
    assert POSTGRES_OPERATIONAL_DATA_OWNERSHIP_MIGRATION_VERSION in committed_versions


def test_postgres_operational_migration_failure_rolls_back_version_and_ddl() -> None:
    from harvestshield.db.postgres_schema import (
        POSTGRES_OPERATIONAL_DATA_OWNERSHIP_MIGRATION_VERSION,
    )

    committed_versions: set[str] = set()
    pending_versions: set[str] = set()
    events: list[str] = []

    class _FakeResult:
        def fetchall(self) -> list[dict[str, str]]:
            return []

    class _FailingPgConn:
        backend = "postgresql"

        def __enter__(self):
            events.append("enter")
            return self

        def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
            if exc_type is None:
                committed_versions.update(pending_versions)
                events.append("commit")
            else:
                events.append("rollback")
            pending_versions.clear()
            return False

        def execute(self, sql: str, params: tuple[object, ...] = ()):
            if "CREATE TABLE IF NOT EXISTS organization_market_terms" in sql:
                raise RuntimeError("simulated operational migration failure")
            if "INSERT INTO schema_migrations" in sql and params:
                pending_versions.add(str(params[0]))
            return _FakeResult()

    with pytest.raises(RuntimeError, match="simulated operational migration failure"):
        apply_postgres_migrations(_FailingPgConn())  # type: ignore[arg-type]
    assert events == ["enter", "rollback"]
    assert committed_versions == set()
    assert POSTGRES_OPERATIONAL_DATA_OWNERSHIP_MIGRATION_VERSION not in pending_versions


def test_postgres_organization_ownership_ddl_is_explicit_and_fail_closed() -> None:
    from harvestshield.db.postgres_schema import POSTGRES_ORG_OWNERSHIP_STATEMENTS

    schema = "\n".join(POSTGRES_SCHEMA_STATEMENTS)
    ownership_migration = "\n".join(POSTGRES_ORG_OWNERSHIP_STATEMENTS)

    assert schema.index("CREATE TABLE IF NOT EXISTS organizations") < schema.index(
        "CREATE TABLE IF NOT EXISTS harvest_batches"
    )
    assert "organization_id TEXT NOT NULL REFERENCES organizations(org_id)" in schema
    assert "FOREIGN KEY (organization_id, batch_id)" in schema
    assert "organization_id TEXT NOT NULL DEFAULT" not in schema
    assert "CHECK (organization_id IS NOT NULL) NOT VALID" in ownership_migration
    assert "harvestshield_prevent_recommendation_owner_change" in ownership_migration
    assert "FOREIGN KEY (organization_id, batch_id)" in ownership_migration
    assert "CREATE UNIQUE INDEX IF NOT EXISTS idx_actual_batch_outcomes_org_batch" in ownership_migration
    assert "ON actual_batch_outcomes (organization_id, batch_id)" in ownership_migration
    assert "legacy_organization_ownership" in ownership_migration
    assert "legacy_ownership_quarantine" in ownership_migration


def test_actual_batch_outcomes_org_batch_uniqueness_and_null_compatibility(tmp_path: Path) -> None:
    from psycopg import adapt
    from psycopg._queries import PostgresQuery
    from harvestshield.db.postgres_schema import POSTGRES_ORG_OWNERSHIP_STATEMENTS

    # 1. All 0004 statements (including idx_actual_batch_outcomes_org_batch) parse cleanly in Psycopg 3.
    for stmt in POSTGRES_ORG_OWNERSHIP_STATEMENTS:
        query = PostgresQuery(adapt.Transformer())
        query.convert(stmt, ())

    # 2. Verify SQLite parity: duplicate non-NULL (organization_id, batch_id) is rejected,
    #    while repeated initialization remains idempotent.
    db_path = tmp_path / "outcomes_unique.db"
    cfg = AppConfig.from_env(db_path_override=db_path, database_url_override="")
    conn = initialize_database_for_config(cfg)
    try:
        CropRegistry.seed_defaults(conn)
        with conn:
            conn.execute(
                """
                INSERT INTO market_locations (
                    market_id, market_name, agmarknet_market_name, district, state,
                    latitude, longitude, is_verified
                ) VALUES ('mkt_u1', 'Mandi U1', 'Mandi U1', 'Kolar', 'Karnataka', 13.13, 78.13, 1)
                """
            )
            conn.execute(
                """
                INSERT INTO harvest_batches (
                    batch_id, organization_id, crop_id, batch_label, harvest_timestamp,
                    initial_weight_kg, origin_label, origin_lat, origin_lon, effective_quality_factor
                ) VALUES ('batch_u1', 'pilot-default', 'tomato_firm_ripe', 'Lot U1',
                          '2026-12-01T08:00:00Z', 100.0, 'Kolar', 13.13, 78.13, 0.9)
                """
            )
            conn.execute(
                """
                INSERT INTO actual_batch_outcomes (
                    organization_id, batch_id, actual_market_id,
                    actual_sold_weight_kg, actual_spoilage_kg,
                    actual_sale_price_inr_per_kg, actual_total_costs_inr, actual_net_return_inr
                ) VALUES ('pilot-default', 'batch_u1', 'mkt_u1', 90.0, 10.0, 20.0, 100.0, 1700.0)
                """
            )
        with pytest.raises(sqlite3.IntegrityError):
            with conn:
                conn.execute(
                    """
                    INSERT INTO actual_batch_outcomes (
                        organization_id, batch_id, actual_market_id,
                        actual_sold_weight_kg, actual_spoilage_kg,
                        actual_sale_price_inr_per_kg, actual_total_costs_inr, actual_net_return_inr
                    ) VALUES ('pilot-default', 'batch_u1', 'mkt_u1', 85.0, 15.0, 21.0, 120.0, 1665.0)
                    """
                )
    finally:
        conn.close()

    # Repeated initialization remains safe.
    conn2 = initialize_database_for_config(cfg)
    conn2.close()


def test_postgres_operational_data_migration_is_additive_and_scoped() -> None:
    from harvestshield.db.postgres_schema import (
        LATEST_POSTGRES_MIGRATION_VERSION,
        POSTGRES_OPERATIONAL_DATA_OWNERSHIP_MIGRATION_VERSION,
        POSTGRES_OPERATIONAL_DATA_OWNERSHIP_STATEMENTS,
    )

    migration = "\n".join(POSTGRES_OPERATIONAL_DATA_OWNERSHIP_STATEMENTS)
    assert POSTGRES_OPERATIONAL_DATA_OWNERSHIP_MIGRATION_VERSION == "0005_operational_data_ownership"
    assert LATEST_POSTGRES_MIGRATION_VERSION == POSTGRES_OPERATIONAL_DATA_OWNERSHIP_MIGRATION_VERSION
    for table in (
        "batch_weather_associations",
        "organization_buyer_quotes",
        "organization_market_terms",
        "organization_facility_offers",
    ):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in migration
    assert "FOREIGN KEY (organization_id, batch_id)" in migration
    assert "weather_source_mode IN ('api_observed_forecast', 'cached_api_snapshot')" in migration
    assert "to_jsonb(w)::text" in migration
    assert "weather_source_mode = 'user_override_assumption' AND batch_id IS NOT NULL" in migration
    assert "ON CONFLICT (source_table, source_key, source_component) DO NOTHING" in migration
    assert "DROP COLUMN" not in migration
    assert "DELETE FROM weather_observations" not in migration
    assert "UPDATE weather_observations SET batch_id = NULL WHERE batch_id IS NOT NULL" in migration
    assert "CHECK (batch_id IS NULL)" in migration
    assert "default_commission_pct" in migration
    assert "user_buyer_quote" in migration
    assert "cold_storage_facilities" in migration


def test_postgres_ownership_finalization_preserves_quarantined_rows() -> None:
    from harvestshield.db.postgres_schema import finalize_postgres_organization_ownership

    statements: list[str] = []

    class _Result:
        def __init__(self, row: dict[str, int]) -> None:
            self._row = row

        def fetchone(self) -> dict[str, int]:
            return self._row

    class _Connection:
        backend = "postgresql"

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
            return False

        def execute(self, sql: str, params: tuple[object, ...] = ()) -> _Result:
            statements.append(sql)
            if "unclassified_count" in sql:
                return _Result({"unclassified_count": 0, "null_count": 1})
            if "SELECT COUNT(*) AS count" in sql:
                return _Result({"count": 0})
            return _Result({})

    finalize_postgres_organization_ownership(_Connection())  # type: ignore[arg-type]

    assert any("harvestshield_require_ownership_or_quarantine" in sql for sql in statements)
    assert any("legacy_organization_ownership" in sql for sql in statements)
    assert not any("SET NOT NULL" in sql for sql in statements)


def test_sqlite_initialization_preserved_alongside_postgres_cache(tmp_path: Path) -> None:
    db_path = tmp_path / "sqlite_preserved.db"
    cfg = AppConfig.from_env(db_path_override=db_path, database_url_override="")
    conn = initialize_database_for_config(cfg)
    try:
        assert conn.backend == "sqlite"
        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        for expected in EXPECTED_TABLES:
            assert expected in tables
    finally:
        conn.close()


def test_postgres_migration_force_migrate_bypasses_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import harvestshield.db.connection as conn_mod
    import harvestshield.db.postgres_schema as pg_schema_mod
    from harvestshield.db.schema import clear_postgres_migration_cache

    clear_postgres_migration_cache()
    pg_url = "postgresql://postgres:SecretPass@db.example.com:5432/postgres"
    cfg = AppConfig.from_env(database_url_override=pg_url)

    migration_calls = 0

    class _FakeConn:
        backend = "postgresql"

        def close(self) -> None:
            pass

    def _fake_migrate(_conn) -> list[str]:
        nonlocal migration_calls
        migration_calls += 1
        return []

    monkeypatch.setattr(conn_mod, "open_postgres_connection", lambda _url: _FakeConn())
    monkeypatch.setattr(pg_schema_mod, "apply_postgres_migrations", _fake_migrate)

    initialize_database_for_config(cfg)
    assert migration_calls == 1

    initialize_database_for_config(cfg)
    assert migration_calls == 1

    initialize_database_for_config(cfg, force_migrate=True)
    assert migration_calls == 2
    clear_postgres_migration_cache()


def test_concurrent_initialize_database_for_config_connections_and_failure_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify concurrent initialize_database_for_config() using simulated connections."""
    import threading
    import harvestshield.db.connection as conn_mod
    import harvestshield.db.postgres_schema as pg_schema_mod
    from harvestshield.db.schema import clear_postgres_migration_cache

    clear_postgres_migration_cache()
    pg_url = "postgresql://postgres:SecretPass@db.example.com:5432/postgres"
    cfg = AppConfig.from_env(database_url_override=pg_url)

    should_fail = True
    barrier = threading.Barrier(2)
    migration_calls = 0
    calls_lock = threading.Lock()

    class _IndependentConn:
        backend = "postgresql"

        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    def _fake_migrate(_conn) -> list[str]:
        nonlocal migration_calls
        with calls_lock:
            migration_calls += 1
        if should_fail:
            raise RuntimeError(f"transient failure on {pg_url}")
        return [POSTGRES_INITIAL_MIGRATION_VERSION]

    monkeypatch.setattr(conn_mod, "open_postgres_connection", lambda _url: _IndependentConn())
    monkeypatch.setattr(pg_schema_mod, "apply_postgres_migrations", _fake_migrate)

    # 1. Concurrent failures must not populate the migration cache.
    errors: list[Exception] = []
    errors_lock = threading.Lock()

    def _failing_worker() -> None:
        barrier.wait(timeout=5)
        try:
            initialize_database_for_config(cfg)
        except Exception as exc:
            with errors_lock:
                errors.append(exc)

    t1 = threading.Thread(target=_failing_worker)
    t2 = threading.Thread(target=_failing_worker)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert len(errors) == 2
    assert all("SecretPass" not in str(e) for e in errors)

    # 2. Concurrent successes return independent connections and populate the cache.
    should_fail = False
    conns: list[object] = []
    conns_lock = threading.Lock()

    def _success_worker() -> None:
        barrier.wait(timeout=5)
        c = initialize_database_for_config(cfg)
        with conns_lock:
            conns.append(c)

    t3 = threading.Thread(target=_success_worker)
    t4 = threading.Thread(target=_success_worker)
    t3.start()
    t4.start()
    t3.join(timeout=10)
    t4.join(timeout=10)

    assert len(conns) == 2
    assert conns[0] is not conns[1]

    # 3. Subsequent call uses the populated cache without re-running migrations.
    calls_before = migration_calls
    c5 = initialize_database_for_config(cfg)
    assert c5 is not None
    assert migration_calls == calls_before
    clear_postgres_migration_cache()


def test_postgres_migration_statements_parse_with_empty_params_in_psycopg3() -> None:
    """Validate all PostgreSQL DDL statements with Psycopg 3's empty-tuple parser.

    DatabaseConnection.execute(sql, params=()) passes an empty tuple to psycopg,
    which parses `%` placeholders. Uses psycopg._queries.PostgresQuery offline so
    literal `%` regressions (e.g. PL/pgSQL RAISE EXCEPTION) are caught without a live DB.
    """
    psycopg = pytest.importorskip("psycopg")
    from psycopg import adapt
    from psycopg._queries import PostgresQuery

    from harvestshield.db.postgres_schema import (
        POSTGRES_AUTH_STATEMENTS,
        POSTGRES_RBAC_STATEMENTS,
    )

    converted_queries: list[bytes] = []
    for stmt in POSTGRES_SCHEMA_STATEMENTS + POSTGRES_AUTH_STATEMENTS + POSTGRES_RBAC_STATEMENTS:
        query = PostgresQuery(adapt.Transformer())
        try:
            query.convert(stmt, ())
        except psycopg.ProgrammingError as exc:  # pragma: no cover - regression guard
            pytest.fail(f"Psycopg 3 failed to parse migration DDL with empty params: {exc}")
        converted_queries.append(query.query)

    assert any(
        b"auth_events is append-only; % is not permitted" in q
        for q in converted_queries
    )
