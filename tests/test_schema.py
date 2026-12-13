"""Tests for SQLite schema migrations, foreign keys, and CHECK constraints."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from authz_test_utils import create_test_context
from harvestshield.authz import Role
from harvestshield.db.schema import (
    EXPECTED_TABLES,
    LegacyBatchOwnershipDecision,
    LegacyDataClassificationDecision,
    SCHEMA_SQL,
    apply_legacy_batch_ownership_decisions,
    finalize_organization_ownership_sqlite,
    get_connection,
    initialize_database,
    migrate_database,
    record_legacy_data_classification,
    _rebuild_ownership_tables_sqlite,
    _upgrade_legacy_classification_tables_sqlite,
)
from harvestshield.domain.crop_registry import CropRegistry
from harvestshield.ui.batches import register_batch


def test_fresh_initialization_creates_modern_ownership_schema_and_is_idempotent(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "fresh_migration.db"
    conn = initialize_database(db_path)
    try:
        ownership_columns = {
            str(row["name"])
            for row in conn.execute(
                "PRAGMA table_info(legacy_organization_ownership)"
            ).fetchall()
        }
        assert "source_component" in ownership_columns
        assert migrate_database(conn) == []
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

        actor = create_test_context(
            conn, username="fresh_migration_operator", role=Role.OPERATOR
        )
        CropRegistry.seed_defaults(conn)
        batch_id = register_batch(
            conn,
            actor=actor,
            crop_id="tomato_firm_ripe",
            batch_label="Fresh migration batch",
            harvest_timestamp="2026-12-09T10:00:00Z",
            initial_weight_kg=100,
            origin_label="Fresh SQLite",
            origin_lat=12.9,
            origin_lon=77.6,
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE harvest_batches SET organization_id = NULL WHERE batch_id = ?",
                (batch_id,),
            )
    finally:
        conn.close()


@pytest.mark.parametrize("source_component", ["observation", "batch_association"])
def test_ownership_upgrade_preserves_existing_source_components(
    tmp_path: Path, source_component: str
) -> None:
    db_path = tmp_path / f"{source_component}.db"
    conn = initialize_database(db_path)
    try:
        conn.execute("DELETE FROM legacy_organization_ownership")
        conn.execute(
            """
            INSERT INTO legacy_organization_ownership (
                source_table, source_key, source_component, disposition,
                organization_id, evidence, decided_by, decided_at
            ) VALUES (
                'weather_observations', '42', ?, 'shared', NULL,
                'preserve-component', 'migration-test',
                '2026-12-09T10:00:00Z'
            )
            """,
            (source_component,),
        )
        conn.execute("DROP TABLE legacy_organization_ownership")
        conn.execute("""
            CREATE TABLE legacy_organization_ownership (
                source_table TEXT NOT NULL,
                source_key TEXT NOT NULL,
                source_component TEXT NOT NULL,
                disposition TEXT NOT NULL,
                organization_id TEXT NULL,
                evidence TEXT NOT NULL,
                decided_by TEXT NOT NULL,
                decided_at TEXT NOT NULL,
                PRIMARY KEY (source_table, source_key)
            )
        """)
        conn.execute(
            """
            INSERT INTO legacy_organization_ownership (
                source_table, source_key, source_component, disposition,
                organization_id, evidence, decided_by, decided_at
            ) VALUES (
                'weather_observations', '42', ?, 'shared', NULL,
                'preserve-component', 'migration-test',
                '2026-12-09T10:00:00Z'
            )
            """,
            (source_component,),
        )
        assert _upgrade_legacy_classification_tables_sqlite(conn)
        row = conn.execute(
            """
            SELECT source_component, disposition, evidence, decided_by, decided_at
            FROM legacy_organization_ownership
            WHERE source_table = 'weather_observations' AND source_key = '42'
            """
        ).fetchone()
        assert row["source_component"] == source_component
        assert row["disposition"] == "shared"
        assert row["evidence"] == "preserve-component"
        assert row["decided_by"] == "migration-test"
        assert row["decided_at"] == "2026-12-09T10:00:00Z"
    finally:
        conn.close()


def test_ownership_upgrade_old_table_uses_record_and_is_idempotent(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "old_component.db"
    conn = initialize_database(db_path)
    try:
        conn.execute("DELETE FROM legacy_organization_ownership")
        for table in ("harvest_batches", "dispatch_recommendations", "actual_batch_outcomes"):
            conn.execute(f"DROP TRIGGER IF EXISTS trg_{table}_organization_required_insert")
            conn.execute(f"DROP TRIGGER IF EXISTS trg_{table}_organization_required_update")
        conn.execute("""
            CREATE TABLE legacy_organization_ownership_old (
                source_table TEXT NOT NULL,
                source_key TEXT NOT NULL,
                disposition TEXT NOT NULL,
                organization_id TEXT NULL,
                evidence TEXT NOT NULL,
                decided_by TEXT NOT NULL,
                decided_at TEXT NOT NULL,
                PRIMARY KEY (source_table, source_key)
            )
        """)
        conn.execute(
            """
            INSERT INTO legacy_organization_ownership_old (
                source_table, source_key, disposition, organization_id,
                evidence, decided_by, decided_at
            ) VALUES (
                'harvest_batches', 'legacy-1', 'quarantined', NULL,
                'old-table-evidence', 'migration-test',
                '2026-12-09T10:00:00Z'
            )
            """
        )
        conn.execute("DROP TABLE legacy_organization_ownership")
        conn.execute(
            "ALTER TABLE legacy_organization_ownership_old "
            "RENAME TO legacy_organization_ownership"
        )
        assert _upgrade_legacy_classification_tables_sqlite(conn)
        assert conn.execute(
            """
            SELECT source_component
            FROM legacy_organization_ownership
            WHERE source_table = 'harvest_batches' AND source_key = 'legacy-1'
            """
        ).fetchone()["source_component"] == "record"
        assert not _upgrade_legacy_classification_tables_sqlite(conn)
    finally:
        conn.close()


def test_ownership_rebuild_rejects_active_transaction(tmp_path: Path) -> None:
    db_path = tmp_path / "active_transaction.db"
    conn = initialize_database(db_path)
    try:
        conn.execute("BEGIN")
        with pytest.raises(
            RuntimeError,
            match="requires no active transaction",
        ):
            _rebuild_ownership_tables_sqlite(
                conn, organization_not_null=True
            )
        conn.rollback()
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        conn.close()


def test_ownership_rebuild_preserves_referencing_rows_and_fk_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "referencing_rows.db"
    conn = initialize_database(db_path)
    try:
        CropRegistry.seed_defaults(conn)
        actor = create_test_context(
            conn, username="ownership_rebuild_actor", role=Role.OPERATOR
        )
        batch_id = register_batch(
            conn,
            actor=actor,
            crop_id="tomato_firm_ripe",
            batch_label="Rebuild survivor",
            harvest_timestamp="2026-12-09T10:00:00Z",
            initial_weight_kg=100,
            origin_label="Rebuild SQLite",
            origin_lat=12.9,
            origin_lon=77.6,
        )
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        import harvestshield.db.schema as schema_module
        monkeypatch.setattr(
            schema_module,
            "_sqlite_ownership_schema_complete",
            lambda _conn: False,
        )
        _rebuild_ownership_tables_sqlite(
            conn, organization_not_null=True
        )
        assert conn.execute(
            "SELECT COUNT(*) FROM harvest_batches WHERE batch_id = ?",
            (batch_id,),
        ).fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()


def test_ownership_rebuild_failure_rolls_back_and_restores_fk_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "rebuild_injected_failure.db"
    conn = initialize_database(db_path)
    try:
        CropRegistry.seed_defaults(conn)
        actor = create_test_context(
            conn, username="ownership_rebuild_failure", role=Role.OPERATOR
        )
        batch_id = register_batch(
            conn,
            actor=actor,
            crop_id="tomato_firm_ripe",
            batch_label="Rollback survivor",
            harvest_timestamp="2026-12-09T10:00:00Z",
            initial_weight_kg=100,
            origin_label="Rollback SQLite",
            origin_lat=12.9,
            origin_lon=77.6,
        )
        import harvestshield.db.schema as schema_module

        def fail_rewrite(*args, **kwargs):
            raise sqlite3.IntegrityError("injected rebuild failure")

        monkeypatch.setattr(
            schema_module,
            "_sqlite_ownership_schema_complete",
            lambda _conn: False,
        )
        monkeypatch.setattr(
            schema_module,
            "_rewrite_ownership_table_sql",
            fail_rewrite,
        )
        with pytest.raises(
            sqlite3.IntegrityError,
            match="injected rebuild failure",
        ):
            _rebuild_ownership_tables_sqlite(
                conn, organization_not_null=True
            )
        assert conn.execute(
            "SELECT COUNT(*) FROM harvest_batches WHERE batch_id = ?",
            (batch_id,),
        ).fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()


def _create_partial_legacy_ownership_tables(
    db_path: Path, existing_tables: set[str]
) -> None:
    legacy_table_sql = {
        "harvest_batches": """
            CREATE TABLE harvest_batches (
                batch_id TEXT PRIMARY KEY,
                crop_id TEXT NOT NULL,
                batch_label TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """,
        "dispatch_recommendations": """
            CREATE TABLE dispatch_recommendations (
                rec_id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                batch_id TEXT NOT NULL REFERENCES harvest_batches(batch_id) ON DELETE CASCADE,
                strategy_type TEXT NOT NULL,
                target_market_id TEXT NOT NULL,
                cold_facility_id TEXT NULL,
                hold_hours REAL NOT NULL,
                rank_order INTEGER NOT NULL
            )
        """,
        "actual_batch_outcomes": """
            CREATE TABLE actual_batch_outcomes (
                outcome_id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id TEXT NOT NULL REFERENCES harvest_batches(batch_id) ON DELETE CASCADE,
                chosen_rec_id INTEGER NULL
                    REFERENCES dispatch_recommendations(rec_id) ON DELETE SET NULL,
                recorded_at TEXT NOT NULL
            )
        """,
    }
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        for table in (
            "harvest_batches",
            "dispatch_recommendations",
            "actual_batch_outcomes",
        ):
            if table in existing_tables:
                conn.execute(legacy_table_sql[table])
        if existing_tables == {
            "harvest_batches",
            "dispatch_recommendations",
            "actual_batch_outcomes",
        }:
            conn.execute(
                """
                INSERT INTO harvest_batches (
                    batch_id, crop_id, batch_label, created_at
                ) VALUES ('batch-outcome', 'legacy-crop', 'Outcome Lot', '2026-12-01T01:00:00Z')
                """
            )
            conn.execute(
                """
                INSERT INTO dispatch_recommendations (
                    rec_id, run_id, batch_id, strategy_type, target_market_id,
                    cold_facility_id, hold_hours, rank_order
                ) VALUES (66, 'run-outcome', 'batch-outcome', 'direct_dispatch',
                          'market-a', NULL, 0.0, 1)
                """
            )
            conn.execute(
                """
                INSERT INTO actual_batch_outcomes (
                    outcome_id, batch_id, chosen_rec_id, recorded_at
                ) VALUES (77, 'batch-outcome', 66, '2026-12-01T02:00:00Z')
                """
            )
        conn.commit()
    finally:
        conn.close()


def test_expected_tables_and_foreign_keys_enabled(db_conn: sqlite3.Connection) -> None:
    fk_state = db_conn.execute("PRAGMA foreign_keys;").fetchone()[0]
    assert fk_state == 1

    rows = db_conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%';"
    ).fetchall()
    table_names = {r["name"] for r in rows}
    assert set(EXPECTED_TABLES).issubset(table_names)
    assert len(EXPECTED_TABLES) == 13


def test_foreign_key_violation_rejected(db_conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        db_conn.execute(
            """
            INSERT INTO crop_deterioration_parameters (
                crop_id, param_version, effective_from, is_active,
                ref_temp_c, baseline_shelf_life_hours, q10_coefficient,
                q10_interval_min_c, q10_interval_max_c,
                freezing_point_c, freezing_threshold_status,
                chilling_injury_temp_c, chilling_threshold_status,
                max_cold_storage_temp_c, rh_opt_min, rh_opt_max,
                k_transp, beta_high_rh, beta_chill, d_onset, cull_gamma,
                max_acceptable_spoilage_pct, calibration_status, evidence_status
            ) VALUES (
                'nonexistent_crop', 'v1', '2026-01-01T00:00:00Z', 1,
                10.0, 96.0, 2.2, 10.0, 25.0,
                NULL, 'unknown', 7.0, 'estimated',
                12.0, 85.0, 90.0,
                0.0008, 0.5, 0.2, 0.25, 1.5,
                20.0, 'uncalibrated_illustrative_default', 'illustrative_pending_citation'
            )
            """
        )


def test_partial_unique_index_prevents_multiple_active_crop_versions(
    seeded_conn: sqlite3.Connection,
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        seeded_conn.execute(
            """
            INSERT INTO crop_deterioration_parameters (
                crop_id, param_version, effective_from, is_active,
                ref_temp_c, baseline_shelf_life_hours, q10_coefficient,
                q10_interval_min_c, q10_interval_max_c,
                freezing_point_c, freezing_threshold_status,
                chilling_injury_temp_c, chilling_threshold_status,
                max_cold_storage_temp_c, rh_opt_min, rh_opt_max,
                k_transp, beta_high_rh, beta_chill, d_onset, cull_gamma,
                max_acceptable_spoilage_pct, calibration_status, evidence_status
            ) VALUES (
                'tomato_firm_ripe', 'v2-conflict', '2026-02-01T00:00:00Z', 1,
                10.0, 96.0, 2.2, 10.0, 25.0,
                NULL, 'unknown', 7.0, 'estimated',
                12.0, 85.0, 90.0,
                0.0008, 0.5, 0.2, 0.25, 1.5,
                20.0, 'uncalibrated_illustrative_default', 'illustrative_pending_citation'
            )
            """
        )


def test_recommendation_expression_unique_index_handles_null_cold_hub(
    seeded_conn: sqlite3.Connection,
) -> None:
    seeded_conn.execute(
        """
        INSERT INTO market_locations (
            market_id, market_name, agmarknet_market_name, district, state,
            latitude, longitude, is_verified
        ) VALUES ('mkt_1', 'Pune APMC', 'Pune', 'Pune', 'Maharashtra', 18.52, 73.85, 1)
        """
    )
    seeded_conn.execute(
        """
        INSERT INTO harvest_batches (
            batch_id, organization_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
            origin_label, origin_lat, origin_lon, effective_quality_factor
        ) VALUES (
            'batch_1', 'pilot-default', 'tomato_firm_ripe', 'Lot A', '2026-11-28T06:00:00Z', 1000.0,
            'Baramati', 18.15, 74.58, 0.90
        )
        """
    )
    param_id = seeded_conn.execute(
        "SELECT param_id FROM crop_deterioration_parameters WHERE crop_id = 'tomato_firm_ripe' AND is_active = 1"
    ).fetchone()["param_id"]

    insert_sql = """
        INSERT INTO dispatch_recommendations (
            run_id, organization_id, batch_id, crop_param_id, strategy_type, target_market_id,
            cold_facility_id, hold_hours, est_transit_hours, transit_time_source,
            est_road_distance_km, f_mass, cumulative_d, f_cull,
            arrival_condition_tier, price_basis_type, observed_base_price_inr_per_kg,
            price_multiplier_applied, effective_price_inr_per_kg,
            est_marketable_qty_kg, est_spoilage_loss_kg, gross_revenue_inr,
            pack_cost_inr, precool_cost_inr, labor_cost_inr, transport_cost_inr,
            cold_storage_cost_inr, mandi_fees_inr, net_return_inr,
            rank_order, is_feasible, calibration_status, price_multiplier_status,
            q10_interval_status, q10_low_temp_mode, q10_high_temp_mode,
            engine_version, input_snapshot_json
        ) VALUES (
            ?, ?, ?, ?, 'direct_dispatch', 'mkt_1',
            NULL, 0.0, 2.0, 'speed_estimate',
            25.0, 0.996, 0.131, 0.0,
            'Tier 1 (High)', 'observed_agmarknet', 22.0,
            1.0, 22.0,
            996.2, 3.8, 21916.4,
            1000.0, 0.0, 600.0, 950.0,
            0.0, 1095.82, 18270.58,
            1, 1, 'uncalibrated_illustrative_default', 'observed_no_multiplier',
            'above_interval_only', 'extrapolate_with_warning', 'extrapolate_with_warning',
            'v2.1.4-m1', '{}'
        )
    """
    seeded_conn.execute(insert_sql, ("run_1", "pilot-default", "batch_1", param_id))

    # Duplicate scenario in same run_id with NULL cold_facility_id must fail.
    with pytest.raises(sqlite3.IntegrityError):
        seeded_conn.execute(insert_sql, ("run_1", "pilot-default", "batch_1", param_id))

    # Same scenario in a new optimization run_id must succeed for historical auditability.
    seeded_conn.execute(insert_sql, ("run_2", "pilot-default", "batch_1", param_id))


def test_organization_composite_foreign_keys_reject_cross_org_records(
    seeded_conn: sqlite3.Connection,
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        seeded_conn.execute(
            """
            INSERT INTO harvest_batches (
                batch_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
                origin_label, origin_lat, origin_lon, effective_quality_factor
            ) VALUES ('batch_unowned', 'tomato_firm_ripe', 'Unowned',
                      '2026-11-28T06:00:00Z', 100.0, 'Baramati', 18.15, 74.58, 0.9)
            """
        )
    seeded_conn.execute(
        "INSERT INTO organizations (org_id, slug, name) VALUES ('org-b', 'org-b', 'FPO B')"
    )
    seeded_conn.execute(
        """
        INSERT INTO market_locations (
            market_id, market_name, agmarknet_market_name, district, state,
            latitude, longitude, is_verified
        ) VALUES ('mkt_scope', 'Pune APMC', 'Pune', 'Pune', 'Maharashtra', 18.52, 73.85, 1)
        """
    )
    for batch_id, organization_id in (
        ("batch_org_a", "pilot-default"),
        ("batch_org_b", "org-b"),
    ):
        seeded_conn.execute(
            """
            INSERT INTO harvest_batches (
                batch_id, organization_id, crop_id, batch_label, harvest_timestamp,
                initial_weight_kg, origin_label, origin_lat, origin_lon,
                effective_quality_factor
            ) VALUES (?, ?, 'tomato_firm_ripe', ?, '2026-11-28T06:00:00Z',
                      100.0, 'Baramati', 18.15, 74.58, 0.9)
            """,
            (batch_id, organization_id, batch_id),
        )

    param_id = seeded_conn.execute(
        "SELECT param_id FROM crop_deterioration_parameters "
        "WHERE crop_id = 'tomato_firm_ripe' AND is_active = 1"
    ).fetchone()["param_id"]
    recommendation_sql = """
        INSERT INTO dispatch_recommendations (
            run_id, organization_id, batch_id, crop_param_id, strategy_type,
            target_market_id, cold_facility_id, hold_hours, est_transit_hours,
            transit_time_source, est_road_distance_km, f_mass, cumulative_d,
            f_cull, arrival_condition_tier, price_basis_type,
            observed_base_price_inr_per_kg, price_multiplier_applied,
            effective_price_inr_per_kg, est_marketable_qty_kg,
            est_spoilage_loss_kg, gross_revenue_inr, pack_cost_inr,
            precool_cost_inr, labor_cost_inr, transport_cost_inr,
            cold_storage_cost_inr, mandi_fees_inr, net_return_inr, rank_order,
            is_feasible, calibration_status, price_multiplier_status,
            q10_interval_status, q10_low_temp_mode, q10_high_temp_mode,
            engine_version, input_snapshot_json
        ) VALUES (
            ?, ?, ?, ?, 'direct_dispatch', 'mkt_scope', NULL, 0.0, 2.0,
            'speed_estimate', 25.0, 0.99, 0.1, 0.0, 'Tier 1 (High)',
            'observed_agmarknet', 20.0, 1.0, 20.0, 99.0, 1.0, 1980.0,
            0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1980.0, 1, 1,
            'uncalibrated_illustrative_default', 'observed_no_multiplier',
            'within_interval', 'extrapolate_with_warning',
            'extrapolate_with_warning', 'test-engine', '{}'
        )
    """
    recommendation_a = seeded_conn.execute(
        recommendation_sql, ("run_a", "pilot-default", "batch_org_a", param_id)
    ).lastrowid
    recommendation_b = seeded_conn.execute(
        recommendation_sql, ("run_b", "org-b", "batch_org_b", param_id)
    ).lastrowid
    with pytest.raises(sqlite3.IntegrityError):
        seeded_conn.execute(
            recommendation_sql, ("run_cross", "org-b", "batch_org_a", param_id)
        )

    outcome_sql = """
        INSERT INTO actual_batch_outcomes (
            organization_id, batch_id, chosen_rec_id, actual_market_id,
            actual_sold_weight_kg, actual_spoilage_kg, actual_sale_price_inr_per_kg,
            actual_total_costs_inr, actual_net_return_inr
        ) VALUES (?, ?, ?, 'mkt_scope', 90.0, 10.0, 20.0, 100.0, 1700.0)
    """
    with pytest.raises(sqlite3.IntegrityError):
        seeded_conn.execute(
            outcome_sql, ("org-b", "batch_org_a", None)
        )
    with pytest.raises(sqlite3.IntegrityError):
        seeded_conn.execute(
            outcome_sql, ("pilot-default", "batch_org_a", recommendation_b)
        )
    seeded_conn.execute(
        outcome_sql, ("pilot-default", "batch_org_a", recommendation_a)
    )
    with pytest.raises(sqlite3.IntegrityError):
        seeded_conn.execute(
            "UPDATE dispatch_recommendations "
            "SET organization_id = 'org-b', batch_id = 'batch_org_b' "
            "WHERE rec_id = ?",
            (recommendation_a,),
        )


def test_db_check_rejects_verified_threshold_without_verified_primary_source(
    seeded_conn: sqlite3.Connection,
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        seeded_conn.execute(
            """
            INSERT INTO crop_deterioration_parameters (
                crop_id, param_version, effective_from, is_active,
                ref_temp_c, baseline_shelf_life_hours, q10_coefficient,
                q10_interval_min_c, q10_interval_max_c,
                freezing_point_c, freezing_threshold_status,
                chilling_injury_temp_c, chilling_threshold_status,
                max_cold_storage_temp_c, rh_opt_min, rh_opt_max,
                k_transp, beta_high_rh, beta_chill, d_onset, cull_gamma,
                max_acceptable_spoilage_pct, calibration_status, evidence_status
            ) VALUES (
                'tomato_firm_ripe', 'v9-invalid', '2026-03-01T00:00:00Z', 0,
                10.0, 96.0, 2.2, 10.0, 25.0,
                -0.5, 'verified', 7.0, 'estimated',
                12.0, 85.0, 90.0,
                0.0008, 0.5, 0.2, 0.25, 1.5,
                20.0, 'uncalibrated_illustrative_default', 'illustrative_pending_citation'
            )
            """
        )


def test_db_check_requires_verified_at_when_cold_hub_is_verified(db_conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        db_conn.execute(
            """
            INSERT INTO cold_storage_facilities (
                facility_id, facility_name, district, state,
                latitude, longitude, chamber_temp_c, chamber_rh_pct,
                available_capacity_kg, operational_status, ethylene_zone,
                daily_fee_inr_per_kg, handling_fee_inr_per_kg,
                verification_source, is_verified, verified_at
            ) VALUES (
                'hub_bad', 'Unstamped Hub', 'Pune', 'Maharashtra',
                18.5, 73.8, 9.0, 88.0,
                5000.0, 'active', 'compatible',
                0.5, 0.4, 'FPO registry', 1, NULL
            )
            """
        )


@pytest.mark.parametrize(
    "existing_tables",
    [
        pytest.param(
            {"harvest_batches", "dispatch_recommendations"},
            id="missing-outcomes",
        ),
        pytest.param(
            {"harvest_batches", "actual_batch_outcomes"},
            id="missing-recommendations",
        ),
        pytest.param(
            {"harvest_batches"},
            id="missing-recommendations-and-outcomes",
        ),
        pytest.param(
            {"actual_batch_outcomes"},
            id="missing-batches-and-recommendations",
        ),
        pytest.param(
            {"dispatch_recommendations"},
            id="missing-batches-and-outcomes",
        ),
        pytest.param(
            {"harvest_batches", "dispatch_recommendations", "actual_batch_outcomes"},
            id="all-legacy-tables-present",
        ),
    ],
)
def test_ownership_migration_handles_partially_missing_operational_tables(
    tmp_path: Path, existing_tables: set[str]
) -> None:
    db_path = tmp_path / "partial_ownership.db"
    _create_partial_legacy_ownership_tables(db_path, existing_tables)

    conn = initialize_database(db_path)
    try:
        for table in (
            "harvest_batches",
            "dispatch_recommendations",
            "actual_batch_outcomes",
        ):
            table_exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()
            assert table_exists is not None
            owner_column = next(
                row
                for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
                if row["name"] == "organization_id"
            )
            assert owner_column["notnull"] == 0
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

        if existing_tables == {
            "harvest_batches",
            "dispatch_recommendations",
            "actual_batch_outcomes",
        }:
            legacy_outcome = conn.execute(
                """
                SELECT outcome_id, batch_id, chosen_rec_id, organization_id, recorded_at
                FROM actual_batch_outcomes WHERE outcome_id = 77
                """
            ).fetchone()
            assert tuple(legacy_outcome) == (
                77,
                "batch-outcome",
                66,
                None,
                "2026-12-01T02:00:00Z",
            )
            assert apply_legacy_batch_ownership_decisions(
                conn,
                (
                    LegacyBatchOwnershipDecision(
                        batch_id="batch-outcome",
                        disposition="quarantined",
                        evidence="The fixture does not establish an organization owner.",
                        decided_by="migration-test",
                        reason="No verified organization owner.",
                    ),
                ),
            ) == 1
            quarantined_outcome = conn.execute(
                """
                SELECT payload_json FROM legacy_ownership_quarantine
                WHERE source_table = 'actual_batch_outcomes' AND source_key = '77'
                """
            ).fetchone()
            assert quarantined_outcome is not None
            assert '"outcome_id": 77' in quarantined_outcome["payload_json"]
            quarantined_recommendation = conn.execute(
                """
                SELECT payload_json FROM legacy_ownership_quarantine
                WHERE source_table = 'dispatch_recommendations' AND source_key = '66'
                """
            ).fetchone()
            assert quarantined_recommendation is not None
            assert '"batch_id": "batch-outcome"' in quarantined_recommendation["payload_json"]
            assert conn.execute(
                "SELECT COUNT(*) FROM harvest_batches WHERE batch_id = 'batch-outcome'"
            ).fetchone()[0] == 1
            assert conn.execute(
                "SELECT COUNT(*) FROM dispatch_recommendations WHERE rec_id = 66"
            ).fetchone()[0] == 1
            assert conn.execute(
                "SELECT COUNT(*) FROM actual_batch_outcomes WHERE outcome_id = 77"
            ).fetchone()[0] == 1
            from harvestshield.ui.vision import list_batches_pending_vision
            actor = create_test_context(
                conn, username="quarantine_vision_actor", role=Role.OPERATOR
            )
            assert list_batches_pending_vision(conn, actor=actor) == []

        finalize_organization_ownership_sqlite(conn)
        assert migrate_database(conn) == []
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()

    reopened = initialize_database(db_path)
    try:
        for table in (
            "harvest_batches",
            "dispatch_recommendations",
            "actual_batch_outcomes",
        ):
            owner_column = next(
                row
                for row in reopened.execute(f"PRAGMA table_info({table})").fetchall()
                if row["name"] == "organization_id"
            )
            quarantined_count = reopened.execute(
                """
                SELECT COUNT(*)
                FROM legacy_organization_ownership
                WHERE source_table = ?
                  AND source_component = 'record'
                  AND disposition = 'quarantined'
                  AND organization_id IS NULL
                """,
                (table,),
            ).fetchone()[0]
            assert owner_column["notnull"] == (int(quarantined_count) == 0)
        if existing_tables == {
            "harvest_batches",
            "dispatch_recommendations",
            "actual_batch_outcomes",
        }:
            assert reopened.execute(
                "SELECT COUNT(*) FROM harvest_batches WHERE batch_id = 'batch-outcome'"
            ).fetchone()[0] == 1
            assert reopened.execute(
                "SELECT COUNT(*) FROM dispatch_recommendations WHERE rec_id = 66"
            ).fetchone()[0] == 1
            assert reopened.execute(
                "SELECT COUNT(*) FROM actual_batch_outcomes WHERE outcome_id = 77"
            ).fetchone()[0] == 1
        assert reopened.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        reopened.close()


def test_ownership_rebuild_rolls_back_cross_organization_rows_safely(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "ownership_rollback.db"
    conn = get_connection(db_path)
    conn.executescript(
        """
        CREATE TABLE organizations (
            org_id TEXT PRIMARY KEY,
            slug TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL DEFAULT '2026-12-01T00:00:00Z'
        );
        INSERT INTO organizations (org_id, slug, name)
        VALUES ('pilot-default', 'pilot-default', 'Default Pilot FPO');
        CREATE TABLE crop_profiles (crop_id TEXT PRIMARY KEY);
        INSERT INTO crop_profiles (crop_id) VALUES ('crop-a');
        CREATE TABLE harvest_batches (
            batch_id TEXT PRIMARY KEY,
            organization_id TEXT NULL REFERENCES organizations(org_id),
            crop_id TEXT NOT NULL REFERENCES crop_profiles(crop_id),
            batch_label TEXT NOT NULL,
            harvest_timestamp TEXT NOT NULL,
            initial_weight_kg REAL NOT NULL,
            origin_label TEXT NOT NULL,
            origin_lat REAL NOT NULL,
            origin_lon REAL NOT NULL,
            effective_quality_factor REAL NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX idx_rollback_batch_label ON harvest_batches (batch_label);
        CREATE TRIGGER trg_rollback_batch_marker
        AFTER UPDATE OF batch_label ON harvest_batches
        BEGIN
            SELECT 1;
        END;
        CREATE TABLE dispatch_recommendations (
            rec_id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            organization_id TEXT NULL REFERENCES organizations(org_id),
            batch_id TEXT NOT NULL REFERENCES harvest_batches(batch_id) ON DELETE CASCADE,
            strategy_type TEXT NOT NULL,
            target_market_id TEXT NOT NULL,
            cold_facility_id TEXT NULL,
            hold_hours REAL NOT NULL,
            rank_order INTEGER NOT NULL
        );
        CREATE TABLE actual_batch_outcomes (
            outcome_id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id TEXT NOT NULL REFERENCES harvest_batches(batch_id) ON DELETE CASCADE,
            chosen_rec_id INTEGER NULL
                REFERENCES dispatch_recommendations(rec_id) ON DELETE SET NULL,
            recorded_at TEXT NOT NULL
        );
        INSERT INTO harvest_batches (
            batch_id, organization_id, crop_id, batch_label, harvest_timestamp,
            initial_weight_kg, origin_label, origin_lat, origin_lon,
            effective_quality_factor, created_at
        ) VALUES (
            'batch-rollback', NULL, 'crop-a', 'Rollback Lot', '2026-12-01T01:00:00Z',
            100.0, 'Kolar', 13.13, 78.13, 0.9, '2026-12-01T01:01:00Z'
        );
        INSERT INTO dispatch_recommendations (
            rec_id, run_id, organization_id, batch_id, strategy_type,
            target_market_id, cold_facility_id, hold_hours, rank_order
        ) VALUES (
            41, 'run-rollback', 'pilot-default', 'batch-rollback',
            'direct_dispatch', 'market-a', NULL, 0.0, 1
        );
        """
    )
    conn.executescript(SCHEMA_SQL)

    with pytest.raises(
        sqlite3.IntegrityError,
        match="Organization ownership migration produced foreign-key violations",
    ):
        migrate_database(conn)

    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    batch = conn.execute(
        "SELECT batch_id, organization_id, batch_label, created_at "
        "FROM harvest_batches WHERE batch_id = 'batch-rollback'"
    ).fetchone()
    assert tuple(batch) == (
        "batch-rollback",
        None,
        "Rollback Lot",
        "2026-12-01T01:01:00Z",
    )
    recommendation = conn.execute(
        "SELECT rec_id, organization_id, batch_id FROM dispatch_recommendations"
    ).fetchone()
    assert tuple(recommendation) == (41, "pilot-default", "batch-rollback")
    assert conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'index' "
        "AND name = 'idx_rollback_batch_label'"
    ).fetchone() is not None
    assert conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'trigger' "
        "AND name = 'trg_rollback_batch_marker'"
    ).fetchone() is not None
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()


def test_migrate_existing_milestone1_to_3_database_preserves_data_and_is_idempotent(
    tmp_path: Path,
) -> None:
    legacy_db = tmp_path / "legacy_m1_m3.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executescript(
        """
        CREATE TABLE crop_profiles (
            crop_id TEXT PRIMARY KEY,
            common_name TEXT NOT NULL UNIQUE,
            agmarknet_commodity_name TEXT NOT NULL,
            category TEXT NOT NULL,
            ethylene_profile TEXT NOT NULL,
            default_packaging_type TEXT NOT NULL,
            default_pack_cost_per_kg REAL NOT NULL DEFAULT 0.0,
            co2e_kg_per_kg_lost REAL NULL,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
        );
        CREATE TABLE crop_deterioration_parameters (
            param_id INTEGER PRIMARY KEY AUTOINCREMENT,
            crop_id TEXT NOT NULL REFERENCES crop_profiles(crop_id) ON DELETE RESTRICT,
            param_version TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            effective_to TEXT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            ref_temp_c REAL NOT NULL,
            baseline_shelf_life_hours REAL NOT NULL,
            q10_coefficient REAL NOT NULL,
            q10_interval_min_c REAL NOT NULL,
            q10_interval_max_c REAL NOT NULL,
            freezing_point_c REAL NULL,
            freezing_threshold_status TEXT NOT NULL,
            chilling_injury_temp_c REAL NULL,
            chilling_threshold_status TEXT NOT NULL,
            max_cold_storage_temp_c REAL NOT NULL,
            rh_opt_min REAL NOT NULL,
            rh_opt_max REAL NOT NULL,
            k_transp REAL NOT NULL,
            beta_high_rh REAL NOT NULL,
            beta_chill REAL NOT NULL,
            d_onset REAL NOT NULL,
            cull_gamma REAL NOT NULL,
            max_acceptable_spoilage_pct REAL NOT NULL,
            calibration_status TEXT NOT NULL,
            evidence_status TEXT NOT NULL,
            source_title TEXT NULL,
            source_organization_author TEXT NULL,
            source_publication_version TEXT NULL,
            source_url TEXT NULL,
            source_page_or_table TEXT NULL,
            source_commodity_name TEXT NULL,
            source_temp_interval_c TEXT NULL,
            reviewed_at TEXT NULL,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
            UNIQUE (crop_id, param_version)
        );
        CREATE TABLE market_locations (
            market_id TEXT PRIMARY KEY,
            market_name TEXT NOT NULL,
            agmarknet_market_name TEXT NOT NULL,
            district TEXT NOT NULL,
            state TEXT NOT NULL,
            latitude REAL NOT NULL,
            longitude REAL NOT NULL,
            default_commission_pct REAL NOT NULL DEFAULT 0.0,
            default_cess_pct REAL NOT NULL DEFAULT 0.0,
            is_verified INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE cold_storage_facilities (
            facility_id TEXT PRIMARY KEY,
            facility_name TEXT NOT NULL,
            district TEXT NOT NULL,
            state TEXT NOT NULL,
            latitude REAL NOT NULL,
            longitude REAL NOT NULL,
            chamber_temp_c REAL NOT NULL,
            chamber_rh_pct REAL NOT NULL,
            available_capacity_kg REAL NOT NULL,
            operational_status TEXT NOT NULL,
            ethylene_zone TEXT NOT NULL,
            daily_fee_inr_per_kg REAL NOT NULL,
            handling_fee_inr_per_kg REAL NOT NULL,
            verification_source TEXT NULL,
            is_verified INTEGER NOT NULL DEFAULT 0,
            verified_at TEXT NULL,
            capacity_confirmed_at TEXT NULL,
            capacity_ttl_hours INTEGER NOT NULL DEFAULT 24
        );
        CREATE TABLE harvest_batches (
            batch_id TEXT PRIMARY KEY,
            crop_id TEXT NOT NULL REFERENCES crop_profiles(crop_id) ON DELETE RESTRICT,
            batch_label TEXT NOT NULL,
            harvest_timestamp TEXT NOT NULL,
            initial_weight_kg REAL NOT NULL,
            origin_label TEXT NOT NULL,
            origin_lat REAL NOT NULL,
            origin_lon REAL NOT NULL,
            image_sha256 TEXT NULL,
            ai_ripeness_stage TEXT NULL,
            ai_defect_severity TEXT NULL,
            ai_quality_factor REAL NULL,
            ai_confidence REAL NULL,
            human_override_used INTEGER NOT NULL DEFAULT 0,
            created_by_user_id TEXT NULL,
            ai_assessed_by_user_id TEXT NULL,
            human_reviewer_user_id TEXT NULL,
            effective_quality_factor REAL NOT NULL,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
        );
        CREATE INDEX idx_legacy_batch_label ON harvest_batches (batch_label);
        CREATE TRIGGER trg_legacy_batch_label_marker
        AFTER UPDATE OF batch_label ON harvest_batches
        BEGIN
            SELECT 1;
        END;
        CREATE TABLE weather_observations (
            weather_id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id TEXT NULL REFERENCES harvest_batches(batch_id) ON DELETE SET NULL,
            latitude REAL NOT NULL,
            longitude REAL NOT NULL,
            forecast_hour_utc TEXT NOT NULL,
            temperature_2m_c REAL NOT NULL,
            relative_humidity_pct REAL NOT NULL,
            weather_source_mode TEXT NOT NULL,
            fetched_at TEXT NOT NULL,
            UNIQUE (latitude, longitude, forecast_hour_utc, weather_source_mode)
        );
        CREATE TABLE dispatch_recommendations (
            rec_id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            batch_id TEXT NOT NULL REFERENCES harvest_batches(batch_id) ON DELETE CASCADE,
            crop_param_id INTEGER NOT NULL REFERENCES crop_deterioration_parameters(param_id) ON DELETE RESTRICT,
            strategy_type TEXT NOT NULL,
            target_market_id TEXT NOT NULL REFERENCES market_locations(market_id) ON DELETE RESTRICT,
            cold_facility_id TEXT NULL REFERENCES cold_storage_facilities(facility_id) ON DELETE RESTRICT,
            hold_hours REAL NOT NULL DEFAULT 0.0,
            est_transit_hours REAL NOT NULL,
            transit_time_source TEXT NOT NULL,
            est_road_distance_km REAL NOT NULL,
            distance_basis TEXT NOT NULL DEFAULT 'haversine_tortuosity_proxy',
            f_mass REAL NOT NULL,
            cumulative_d REAL NOT NULL,
            f_cull REAL NOT NULL,
            arrival_condition_tier TEXT NOT NULL,
            price_basis_type TEXT NOT NULL,
            observed_base_price_inr_per_kg REAL NOT NULL,
            price_multiplier_applied REAL NOT NULL,
            effective_price_inr_per_kg REAL NOT NULL,
            est_marketable_qty_kg REAL NOT NULL,
            est_spoilage_loss_kg REAL NOT NULL,
            gross_revenue_inr REAL NOT NULL,
            pack_cost_inr REAL NOT NULL,
            precool_cost_inr REAL NOT NULL,
            labor_cost_inr REAL NOT NULL,
            transport_cost_inr REAL NOT NULL,
            cold_storage_cost_inr REAL NOT NULL,
            mandi_fees_inr REAL NOT NULL,
            net_return_inr REAL NOT NULL,
            rank_order INTEGER NOT NULL,
            is_feasible INTEGER NOT NULL,
            rejection_reason TEXT NULL,
            calibration_status TEXT NOT NULL,
            price_multiplier_status TEXT NOT NULL,
            q10_below_interval_hours REAL NOT NULL DEFAULT 0.0,
            q10_above_interval_hours REAL NOT NULL DEFAULT 0.0,
            chilling_exposure_hours REAL NOT NULL DEFAULT 0.0,
            freezing_exposure_hours REAL NOT NULL DEFAULT 0.0,
            q10_interval_status TEXT NOT NULL,
            q10_low_temp_mode TEXT NOT NULL,
            q10_high_temp_mode TEXT NOT NULL,
            engine_version TEXT NOT NULL,
            input_snapshot_json TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
        );
        INSERT INTO crop_profiles (crop_id, common_name, agmarknet_commodity_name, category, ethylene_profile, default_packaging_type)
        VALUES ('tomato_firm_ripe', 'Tomato (Firm Ripe)', 'Tomato', 'fruit', 'producer', 'Crate');
        INSERT INTO crop_deterioration_parameters (
            crop_id, param_version, effective_from, is_active,
            ref_temp_c, baseline_shelf_life_hours, q10_coefficient,
            q10_interval_min_c, q10_interval_max_c,
            freezing_point_c, freezing_threshold_status,
            chilling_injury_temp_c, chilling_threshold_status,
            max_cold_storage_temp_c, rh_opt_min, rh_opt_max,
            k_transp, beta_high_rh, beta_chill, d_onset, cull_gamma,
            max_acceptable_spoilage_pct, calibration_status, evidence_status
        ) VALUES (
            'tomato_firm_ripe', 'v1.0-legacy', '2026-01-01T00:00:00Z', 1,
            10.0, 96.0, 2.2, 10.0, 25.0,
            NULL, 'unknown', 7.0, 'estimated',
            12.0, 85.0, 90.0,
            0.0008, 0.5, 0.2, 0.25, 1.5,
            20.0, 'uncalibrated_illustrative_default', 'illustrative_pending_citation'
        );
        INSERT INTO market_locations (market_id, market_name, agmarknet_market_name, district, state, latitude, longitude, is_verified)
        VALUES ('mkt_legacy', 'Pune APMC', 'Pune', 'Pune', 'Maharashtra', 18.52, 73.85, 1);
        INSERT INTO harvest_batches (
            batch_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
            origin_label, origin_lat, origin_lon, effective_quality_factor,
            created_by_user_id, ai_assessed_by_user_id, human_reviewer_user_id, created_at
        ) VALUES (
            'old_batch_1', 'tomato_firm_ripe', 'Legacy M3 Lot', '2026-11-28T05:00:00Z', 500.0,
            'Baramati', 18.15, 74.58, 0.88,
            'creator-1', 'assessor-1', 'reviewer-1', '2026-11-28T05:01:00Z'
        );
        INSERT INTO harvest_batches (
            batch_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
            origin_label, origin_lat, origin_lon, effective_quality_factor,
            created_by_user_id, ai_assessed_by_user_id, human_reviewer_user_id, created_at
        ) VALUES (
            'old_batch_2', 'tomato_firm_ripe', 'Unmapped Legacy Lot',
            '2026-11-29T05:00:00Z', 250.0, 'Kolar', 13.13, 78.13, 0.92,
            'creator-2', 'assessor-2', 'reviewer-2', '2026-11-29T05:01:00Z'
        );
        INSERT INTO dispatch_recommendations (
            run_id, batch_id, crop_param_id, strategy_type, target_market_id,
            hold_hours, est_transit_hours, transit_time_source, est_road_distance_km,
            f_mass, cumulative_d, f_cull, arrival_condition_tier, price_basis_type,
            observed_base_price_inr_per_kg, price_multiplier_applied, effective_price_inr_per_kg,
            est_marketable_qty_kg, est_spoilage_loss_kg, gross_revenue_inr,
            pack_cost_inr, precool_cost_inr, labor_cost_inr, transport_cost_inr,
            cold_storage_cost_inr, mandi_fees_inr, net_return_inr,
            rank_order, is_feasible, calibration_status, price_multiplier_status,
            q10_interval_status, q10_low_temp_mode, q10_high_temp_mode,
            engine_version, input_snapshot_json, created_at
        ) VALUES (
            'old_run_1', 'old_batch_1', 1, 'direct_dispatch', 'mkt_legacy',
            0.0, 2.0, 'speed_estimate', 25.0,
            0.99, 0.10, 0.0, 'Tier 1 (High)', 'observed_agmarknet',
            22.0, 1.0, 22.0,
            495.0, 5.0, 10890.0,
            500.0, 0.0, 300.0, 950.0,
            0.0, 544.5, 8595.5,
            1, 1, 'uncalibrated_illustrative_default', 'observed_no_multiplier',
            'within_interval', 'extrapolate_with_warning', 'extrapolate_with_warning',
            'v2.1.4-m2', '{}', '2026-11-28T06:00:00Z'
        );
        INSERT INTO dispatch_recommendations (
            run_id, batch_id, crop_param_id, strategy_type, target_market_id,
            hold_hours, est_transit_hours, transit_time_source, est_road_distance_km,
            f_mass, cumulative_d, f_cull, arrival_condition_tier, price_basis_type,
            observed_base_price_inr_per_kg, price_multiplier_applied, effective_price_inr_per_kg,
            est_marketable_qty_kg, est_spoilage_loss_kg, gross_revenue_inr,
            pack_cost_inr, precool_cost_inr, labor_cost_inr, transport_cost_inr,
            cold_storage_cost_inr, mandi_fees_inr, net_return_inr,
            rank_order, is_feasible, calibration_status, price_multiplier_status,
            q10_interval_status, q10_low_temp_mode, q10_high_temp_mode,
            engine_version, input_snapshot_json, created_at
        ) VALUES (
            'old_run_2', 'old_batch_2', 1, 'direct_dispatch', 'mkt_legacy',
            0.0, 2.0, 'speed_estimate', 25.0,
            0.99, 0.10, 0.0, 'Tier 1 (High)', 'observed_agmarknet',
            22.0, 1.0, 22.0,
            495.0, 5.0, 10890.0,
            500.0, 0.0, 300.0, 950.0,
            0.0, 544.5, 8595.5,
            1, 1, 'uncalibrated_illustrative_default', 'observed_no_multiplier',
            'within_interval', 'extrapolate_with_warning', 'extrapolate_with_warning',
            'v2.1.4-m2', '{}', '2026-11-29T06:00:00Z'
        );
        INSERT INTO weather_observations (
            batch_id, latitude, longitude, forecast_hour_utc, temperature_2m_c,
            relative_humidity_pct, weather_source_mode, fetched_at
        ) VALUES (
            'old_batch_2', 13.13, 78.13, '2026-11-29T07:00:00Z', 24.0,
            70.0, 'cached_api_snapshot', '2026-11-29T06:00:00Z'
        );
        """
    )
    conn.commit()
    conn.close()

    # First upgrade via initialize_database() adds missing M2 and M4 columns without losing rows.
    migrated_conn = initialize_database(legacy_db)
    batch_cols = {
        r["name"] for r in migrated_conn.execute("PRAGMA table_info(harvest_batches)").fetchall()
    }
    rec_cols = {
        r["name"]
        for r in migrated_conn.execute("PRAGMA table_info(dispatch_recommendations)").fetchall()
    }
    assert {"ai_assessment_id", "image_reference", "human_review_status"}.issubset(batch_cols)
    assert {"scientific_safety_status", "human_exception_json", "freeze_penalty_per_c"}.issubset(
        rec_cols
    )

    old_batch = migrated_conn.execute(
        """
        SELECT batch_label, effective_quality_factor, human_review_status, organization_id,
               created_by_user_id, ai_assessed_by_user_id, human_reviewer_user_id, created_at
        FROM harvest_batches WHERE batch_id = 'old_batch_1'
        """
    ).fetchone()
    assert old_batch["batch_label"] == "Legacy M3 Lot"
    assert old_batch["effective_quality_factor"] == pytest.approx(0.88)
    assert old_batch["human_review_status"] == "pending_review"
    assert old_batch["organization_id"] is None
    assert old_batch["created_by_user_id"] == "creator-1"
    assert old_batch["ai_assessed_by_user_id"] == "assessor-1"
    assert old_batch["human_reviewer_user_id"] == "reviewer-1"
    assert old_batch["created_at"] == "2026-11-28T05:01:00Z"

    old_rec = migrated_conn.execute(
        """
        SELECT rec_id, batch_id, net_return_inr, freeze_penalty_per_c, created_at
        FROM dispatch_recommendations WHERE run_id = 'old_run_1'
        """
    ).fetchone()
    assert old_rec["rec_id"] == 1
    assert old_rec["batch_id"] == "old_batch_1"
    assert old_rec["net_return_inr"] == pytest.approx(8595.5)
    assert old_rec["freeze_penalty_per_c"] == pytest.approx(1.0)
    assert old_rec["created_at"] == "2026-11-28T06:00:00Z"
    assert migrated_conn.execute(
        "SELECT organization_id FROM harvest_batches WHERE batch_id = 'old_batch_2'"
    ).fetchone()["organization_id"] is None
    assert migrated_conn.execute(
        "SELECT organization_id FROM dispatch_recommendations WHERE run_id = 'old_run_2'"
    ).fetchone()["organization_id"] is None
    migrate_database(migrated_conn)
    assert migrated_conn.execute(
        "SELECT created_by_user_id, created_at FROM harvest_batches "
        "WHERE batch_id = 'old_batch_1'"
    ).fetchone()[:] == ("creator-1", "2026-11-28T05:01:00Z")
    assert migrated_conn.execute(
        "SELECT rec_id, batch_id, created_at FROM dispatch_recommendations "
        "WHERE run_id = 'old_run_1'"
    ).fetchone()[:] == (1, "old_batch_1", "2026-11-28T06:00:00Z")
    assert migrated_conn.execute("PRAGMA foreign_key_check").fetchall() == []

    assert apply_legacy_batch_ownership_decisions(
        migrated_conn,
        (
            LegacyBatchOwnershipDecision(
                batch_id="old_batch_1",
                disposition="assigned",
                organization_id="pilot-default",
                evidence="Legacy fixture represents the documented single-organization pilot.",
                decided_by="migration-test",
            ),
            LegacyBatchOwnershipDecision(
                batch_id="old_batch_2",
                disposition="quarantined",
                evidence="Legacy fixture intentionally has no ownership evidence.",
                decided_by="migration-test",
                reason="No verified organization owner.",
            ),
        ),
    ) == 2
    assert migrated_conn.execute(
        "SELECT organization_id FROM harvest_batches WHERE batch_id = 'old_batch_1'"
    ).fetchone()["organization_id"] == "pilot-default"
    assert migrated_conn.execute(
        "SELECT organization_id FROM dispatch_recommendations WHERE run_id = 'old_run_1'"
    ).fetchone()["organization_id"] == "pilot-default"
    quarantine = {
        (row["source_table"], row["source_key"], row["source_component"]): row["payload_json"]
        for row in migrated_conn.execute(
            """
            SELECT source_table, source_key, source_component, payload_json
            FROM legacy_ownership_quarantine
            """
        ).fetchall()
    }
    assert set(quarantine) == {
        ("harvest_batches", "old_batch_2", "record"),
        ("dispatch_recommendations", "2", "record"),
        ("weather_observations", "1", "batch_association"),
        ("market_locations", "mkt_legacy", "commercial_terms"),
    }
    assert '"batch_id": "old_batch_2"' in quarantine[("harvest_batches", "old_batch_2", "record")]
    assert '"batch_id": "old_batch_2"' in quarantine[
        ("dispatch_recommendations", "2", "record")
    ]
    assert '"batch_id": "old_batch_2"' in quarantine[
        ("weather_observations", "1", "batch_association")
    ]
    ownership_decisions = {
        (row["source_table"], row["source_key"], row["source_component"]): row["disposition"]
        for row in migrated_conn.execute(
            """
            SELECT source_table, source_key, source_component, disposition
            FROM legacy_organization_ownership
            """
        ).fetchall()
    }
    assert ownership_decisions == {
        ("harvest_batches", "old_batch_1", "record"): "assigned",
        ("dispatch_recommendations", "1", "record"): "assigned",
        ("harvest_batches", "old_batch_2", "record"): "quarantined",
        ("dispatch_recommendations", "2", "record"): "quarantined",
        ("weather_observations", "1", "observation"): "shared",
        ("weather_observations", "1", "batch_association"): "quarantined",
        ("market_locations", "mkt_legacy", "catalogue"): "shared",
        ("market_locations", "mkt_legacy", "commercial_terms"): "quarantined",
    }
    assert migrated_conn.execute(
        "SELECT batch_id FROM weather_observations WHERE weather_id = 1"
    ).fetchone()["batch_id"] is None
    assert migrated_conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_legacy_batch_label'"
    ).fetchone() is not None
    assert migrated_conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'trigger' "
        "AND name = 'trg_legacy_batch_label_marker'"
    ).fetchone() is not None
    finalize_organization_ownership_sqlite(migrated_conn)
    for table in ("harvest_batches", "dispatch_recommendations", "actual_batch_outcomes"):
        owner_column = next(
            row
            for row in migrated_conn.execute(f"PRAGMA table_info({table})").fetchall()
            if row["name"] == "organization_id"
        )
        assert owner_column["notnull"] == 0
    assert migrated_conn.execute("SELECT COUNT(*) FROM harvest_batches").fetchone()[0] == 2
    with pytest.raises(sqlite3.IntegrityError, match="explicit quarantine"):
        migrated_conn.execute(
            "UPDATE harvest_batches SET organization_id = NULL WHERE batch_id = 'old_batch_1'"
        )
    migrated_conn.rollback()
    assert migrated_conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finalize_organization_ownership_sqlite(migrated_conn)

    # Repeated migration calls are strictly idempotent and produce zero errors.
    second_pass = migrate_database(migrated_conn)
    assert second_pass == []
    migrated_conn.close()

    reopened = initialize_database(legacy_db)
    assert reopened.execute("SELECT COUNT(*) FROM harvest_batches").fetchone()[0] == 2
    assert reopened.execute("PRAGMA foreign_key_check").fetchall() == []
    reopened.close()




def test_mandi_price_source_identity_migration_preserves_legacy_rows_and_allows_new_source(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy_mandi_prices.db"
    conn = initialize_database(db_path)
    conn.execute(
        """INSERT INTO crop_profiles
           (crop_id, common_name, agmarknet_commodity_name, category,
            ethylene_profile, default_packaging_type)
           VALUES ('tomato_migration', 'Tomato Migration', 'Tomato',
                   'vegetable', 'neutral', 'crate')"""
    )
    conn.execute(
        """INSERT INTO market_locations
           (market_id, market_name, agmarknet_market_name, district, state,
            latitude, longitude, is_verified)
           VALUES ('legacy_market', 'Kolar', 'Kolar APMC', 'Kolar', 'Karnataka',
                   13.13, 78.13, 1)"""
    )
    # Recreate the pre-source-identity table shape to exercise the real upgrade path.
    conn.execute("DROP TABLE mandi_prices")
    conn.execute(
        """
        CREATE TABLE mandi_prices (
            price_id INTEGER PRIMARY KEY AUTOINCREMENT,
            market_id TEXT NOT NULL REFERENCES market_locations(market_id),
            crop_id TEXT NOT NULL REFERENCES crop_profiles(crop_id),
            variety TEXT NOT NULL DEFAULT 'Other',
            grade TEXT NOT NULL DEFAULT 'FAQ',
            arrival_date TEXT NOT NULL,
            min_price_inr_per_kg REAL NOT NULL,
            modal_price_inr_per_kg REAL NOT NULL,
            max_price_inr_per_kg REAL NOT NULL,
            source_type TEXT NOT NULL,
            fetched_at TEXT NOT NULL,
            UNIQUE (market_id, crop_id, variety, grade, arrival_date, source_type)
        )
        """
    )
    conn.execute(
        """INSERT INTO mandi_prices
           (market_id, crop_id, variety, grade, arrival_date,
            min_price_inr_per_kg, modal_price_inr_per_kg, max_price_inr_per_kg,
            source_type, fetched_at)
           VALUES ('legacy_market', 'tomato_migration', 'Local', 'FAQ',
                   '2026-11-29', 9.0, 10.0, 11.0,
                   'observed_agmarknet_api', '2026-11-30T00:00:00Z')"""
    )
    conn.commit()

    applied = migrate_database(conn)

    legacy = conn.execute(
        """SELECT price_id, modal_price_inr_per_kg, source_identifier, source_name
           FROM mandi_prices"""
    ).fetchone()
    assert legacy["price_id"] == 1
    assert legacy["modal_price_inr_per_kg"] == pytest.approx(10.0)
    assert legacy["source_identifier"] == "9ef84268-d588-465a-a308-a864a43d0070"
    assert "data.gov.in" in legacy["source_name"]
    assert "mandi_prices.source_identity_unique" in applied

    # A second source for the same market/crop/variety/grade/date is retained,
    # rather than overwriting the migrated legacy observation.
    conn.execute(
        """INSERT INTO mandi_prices
           (market_id, crop_id, variety, grade, arrival_date,
            min_price_inr_per_kg, modal_price_inr_per_kg, max_price_inr_per_kg,
            source_type, fetched_at, source_identifier, source_name, source_endpoint)
           VALUES ('legacy_market', 'tomato_migration', 'Local', 'FAQ',
                   '2026-11-29', 10.0, 11.0, 12.0,
                   'observed_agmarknet_api', '2026-11-30T01:00:00Z',
                   'agmarknet-v2-public', 'AGMARKNET 2.0', '/market-price/lastweek')"""
    )
    rows = conn.execute(
        """SELECT source_identifier, modal_price_inr_per_kg
           FROM mandi_prices ORDER BY source_identifier"""
    ).fetchall()
    assert len(rows) == 2
    assert {row["source_identifier"] for row in rows} == {
        "9ef84268-d588-465a-a308-a864a43d0070",
        "agmarknet-v2-public",
    }

    # Re-running the migration must be idempotent and preserve both observations.
    assert migrate_database(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM mandi_prices").fetchone()[0] == 2
    conn.close()


def _insert_test_market(conn: sqlite3.Connection, market_id: str) -> None:
    conn.execute(
        """
        INSERT INTO market_locations (
            market_id, market_name, agmarknet_market_name, district, state,
            latitude, longitude, is_verified
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 1)
        """,
        (market_id, "Test Mandi", "Test Mandi", "Kolar", "Karnataka", 13.13, 78.13),
    )


def _insert_test_facility(conn: sqlite3.Connection, facility_id: str) -> None:
    conn.execute(
        """
        INSERT INTO cold_storage_facilities (
            facility_id, facility_name, district, state, latitude, longitude,
            chamber_temp_c, chamber_rh_pct, available_capacity_kg,
            operational_status, ethylene_zone, daily_fee_inr_per_kg,
            handling_fee_inr_per_kg, is_verified
        ) VALUES (?, 'Test Facility', 'Kolar', 'Karnataka', 13.13, 78.13,
                  10, 90, 1000, 'active', 'compatible', 1.0, 0.5, 0)
        """,
        (facility_id,),
    )


def test_organization_owned_tables_enforce_constraints(
    seeded_conn: sqlite3.Connection,
) -> None:
    actor = create_test_context(
        seeded_conn, username="schema_operator", role=Role.OPERATOR
    )
    _insert_test_market(seeded_conn, "schema_market")
    _insert_test_facility(seeded_conn, "schema_facility")
    batch_id = register_batch(
        seeded_conn,
        actor=actor,
        crop_id="tomato_firm_ripe",
        batch_label="Schema ownership lot",
        harvest_timestamp="2026-12-01T01:00:00Z",
        initial_weight_kg=100,
        origin_label="Kolar",
        origin_lat=13.13,
        origin_lon=78.13,
    )
    weather_id = seeded_conn.execute(
        """
        INSERT INTO weather_observations (
            latitude, longitude, forecast_hour_utc, temperature_2m_c,
            relative_humidity_pct, weather_source_mode, fetched_at
        ) VALUES (13.13, 78.13, '2026-12-01T02:00:00Z', 25, 70,
                  'api_observed_forecast', '2026-12-01T01:00:00Z')
        """
    ).lastrowid
    seeded_conn.execute(
        """
        INSERT INTO batch_weather_associations
            (organization_id, batch_id, weather_id, associated_at)
        VALUES (?, ?, ?, '2026-12-01T01:00:00Z')
        """,
        (actor.organization_id, batch_id, weather_id),
    )
    with pytest.raises(sqlite3.IntegrityError):
        seeded_conn.execute(
            """
            INSERT INTO batch_weather_associations
                (organization_id, batch_id, weather_id)
            VALUES (?, ?, ?)
            """,
            (actor.organization_id, batch_id, weather_id),
        )
    seeded_conn.execute(
        "INSERT INTO organizations (org_id, slug, name) VALUES ('schema-org-b', 'schema-org-b', 'Org B')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        seeded_conn.execute(
            """
            INSERT INTO batch_weather_associations
                (organization_id, batch_id, weather_id)
            VALUES ('schema-org-b', ?, ?)
            """,
            (batch_id, weather_id),
        )
    with pytest.raises(sqlite3.IntegrityError):
        seeded_conn.execute(
            """
            INSERT INTO batch_weather_associations
                (organization_id, batch_id, weather_id)
            VALUES (?, ?, 999999)
            """,
            (actor.organization_id, batch_id),
        )
    with pytest.raises(sqlite3.IntegrityError):
        seeded_conn.execute(
            """
            INSERT INTO batch_weather_associations
                (organization_id, batch_id, weather_id)
            VALUES (NULL, ?, ?)
            """,
            (batch_id, weather_id),
        )

    override_weather_id = seeded_conn.execute(
        """
        INSERT INTO weather_observations (
            latitude, longitude, forecast_hour_utc, temperature_2m_c,
            relative_humidity_pct, weather_source_mode, fetched_at
        ) VALUES (13.14, 78.13, '2026-12-01T02:00:00Z', 25, 70,
                  'user_override_assumption', '2026-12-01T01:00:00Z')
        """
    ).lastrowid
    with pytest.raises(sqlite3.IntegrityError):
        seeded_conn.execute(
            """
            INSERT INTO batch_weather_associations
                (organization_id, batch_id, weather_id)
            VALUES (?, ?, ?)
            """,
            (actor.organization_id, batch_id, override_weather_id),
        )

    quote_values = (
        "schema-quote",
        actor.organization_id,
        "schema_market",
        "tomato_firm_ripe",
        "Local",
        "FAQ",
        "2026-12-01T00:00:00Z",
        "2026-12-02T00:00:00Z",
        10.0,
        12.0,
        15.0,
        "INR/kg",
        actor.user_id,
    )
    quote_sql = """
        INSERT INTO organization_buyer_quotes (
            quote_id, organization_id, market_id, crop_id, variety, grade,
            quoted_at, valid_until, min_price_inr_per_kg, modal_price_inr_per_kg,
            max_price_inr_per_kg, price_unit_raw, created_by_user_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    seeded_conn.execute(quote_sql, quote_values)
    with pytest.raises(sqlite3.IntegrityError):
        seeded_conn.execute(
            quote_sql, ("schema-quote-no-org", None, *quote_values[2:])
        )
    with pytest.raises(sqlite3.IntegrityError):
        seeded_conn.execute(
            quote_sql,
            ("schema-quote-zero", *quote_values[1:8], 0, 0, 15, "INR/kg", actor.user_id),
        )
    with pytest.raises(sqlite3.IntegrityError):
        seeded_conn.execute(
            quote_sql,
            ("schema-quote-range", *quote_values[1:8], 13, 12, 15, "INR/kg", actor.user_id),
        )
    with pytest.raises(sqlite3.IntegrityError):
        seeded_conn.execute(
            quote_sql,
            (*quote_values[:7], "2026-11-30T00:00:00Z", *quote_values[8:]),
        )

    terms_sql = """
        INSERT INTO organization_market_terms (
            term_id, organization_id, market_id, effective_from, effective_to,
            commission_pct, cess_pct, provenance, created_by_user_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    seeded_conn.execute(
        terms_sql,
        (
            "schema-term",
            actor.organization_id,
            "schema_market",
            "2026-12-01",
            "2026-12-31",
            10,
            5,
            "verified test terms",
            actor.user_id,
        ),
    )
    with pytest.raises(sqlite3.IntegrityError):
        seeded_conn.execute(
            terms_sql,
            (
                "schema-term-over",
                actor.organization_id,
                "schema_market",
                "2026-12-01",
                None,
                100.1,
                5,
                "invalid",
                actor.user_id,
            ),
        )
    with pytest.raises(sqlite3.IntegrityError):
        seeded_conn.execute(
            terms_sql,
            (
                "schema-term-cess",
                actor.organization_id,
                "schema_market",
                "2026-12-01",
                None,
                10,
                -0.1,
                "invalid",
                actor.user_id,
            ),
        )
    with pytest.raises(sqlite3.IntegrityError):
        seeded_conn.execute(
            terms_sql,
            (
                "schema-term-no-org",
                None,
                "schema_market",
                "2026-12-01",
                None,
                10,
                5,
                "invalid",
                actor.user_id,
            ),
        )
    with pytest.raises(sqlite3.IntegrityError):
        seeded_conn.execute(
            terms_sql,
            (
                "schema-term-period",
                actor.organization_id,
                "schema_market",
                "2026-12-31",
                "2026-12-01",
                10,
                5,
                "invalid",
                actor.user_id,
            ),
        )

    offer_sql = """
        INSERT INTO organization_facility_offers (
            offer_id, organization_id, facility_id, available_capacity_kg,
            reserved_capacity_kg, operational_status, daily_fee_inr_per_kg,
            handling_fee_inr_per_kg, capacity_confirmed_at, capacity_ttl_hours,
            effective_from, effective_to, terms_json, provenance, created_by_user_id
        ) VALUES (?, ?, 'schema_facility', ?, ?, ?, ?, ?, '2026-12-01T00:00:00Z',
                  ?, '2026-12-01', ?, '{}', 'verified test offer', ?)
    """
    offer_base = (
        actor.organization_id,
        1000,
        200,
        "active",
        1,
        0.5,
        24,
        None,
        actor.user_id,
    )
    seeded_conn.execute(offer_sql, ("schema-offer", *offer_base))
    invalid_offers = (
        ("schema-offer-capacity", actor.organization_id, -1, 0, "active", 1, 0.5, 24, None, actor.user_id),
        ("schema-offer-reserved", actor.organization_id, 100, 101, "active", 1, 0.5, 24, None, actor.user_id),
        ("schema-offer-status", actor.organization_id, 100, 0, "unknown", 1, 0.5, 24, None, actor.user_id),
        ("schema-offer-ttl", actor.organization_id, 100, 0, "active", 1, 0.5, 0, None, actor.user_id),
        ("schema-offer-daily-fee", actor.organization_id, 100, 0, "active", -1, 0.5, 24, None, actor.user_id),
        ("schema-offer-handling-fee", actor.organization_id, 100, 0, "active", 1, -0.5, 24, None, actor.user_id),
        ("schema-offer-no-org", None, 100, 0, "active", 1, 0.5, 24, None, actor.user_id),
        ("schema-offer-period", actor.organization_id, 100, 0, "active", 1, 0.5, 24, "2026-11-30", actor.user_id),
    )
    for values in invalid_offers:
        with pytest.raises(sqlite3.IntegrityError):
            seeded_conn.execute(offer_sql, values)


def test_operational_legacy_classification_preserves_sources_and_is_idempotent(
    seeded_conn: sqlite3.Connection,
) -> None:
    actor = create_test_context(
        seeded_conn, username="legacy_weather_operator", role=Role.OPERATOR
    )
    batch_id = register_batch(
        seeded_conn,
        actor=actor,
        crop_id="tomato_firm_ripe",
        batch_label="Legacy weather batch",
        harvest_timestamp="2026-12-01T01:00:00Z",
        initial_weight_kg=100,
        origin_label="Kolar",
        origin_lat=13.13,
        origin_lon=78.13,
    )
    _insert_test_market(seeded_conn, "legacy_market")
    _insert_test_facility(seeded_conn, "legacy_facility")
    CropRegistry.seed_defaults(seeded_conn)
    seeded_conn.execute(
        """
        INSERT INTO mandi_prices (
            market_id, crop_id, variety, grade, arrival_date, modal_price_inr_per_kg,
            source_type, fetched_at
        ) VALUES ('legacy_market', 'tomato_firm_ripe', 'Local', 'FAQ', '2026-12-01',
                  12, 'user_buyer_quote', '2026-12-01T01:00:00Z')
        """
    )

    for table in (
        "organization_facility_offers",
        "organization_market_terms",
        "organization_buyer_quotes",
        "batch_weather_associations",
    ):
        seeded_conn.execute(f"DROP TABLE {table}")
    seeded_conn.execute("DELETE FROM legacy_ownership_quarantine")
    seeded_conn.execute("DELETE FROM legacy_organization_ownership")

    def insert_weather(
        *,
        batch_reference: str | None,
        latitude: float,
        source_mode: str,
    ) -> int:
        seeded_conn.execute(
            "DROP TRIGGER IF EXISTS trg_weather_observations_no_legacy_batch_insert"
        )
        cursor = seeded_conn.execute(
            """
            INSERT INTO weather_observations (
                batch_id, latitude, longitude, forecast_hour_utc,
                temperature_2m_c, relative_humidity_pct, weather_source_mode, fetched_at
            ) VALUES (?, ?, 78.13, ?, 24, 70, ?, '2026-12-01T01:00:00Z')
            """,
            (
                batch_reference,
                latitude,
                f"2026-12-01T0{int(latitude * 10) % 8}:00:00Z",
                source_mode,
            ),
        )
        return int(cursor.lastrowid)

    valid_weather_id = insert_weather(
        batch_reference=batch_id,
        latitude=13.11,
        source_mode="api_observed_forecast",
    )
    shared_weather_id = insert_weather(
        batch_reference=None,
        latitude=13.12,
        source_mode="cached_api_snapshot",
    )
    seeded_conn.commit()
    seeded_conn.execute("PRAGMA foreign_keys = OFF")
    dangling_weather_id = insert_weather(
        batch_reference="missing-legacy-batch",
        latitude=13.15,
        source_mode="api_observed_forecast",
    )
    override_weather_id = insert_weather(
        batch_reference="missing-override-batch",
        latitude=13.16,
        source_mode="user_override_assumption",
    )
    seeded_conn.commit()
    seeded_conn.execute("PRAGMA foreign_keys = ON")

    applied = migrate_database(seeded_conn)
    assert "operational_data_ownership.expand" in applied
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM batch_weather_associations"
    ).fetchone()[0] == 1
    association = seeded_conn.execute(
        "SELECT organization_id, batch_id FROM batch_weather_associations WHERE weather_id = ?",
        (valid_weather_id,),
    ).fetchone()
    assert tuple(association) == (actor.organization_id, batch_id)
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM batch_weather_associations WHERE weather_id = ?",
        (shared_weather_id,),
    ).fetchone()[0] == 0
    assert seeded_conn.execute(
        "SELECT batch_id FROM weather_observations WHERE weather_id = ?",
        (shared_weather_id,),
    ).fetchone()["batch_id"] is None
    assert seeded_conn.execute(
        "SELECT batch_id FROM weather_observations WHERE weather_id = ?",
        (dangling_weather_id,),
    ).fetchone()["batch_id"] is None
    assert seeded_conn.execute(
        "SELECT batch_id FROM weather_observations WHERE weather_id = ?",
        (override_weather_id,),
    ).fetchone()["batch_id"] is None
    assert seeded_conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM weather_observations"
    ).fetchone()[0] == 4
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM organization_buyer_quotes"
    ).fetchone()[0] == 0
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM organization_market_terms"
    ).fetchone()[0] == 0
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM organization_facility_offers"
    ).fetchone()[0] == 0

    decisions = {
        (row["source_key"], row["source_component"]): row["disposition"]
        for row in seeded_conn.execute(
            """
            SELECT source_key, source_component, disposition
            FROM legacy_organization_ownership
            WHERE source_table = 'weather_observations'
            """
        ).fetchall()
    }
    assert decisions[(str(valid_weather_id), "observation")] == "shared"
    assert decisions[(str(valid_weather_id), "batch_association")] == "assigned"
    assert decisions[(str(shared_weather_id), "observation")] == "shared"
    assert decisions[(str(dangling_weather_id), "observation")] == "shared"
    assert decisions[(str(dangling_weather_id), "batch_association")] == "quarantined"
    assert decisions[(str(override_weather_id), "override")] == "quarantined"
    assert decisions[(str(override_weather_id), "batch_association")] == "quarantined"

    quarantined_sources = {
        (row["source_table"], row["source_key"], row["source_component"]): row
        for row in seeded_conn.execute(
            "SELECT * FROM legacy_ownership_quarantine"
        ).fetchall()
    }
    assert (
        "mandi_prices",
        "1",
        "buyer_quote",
    ) in quarantined_sources
    assert (
        "market_locations",
        "legacy_market",
        "commercial_terms",
    ) in quarantined_sources
    assert (
        "cold_storage_facilities",
        "legacy_facility",
        "record",
    ) in quarantined_sources
    assert seeded_conn.execute(
        """
        SELECT COUNT(*) FROM legacy_organization_ownership
        WHERE disposition = 'quarantined' AND organization_id IS NULL
          AND source_table IN (
              'mandi_prices', 'market_locations', 'cold_storage_facilities'
          )
        """
    ).fetchone()[0] == 3
    assert quarantined_sources[
        ("weather_observations", str(dangling_weather_id), "batch_association")
    ]["evidence"]
    assert "missing-legacy-batch" in quarantined_sources[
        ("weather_observations", str(dangling_weather_id), "batch_association")
    ]["payload_json"]
    assert "missing-override-batch" in quarantined_sources[
        ("weather_observations", str(override_weather_id), "batch_association")
    ]["payload_json"]
    with pytest.raises(sqlite3.IntegrityError, match="must use batch_weather_associations"):
        seeded_conn.execute(
            """
            INSERT INTO weather_observations (
                batch_id, latitude, longitude, forecast_hour_utc,
                temperature_2m_c, relative_humidity_pct, weather_source_mode, fetched_at
            ) VALUES (?, 13.17, 78.13, '2026-12-01T04:00:00Z', 24, 70,
                      'api_observed_forecast', '2026-12-01T01:00:00Z')
            """,
            (batch_id,),
        )
    record_legacy_data_classification(
        seeded_conn,
        LegacyDataClassificationDecision(
            source_table="mandi_prices",
            source_key="1",
            source_component="buyer_quote",
            disposition="assigned",
            organization_id=actor.organization_id,
            evidence="Manual review confirmed the quote's organization provenance.",
            decided_by=actor.user_id,
        ),
    )
    resolved_quote = seeded_conn.execute(
        """
        SELECT resolved_by, resolved_organization_id, resolved_at, resolution_evidence,
               payload_json
        FROM legacy_ownership_quarantine
        WHERE source_table = 'mandi_prices' AND source_key = '1'
          AND source_component = 'buyer_quote'
        """
    ).fetchone()
    assert resolved_quote["resolved_by"] == actor.user_id
    assert resolved_quote["resolved_organization_id"] == actor.organization_id
    assert resolved_quote["resolved_at"]
    assert "Manual review" in resolved_quote["resolution_evidence"]
    assert '"market_id": "legacy_market"' in resolved_quote["payload_json"]
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM mandi_prices WHERE price_id = 1"
    ).fetchone()[0] == 1
    assert migrate_database(seeded_conn) == []


def test_operational_data_migration_rolls_back_on_failure(
    seeded_conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import harvestshield.db.schema as schema_module

    _insert_test_market(seeded_conn, "rollback_market")
    for table in (
        "organization_facility_offers",
        "organization_market_terms",
        "organization_buyer_quotes",
        "batch_weather_associations",
    ):
        seeded_conn.execute(f"DROP TABLE {table}")

    def fail_classification(_: sqlite3.Connection) -> bool:
        raise RuntimeError("forced migration failure")

    monkeypatch.setattr(
        schema_module, "_classify_legacy_operational_data_sqlite", fail_classification
    )
    with pytest.raises(RuntimeError, match="forced migration failure"):
        migrate_database(seeded_conn)

    tables = {
        row["name"]
        for row in seeded_conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    assert not {
        "batch_weather_associations",
        "organization_buyer_quotes",
        "organization_market_terms",
        "organization_facility_offers",
    }.intersection(tables)
    assert seeded_conn.execute(
        "SELECT market_id FROM market_locations WHERE market_id = 'rollback_market'"
    ).fetchone() is not None


def test_actual_batch_outcomes_ownership_triggers_and_fk_protections(
    seeded_conn: sqlite3.Connection,
) -> None:
    seeded_conn.execute(
        "INSERT INTO organizations (org_id, slug, name) VALUES ('org-b', 'org-b', 'FPO B')"
    )
    _insert_test_market(seeded_conn, "mkt_outcome_scope")

    for batch_id, organization_id in (
        ("batch_org_a1", "pilot-default"),
        ("batch_org_a2", "pilot-default"),
        ("batch_org_a3", "pilot-default"),
        ("batch_org_b", "org-b"),
    ):
        seeded_conn.execute(
            """
            INSERT INTO harvest_batches (
                batch_id, organization_id, crop_id, batch_label, harvest_timestamp,
                initial_weight_kg, origin_label, origin_lat, origin_lon,
                effective_quality_factor
            ) VALUES (?, ?, 'tomato_firm_ripe', ?, '2026-11-28T06:00:00Z',
                      100.0, 'Baramati', 18.15, 74.58, 0.9)
            """,
            (batch_id, organization_id, batch_id),
        )

    param_id = seeded_conn.execute(
        "SELECT param_id FROM crop_deterioration_parameters "
        "WHERE crop_id = 'tomato_firm_ripe' AND is_active = 1"
    ).fetchone()["param_id"]
    rec_sql = """
        INSERT INTO dispatch_recommendations (
            run_id, organization_id, batch_id, crop_param_id, strategy_type,
            target_market_id, cold_facility_id, hold_hours, est_transit_hours,
            transit_time_source, est_road_distance_km, f_mass, cumulative_d,
            f_cull, arrival_condition_tier, price_basis_type,
            observed_base_price_inr_per_kg, price_multiplier_applied,
            effective_price_inr_per_kg, est_marketable_qty_kg,
            est_spoilage_loss_kg, gross_revenue_inr, pack_cost_inr,
            precool_cost_inr, labor_cost_inr, transport_cost_inr,
            cold_storage_cost_inr, mandi_fees_inr, net_return_inr, rank_order,
            is_feasible, calibration_status, price_multiplier_status,
            q10_interval_status, q10_low_temp_mode, q10_high_temp_mode,
            engine_version, input_snapshot_json
        ) VALUES (
            ?, ?, ?, ?, 'direct_dispatch', 'mkt_outcome_scope', NULL, 0.0, 2.0,
            'speed_estimate', 25.0, 0.99, 0.1, 0.0, 'Tier 1 (High)',
            'observed_agmarknet', 20.0, 1.0, 20.0, 99.0, 1.0, 1980.0,
            0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1980.0, 1, 1,
            'uncalibrated_illustrative_default', 'observed_no_multiplier',
            'within_interval', 'extrapolate_with_warning',
            'extrapolate_with_warning', 'test-engine', '{}'
        )
    """
    rec_a1 = seeded_conn.execute(
        rec_sql, ("run_a1", "pilot-default", "batch_org_a1", param_id)
    ).lastrowid
    rec_a2 = seeded_conn.execute(
        rec_sql, ("run_a2", "pilot-default", "batch_org_a2", param_id)
    ).lastrowid
    rec_b = seeded_conn.execute(
        rec_sql, ("run_b1", "org-b", "batch_org_b", param_id)
    ).lastrowid

    outcome_insert_sql = """
        INSERT INTO actual_batch_outcomes (
            organization_id, batch_id, chosen_rec_id, actual_market_id,
            actual_sold_weight_kg, actual_spoilage_kg, actual_sale_price_inr_per_kg,
            actual_total_costs_inr, actual_net_return_inr
        ) VALUES (?, ?, ?, 'mkt_outcome_scope', 90.0, 10.0, 20.0, 100.0, 1700.0)
    """

    # 1. Cross-organization batch is rejected by the composite FK, not the recommendation trigger.
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY constraint failed"):
        seeded_conn.execute(outcome_insert_sql, ("org-b", "batch_org_a1", None))

    # 2. Cross-organization chosen_rec_id is rejected on INSERT by the ownership trigger.
    with pytest.raises(
        sqlite3.IntegrityError,
        match="outcome recommendation must match organization and batch",
    ):
        seeded_conn.execute(outcome_insert_sql, ("pilot-default", "batch_org_a1", rec_b))

    # 3. Same-organization but different-batch chosen_rec_id is rejected on INSERT by the trigger.
    with pytest.raises(
        sqlite3.IntegrityError,
        match="outcome recommendation must match organization and batch",
    ):
        seeded_conn.execute(outcome_insert_sql, ("pilot-default", "batch_org_a1", rec_a2))

    # 4. Valid same-organization batch + recommendation and NULL chosen_rec_id are accepted.
    outcome_a1 = seeded_conn.execute(
        outcome_insert_sql, ("pilot-default", "batch_org_a1", rec_a1)
    ).lastrowid
    outcome_a2 = seeded_conn.execute(
        outcome_insert_sql, ("pilot-default", "batch_org_a2", None)
    ).lastrowid

    # 5. Cross-org and same-org/different-batch chosen_rec_id are rejected on UPDATE by the trigger.
    with pytest.raises(
        sqlite3.IntegrityError,
        match="outcome recommendation must match organization and batch",
    ):
        seeded_conn.execute(
            "UPDATE actual_batch_outcomes SET chosen_rec_id = ? WHERE outcome_id = ?",
            (rec_b, outcome_a1),
        )
    with pytest.raises(
        sqlite3.IntegrityError,
        match="outcome recommendation must match organization and batch",
    ):
        seeded_conn.execute(
            "UPDATE actual_batch_outcomes SET chosen_rec_id = ? WHERE outcome_id = ?",
            (rec_a2, outcome_a1),
        )
    seeded_conn.execute(
        "UPDATE actual_batch_outcomes SET chosen_rec_id = ? WHERE outcome_id = ?",
        (rec_a2, outcome_a2),
    )

    # 6. With PRAGMA foreign_keys = OFF, SQLite triggers still block ownership mismatches.
    seeded_conn.execute("PRAGMA foreign_keys = OFF;")
    try:
        with pytest.raises(
            sqlite3.IntegrityError,
            match="outcome recommendation must match organization and batch",
        ):
            seeded_conn.execute(
                outcome_insert_sql, ("pilot-default", "batch_org_a3", rec_b)
            )
        with pytest.raises(
            sqlite3.IntegrityError,
            match="outcome recommendation must match organization and batch",
        ):
            seeded_conn.execute(
                outcome_insert_sql, ("pilot-default", "batch_org_a3", rec_a1)
            )
        with pytest.raises(
            sqlite3.IntegrityError,
            match="outcome recommendation must match organization and batch",
        ):
            seeded_conn.execute(
                "UPDATE actual_batch_outcomes SET chosen_rec_id = ? WHERE outcome_id = ?",
                (rec_b, outcome_a1),
            )
        with pytest.raises(
            sqlite3.IntegrityError,
            match="recommendation ownership cannot diverge from its outcome",
        ):
            seeded_conn.execute(
                "UPDATE dispatch_recommendations SET batch_id = 'batch_org_a3' WHERE rec_id = ?",
                (rec_a1,),
            )
    finally:
        seeded_conn.execute("PRAGMA foreign_keys = ON;")


def test_actual_batch_outcomes_postgres_trigger_parity() -> None:
    from harvestshield.db.postgres_schema import (
        POSTGRES_ORG_OWNERSHIP_STATEMENTS,
        POSTGRES_SCHEMA_STATEMENTS,
    )

    base_sql = "\n".join(POSTGRES_SCHEMA_STATEMENTS)
    assert "UNIQUE (organization_id, batch_id, rec_id)" in base_sql
    assert "UNIQUE (organization_id, batch_id)" in base_sql
    assert "FOREIGN KEY (organization_id, batch_id)" in base_sql

    transition_sql = "\n".join(POSTGRES_ORG_OWNERSHIP_STATEMENTS)
    assert "trg_outcome_recommendation_owner" in transition_sql
    assert "BEFORE INSERT OR UPDATE OF organization_id, batch_id, chosen_rec_id" in transition_sql
    assert "ON actual_batch_outcomes" in transition_sql
    assert "WHERE rec_id = NEW.chosen_rec_id" in transition_sql
    assert "AND organization_id = NEW.organization_id" in transition_sql
    assert "AND batch_id = NEW.batch_id" in transition_sql
    assert "outcome recommendation must match organization and batch" in transition_sql

    assert "trg_recommendation_owner_update" in transition_sql
    assert "BEFORE UPDATE OF rec_id, organization_id, batch_id" in transition_sql
    assert "ON dispatch_recommendations" in transition_sql
    assert "recommendation ownership cannot diverge from its outcome" in transition_sql
