"""Tests for the 9-table SQLite schema, foreign keys, unique indexes, and CHECK constraints."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from harvestshield.db.schema import EXPECTED_TABLES, initialize_database, migrate_database


def test_all_nine_tables_and_foreign_keys_enabled(db_conn: sqlite3.Connection) -> None:
    fk_state = db_conn.execute("PRAGMA foreign_keys;").fetchone()[0]
    assert fk_state == 1

    rows = db_conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%';"
    ).fetchall()
    table_names = {r["name"] for r in rows}
    assert set(EXPECTED_TABLES).issubset(table_names)
    assert len(EXPECTED_TABLES) == 9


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
            batch_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
            origin_label, origin_lat, origin_lon, effective_quality_factor
        ) VALUES (
            'batch_1', 'tomato_firm_ripe', 'Lot A', '2026-11-28T06:00:00Z', 1000.0,
            'Baramati', 18.15, 74.58, 0.90
        )
        """
    )
    param_id = seeded_conn.execute(
        "SELECT param_id FROM crop_deterioration_parameters WHERE crop_id = 'tomato_firm_ripe' AND is_active = 1"
    ).fetchone()["param_id"]

    insert_sql = """
        INSERT INTO dispatch_recommendations (
            run_id, batch_id, crop_param_id, strategy_type, target_market_id,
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
            ?, 'batch_1', ?, 'direct_dispatch', 'mkt_1',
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
    seeded_conn.execute(insert_sql, ("run_1", param_id))

    # Duplicate scenario in same run_id with NULL cold_facility_id must fail.
    with pytest.raises(sqlite3.IntegrityError):
        seeded_conn.execute(insert_sql, ("run_1", param_id))

    # Same scenario in a new optimization run_id must succeed for historical auditability.
    seeded_conn.execute(insert_sql, ("run_2", param_id))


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
            effective_quality_factor REAL NOT NULL,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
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
            origin_label, origin_lat, origin_lon, effective_quality_factor
        ) VALUES (
            'old_batch_1', 'tomato_firm_ripe', 'Legacy M3 Lot', '2026-11-28T05:00:00Z', 500.0,
            'Baramati', 18.15, 74.58, 0.88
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
            engine_version, input_snapshot_json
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
            'v2.1.4-m2', '{}'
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
        "SELECT batch_label, effective_quality_factor, human_review_status FROM harvest_batches WHERE batch_id = 'old_batch_1'"
    ).fetchone()
    assert old_batch["batch_label"] == "Legacy M3 Lot"
    assert old_batch["effective_quality_factor"] == pytest.approx(0.88)
    assert old_batch["human_review_status"] == "pending_review"

    old_rec = migrated_conn.execute(
        "SELECT net_return_inr, freeze_penalty_per_c FROM dispatch_recommendations WHERE run_id = 'old_run_1'"
    ).fetchone()
    assert old_rec["net_return_inr"] == pytest.approx(8595.5)
    assert old_rec["freeze_penalty_per_c"] == pytest.approx(1.0)

    # Repeated migration calls are strictly idempotent and produce zero errors.
    second_pass = migrate_database(migrated_conn)
    assert second_pass == []
    migrated_conn.close()

    reopened = initialize_database(legacy_db)
    assert reopened.execute("SELECT COUNT(*) FROM harvest_batches").fetchone()[0] == 1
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
