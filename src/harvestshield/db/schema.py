"""Nine-table SQLite schema definition and connection helper (Architecture V2.1.4)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

EXPECTED_TABLES: tuple[str, ...] = (
    "crop_profiles",
    "crop_deterioration_parameters",
    "market_locations",
    "mandi_prices",
    "cold_storage_facilities",
    "harvest_batches",
    "weather_observations",
    "dispatch_recommendations",
    "actual_batch_outcomes",
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS crop_profiles (
    crop_id TEXT PRIMARY KEY,
    common_name TEXT NOT NULL UNIQUE,
    agmarknet_commodity_name TEXT NOT NULL,
    category TEXT NOT NULL CHECK (category IN ('fruit', 'vegetable', 'leafy')),
    ethylene_profile TEXT NOT NULL CHECK (ethylene_profile IN ('producer', 'sensitive', 'neutral')),
    default_packaging_type TEXT NOT NULL,
    default_pack_cost_per_kg REAL NOT NULL DEFAULT 0.0 CHECK (default_pack_cost_per_kg >= 0.0),
    co2e_kg_per_kg_lost REAL NULL CHECK (co2e_kg_per_kg_lost IS NULL OR co2e_kg_per_kg_lost >= 0.0),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS crop_deterioration_parameters (
    param_id INTEGER PRIMARY KEY AUTOINCREMENT,
    crop_id TEXT NOT NULL REFERENCES crop_profiles(crop_id) ON DELETE RESTRICT,
    param_version TEXT NOT NULL,
    effective_from TEXT NOT NULL,
    effective_to TEXT NULL,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),

    ref_temp_c REAL NOT NULL,
    baseline_shelf_life_hours REAL NOT NULL CHECK (baseline_shelf_life_hours > 0.0),
    q10_coefficient REAL NOT NULL CHECK (q10_coefficient > 1.0),
    q10_interval_min_c REAL NOT NULL,
    q10_interval_max_c REAL NOT NULL,

    freezing_point_c REAL NULL,
    freezing_threshold_status TEXT NOT NULL
        CHECK (freezing_threshold_status IN ('verified', 'estimated', 'not_applicable', 'unknown')),
    chilling_injury_temp_c REAL NULL,
    chilling_threshold_status TEXT NOT NULL
        CHECK (chilling_threshold_status IN ('verified', 'estimated', 'not_applicable', 'unknown')),

    max_cold_storage_temp_c REAL NOT NULL,
    rh_opt_min REAL NOT NULL CHECK (rh_opt_min >= 0.0 AND rh_opt_min <= 100.0),
    rh_opt_max REAL NOT NULL CHECK (rh_opt_max >= rh_opt_min AND rh_opt_max <= 100.0),

    k_transp REAL NOT NULL CHECK (k_transp >= 0.0),
    beta_high_rh REAL NOT NULL CHECK (beta_high_rh >= 0.0),
    beta_chill REAL NOT NULL CHECK (beta_chill >= 0.0),
    d_onset REAL NOT NULL CHECK (d_onset > 0.0 AND d_onset < 1.0),
    cull_gamma REAL NOT NULL CHECK (cull_gamma >= 1.0),
    max_acceptable_spoilage_pct REAL NOT NULL CHECK (max_acceptable_spoilage_pct > 0.0 AND max_acceptable_spoilage_pct <= 100.0),

    calibration_status TEXT NOT NULL
        CHECK (calibration_status IN ('uncalibrated_illustrative_default', 'field_calibrated')),
    evidence_status TEXT NOT NULL
        CHECK (evidence_status IN ('verified_primary_source', 'illustrative_pending_citation')),

    source_title TEXT NULL,
    source_organization_author TEXT NULL,
    source_publication_version TEXT NULL,
    source_url TEXT NULL,
    source_page_or_table TEXT NULL,
    source_commodity_name TEXT NULL,
    source_temp_interval_c TEXT NULL,
    reviewed_at TEXT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),

    UNIQUE (crop_id, param_version),
    CHECK (q10_interval_max_c > q10_interval_min_c),
    CHECK (
        (freezing_threshold_status IN ('verified', 'estimated') AND freezing_point_c IS NOT NULL)
        OR (freezing_threshold_status IN ('not_applicable', 'unknown') AND freezing_point_c IS NULL)
    ),
    CHECK (
        (chilling_threshold_status IN ('verified', 'estimated') AND chilling_injury_temp_c IS NOT NULL)
        OR (chilling_threshold_status IN ('not_applicable', 'unknown') AND chilling_injury_temp_c IS NULL)
    ),
    CHECK (
        (freezing_threshold_status != 'verified' AND chilling_threshold_status != 'verified')
        OR evidence_status = 'verified_primary_source'
    ),
    CHECK (
        evidence_status != 'verified_primary_source'
        OR (
            source_title IS NOT NULL AND LENGTH(TRIM(source_title)) > 0
            AND source_organization_author IS NOT NULL AND LENGTH(TRIM(source_organization_author)) > 0
            AND source_publication_version IS NOT NULL AND LENGTH(TRIM(source_publication_version)) > 0
            AND source_url IS NOT NULL AND LENGTH(TRIM(source_url)) > 0
            AND source_page_or_table IS NOT NULL AND LENGTH(TRIM(source_page_or_table)) > 0
            AND source_commodity_name IS NOT NULL AND LENGTH(TRIM(source_commodity_name)) > 0
            AND source_temp_interval_c IS NOT NULL AND LENGTH(TRIM(source_temp_interval_c)) > 0
            AND reviewed_at IS NOT NULL AND LENGTH(TRIM(reviewed_at)) > 0
        )
    )
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_crop_params_active
    ON crop_deterioration_parameters (crop_id)
    WHERE is_active = 1;

CREATE TABLE IF NOT EXISTS market_locations (
    market_id TEXT PRIMARY KEY,
    market_name TEXT NOT NULL,
    agmarknet_market_name TEXT NOT NULL,
    district TEXT NOT NULL,
    state TEXT NOT NULL,
    latitude REAL NOT NULL CHECK (latitude >= -90.0 AND latitude <= 90.0),
    longitude REAL NOT NULL CHECK (longitude >= -180.0 AND longitude <= 180.0),
    default_commission_pct REAL NOT NULL DEFAULT 0.0 CHECK (default_commission_pct >= 0.0 AND default_commission_pct <= 100.0),
    default_cess_pct REAL NOT NULL DEFAULT 0.0 CHECK (default_cess_pct >= 0.0 AND default_cess_pct <= 100.0),
    is_verified INTEGER NOT NULL DEFAULT 0 CHECK (is_verified IN (0, 1)),
    UNIQUE (agmarknet_market_name, district, state)
);

CREATE TABLE IF NOT EXISTS mandi_prices (
    price_id INTEGER PRIMARY KEY AUTOINCREMENT,
    market_id TEXT NOT NULL REFERENCES market_locations(market_id) ON DELETE RESTRICT,
    crop_id TEXT NOT NULL REFERENCES crop_profiles(crop_id) ON DELETE RESTRICT,
    variety TEXT NOT NULL DEFAULT 'Other',
    grade TEXT NOT NULL DEFAULT 'FAQ',
    arrival_date TEXT NOT NULL,
    min_price_inr_per_kg REAL NULL CHECK (min_price_inr_per_kg IS NULL OR min_price_inr_per_kg >= 0.0),
    modal_price_inr_per_kg REAL NOT NULL CHECK (modal_price_inr_per_kg > 0.0),
    max_price_inr_per_kg REAL NULL CHECK (
        max_price_inr_per_kg IS NULL
        OR min_price_inr_per_kg IS NULL
        OR max_price_inr_per_kg >= min_price_inr_per_kg
    ),
    source_type TEXT NOT NULL CHECK (source_type IN ('observed_agmarknet_api', 'observed_agmarknet_csv', 'user_buyer_quote')),
    fetched_at TEXT NOT NULL,
    min_price_inr_per_quintal REAL NULL,
    modal_price_inr_per_quintal REAL NULL,
    max_price_inr_per_quintal REAL NULL,
    price_unit_raw TEXT NULL,
    source_name TEXT NULL,
    source_identifier TEXT NULL,
    source_endpoint TEXT NULL,
    UNIQUE (market_id, crop_id, variety, grade, arrival_date, source_type, source_identifier)
);

CREATE INDEX IF NOT EXISTS idx_mandi_prices_crop_date
    ON mandi_prices (crop_id, arrival_date);

CREATE TABLE IF NOT EXISTS cold_storage_facilities (
    facility_id TEXT PRIMARY KEY,
    facility_name TEXT NOT NULL,
    district TEXT NOT NULL,
    state TEXT NOT NULL,
    latitude REAL NOT NULL CHECK (latitude >= -90.0 AND latitude <= 90.0),
    longitude REAL NOT NULL CHECK (longitude >= -180.0 AND longitude <= 180.0),
    chamber_temp_c REAL NOT NULL,
    chamber_rh_pct REAL NOT NULL CHECK (chamber_rh_pct >= 0.0 AND chamber_rh_pct <= 100.0),
    available_capacity_kg REAL NOT NULL CHECK (available_capacity_kg >= 0.0),
    operational_status TEXT NOT NULL CHECK (operational_status IN ('active', 'maintenance', 'inactive')),
    ethylene_zone TEXT NOT NULL CHECK (ethylene_zone IN ('compatible', 'mixed_warning', 'isolated')),
    daily_fee_inr_per_kg REAL NOT NULL CHECK (daily_fee_inr_per_kg >= 0.0),
    handling_fee_inr_per_kg REAL NOT NULL CHECK (handling_fee_inr_per_kg >= 0.0),
    verification_source TEXT NULL,
    is_verified INTEGER NOT NULL DEFAULT 0 CHECK (is_verified IN (0, 1)),
    verified_at TEXT NULL,
    capacity_confirmed_at TEXT NULL,
    capacity_ttl_hours INTEGER NOT NULL DEFAULT 24 CHECK (capacity_ttl_hours > 0),
    CHECK (is_verified = 0 OR (verified_at IS NOT NULL AND LENGTH(TRIM(verified_at)) > 0))
);

CREATE INDEX IF NOT EXISTS idx_cold_hub_status
    ON cold_storage_facilities (state, is_verified, operational_status, capacity_confirmed_at);

CREATE TABLE IF NOT EXISTS harvest_batches (
    batch_id TEXT PRIMARY KEY,
    crop_id TEXT NOT NULL REFERENCES crop_profiles(crop_id) ON DELETE RESTRICT,
    batch_label TEXT NOT NULL,
    harvest_timestamp TEXT NOT NULL,
    initial_weight_kg REAL NOT NULL CHECK (initial_weight_kg > 0.0),
    origin_label TEXT NOT NULL,
    origin_lat REAL NOT NULL CHECK (origin_lat >= -90.0 AND origin_lat <= 90.0),
    origin_lon REAL NOT NULL CHECK (origin_lon >= -180.0 AND origin_lon <= 180.0),
    image_sha256 TEXT NULL,
    image_reference TEXT NULL,
    ai_assessment_id TEXT NULL,
    ai_identified_crop TEXT NULL,
    ai_model_name TEXT NULL,
    ai_model_version TEXT NULL,
    ai_assessed_at TEXT NULL,
    ai_ripeness_stage TEXT NULL CHECK (ai_ripeness_stage IS NULL OR ai_ripeness_stage IN ('unripe', 'optimal', 'ripe', 'overripe', 'unknown')),
    ai_defect_severity TEXT NULL CHECK (ai_defect_severity IS NULL OR ai_defect_severity IN ('none', 'low', 'moderate', 'severe', 'unknown')),
    ai_quality_factor REAL NULL CHECK (ai_quality_factor IS NULL OR (ai_quality_factor >= 0.30 AND ai_quality_factor <= 1.00)),
    ai_confidence REAL NULL CHECK (ai_confidence IS NULL OR (ai_confidence >= 0.0 AND ai_confidence <= 1.0)),
    ai_uncertainty_flags_json TEXT NULL,
    ai_assessment_json TEXT NULL,
    human_review_status TEXT NOT NULL DEFAULT 'pending_review' CHECK (
        human_review_status IN (
            'pending_review',
            'accepted_unmodified',
            'manually_overridden',
            'rejected_mismatch_or_invalid'
        )
    ),
    human_reviewer_id TEXT NULL,
    human_review_notes TEXT NULL,
    human_reviewed_at TEXT NULL,
    human_override_used INTEGER NOT NULL DEFAULT 0 CHECK (human_override_used IN (0, 1)),
    effective_quality_factor REAL NOT NULL CHECK (effective_quality_factor >= 0.30 AND effective_quality_factor <= 1.00),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_harvest_batches_crop_created
    ON harvest_batches (crop_id, created_at);

CREATE TABLE IF NOT EXISTS weather_observations (
    weather_id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NULL REFERENCES harvest_batches(batch_id) ON DELETE SET NULL,
    latitude REAL NOT NULL CHECK (latitude >= -90.0 AND latitude <= 90.0),
    longitude REAL NOT NULL CHECK (longitude >= -180.0 AND longitude <= 180.0),
    forecast_hour_utc TEXT NOT NULL,
    temperature_2m_c REAL NOT NULL,
    relative_humidity_pct REAL NOT NULL CHECK (relative_humidity_pct >= 0.0 AND relative_humidity_pct <= 100.0),
    weather_source_mode TEXT NOT NULL CHECK (weather_source_mode IN ('api_observed_forecast', 'cached_api_snapshot', 'user_override_assumption')),
    fetched_at TEXT NOT NULL,
    UNIQUE (latitude, longitude, forecast_hour_utc, weather_source_mode)
);

CREATE INDEX IF NOT EXISTS idx_weather_loc_fetched
    ON weather_observations (latitude, longitude, fetched_at);

CREATE TABLE IF NOT EXISTS dispatch_recommendations (
    rec_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    batch_id TEXT NOT NULL REFERENCES harvest_batches(batch_id) ON DELETE CASCADE,
    crop_param_id INTEGER NOT NULL REFERENCES crop_deterioration_parameters(param_id) ON DELETE RESTRICT,
    strategy_type TEXT NOT NULL CHECK (strategy_type IN ('direct_dispatch', 'precool_and_hold_dispatch')),
    target_market_id TEXT NOT NULL REFERENCES market_locations(market_id) ON DELETE RESTRICT,
    cold_facility_id TEXT NULL REFERENCES cold_storage_facilities(facility_id) ON DELETE RESTRICT,
    hold_hours REAL NOT NULL DEFAULT 0.0 CHECK (hold_hours >= 0.0),
    est_transit_hours REAL NOT NULL CHECK (est_transit_hours >= 0.0),
    transit_time_source TEXT NOT NULL CHECK (transit_time_source IN ('speed_estimate', 'user_override')),
    est_road_distance_km REAL NOT NULL CHECK (est_road_distance_km >= 0.0),
    distance_basis TEXT NOT NULL DEFAULT 'haversine_tortuosity_proxy',
    f_mass REAL NOT NULL CHECK (f_mass >= 0.0 AND f_mass <= 1.0),
    cumulative_d REAL NOT NULL CHECK (cumulative_d >= 0.0),
    f_cull REAL NOT NULL CHECK (f_cull >= 0.0 AND f_cull <= 1.0),
    arrival_condition_tier TEXT NOT NULL CHECK (arrival_condition_tier IN ('Tier 1 (High)', 'Tier 2 (Moderate)', 'Tier 3 (Degraded)')),
    price_basis_type TEXT NOT NULL CHECK (price_basis_type IN ('observed_agmarknet', 'user_buyer_quote', 'estimated_condition_adjusted')),
    observed_base_price_inr_per_kg REAL NOT NULL CHECK (observed_base_price_inr_per_kg >= 0.0),
    price_multiplier_applied REAL NOT NULL CHECK (price_multiplier_applied > 0.0),
    effective_price_inr_per_kg REAL NOT NULL CHECK (effective_price_inr_per_kg >= 0.0),
    est_marketable_qty_kg REAL NOT NULL CHECK (est_marketable_qty_kg >= 0.0),
    est_spoilage_loss_kg REAL NOT NULL CHECK (est_spoilage_loss_kg >= 0.0),
    gross_revenue_inr REAL NOT NULL CHECK (gross_revenue_inr >= 0.0),
    pack_cost_inr REAL NOT NULL CHECK (pack_cost_inr >= 0.0),
    precool_cost_inr REAL NOT NULL CHECK (precool_cost_inr >= 0.0),
    labor_cost_inr REAL NOT NULL CHECK (labor_cost_inr >= 0.0),
    transport_cost_inr REAL NOT NULL CHECK (transport_cost_inr >= 0.0),
    cold_storage_cost_inr REAL NOT NULL CHECK (cold_storage_cost_inr >= 0.0),
    mandi_fees_inr REAL NOT NULL CHECK (mandi_fees_inr >= 0.0),
    net_return_inr REAL NOT NULL,
    rank_order INTEGER NOT NULL CHECK (rank_order >= 0),
    is_feasible INTEGER NOT NULL CHECK (is_feasible IN (0, 1)),
    rejection_reason TEXT NULL,
    scientific_safety_status TEXT NOT NULL DEFAULT 'unknown_threshold_manual_review' CHECK (
        scientific_safety_status IN (
            'scientifically_verified_safe',
            'estimated_threshold_warning',
            'unknown_threshold_manual_review',
            'human_authorized_exception',
            'blocked_unsafe',
            'not_applicable_only'
        )
    ),
    human_exception_json TEXT NULL,
    calibration_status TEXT NOT NULL,
    price_multiplier_status TEXT NOT NULL,
    freeze_penalty_per_c REAL NOT NULL DEFAULT 1.0 CHECK (freeze_penalty_per_c >= 0.0),
    freeze_penalty_units TEXT NOT NULL DEFAULT 'multiplier_increment_per_C_below_freezing_point',
    freeze_penalty_status TEXT NOT NULL DEFAULT 'uncalibrated_illustrative_assumption' CHECK (
        freeze_penalty_status IN (
            'uncalibrated_illustrative_assumption',
            'explicit_uncalibrated_assumption',
            'calibrated_explicit'
        )
    ),
    q10_below_interval_hours REAL NOT NULL DEFAULT 0.0 CHECK (q10_below_interval_hours >= 0.0),
    q10_above_interval_hours REAL NOT NULL DEFAULT 0.0 CHECK (q10_above_interval_hours >= 0.0),
    chilling_exposure_hours REAL NOT NULL DEFAULT 0.0 CHECK (chilling_exposure_hours >= 0.0),
    freezing_exposure_hours REAL NOT NULL DEFAULT 0.0 CHECK (freezing_exposure_hours >= 0.0),
    q10_interval_status TEXT NOT NULL CHECK (
        q10_interval_status IN (
            'within_interval',
            'below_interval_only',
            'above_interval_only',
            'both_below_and_above',
            'uncalibrated_interval'
        )
    ),
    q10_low_temp_mode TEXT NOT NULL CHECK (q10_low_temp_mode IN ('extrapolate_with_warning', 'capped_rate_at_min_scenario')),
    q10_high_temp_mode TEXT NOT NULL CHECK (q10_high_temp_mode IN ('extrapolate_with_warning', 'capped_rate_at_max_scenario')),
    engine_version TEXT NOT NULL,
    input_snapshot_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_rec_unique_scenario
    ON dispatch_recommendations (
        run_id,
        batch_id,
        strategy_type,
        target_market_id,
        COALESCE(cold_facility_id, ''),
        hold_hours
    );

CREATE INDEX IF NOT EXISTS idx_rec_batch_rank
    ON dispatch_recommendations (batch_id, rank_order);

CREATE TABLE IF NOT EXISTS actual_batch_outcomes (
    outcome_id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL REFERENCES harvest_batches(batch_id) ON DELETE CASCADE,
    chosen_rec_id INTEGER NULL REFERENCES dispatch_recommendations(rec_id) ON DELETE SET NULL,
    actual_market_id TEXT NOT NULL REFERENCES market_locations(market_id) ON DELETE RESTRICT,
    actual_sold_weight_kg REAL NOT NULL CHECK (actual_sold_weight_kg >= 0.0),
    actual_spoilage_kg REAL NOT NULL CHECK (actual_spoilage_kg >= 0.0),
    actual_sale_price_inr_per_kg REAL NOT NULL CHECK (actual_sale_price_inr_per_kg >= 0.0),
    actual_total_costs_inr REAL NOT NULL CHECK (actual_total_costs_inr >= 0.0),
    actual_net_return_inr REAL NOT NULL,
    farmer_notes TEXT NULL,
    recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (batch_id)
);
"""


_HARVEST_BATCHES_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("image_reference", "TEXT NULL"),
    ("ai_assessment_id", "TEXT NULL"),
    ("ai_identified_crop", "TEXT NULL"),
    ("ai_model_name", "TEXT NULL"),
    ("ai_model_version", "TEXT NULL"),
    ("ai_assessed_at", "TEXT NULL"),
    ("ai_uncertainty_flags_json", "TEXT NULL"),
    ("ai_assessment_json", "TEXT NULL"),
    (
        "human_review_status",
        "TEXT NOT NULL DEFAULT 'pending_review' CHECK ("
        "human_review_status IN ("
        "'pending_review', 'accepted_unmodified', 'manually_overridden', 'rejected_mismatch_or_invalid'"
        "))",
    ),
    ("human_reviewer_id", "TEXT NULL"),
    ("human_review_notes", "TEXT NULL"),
    ("human_reviewed_at", "TEXT NULL"),
)

_DISPATCH_RECOMMENDATIONS_MIGRATIONS: tuple[tuple[str, str], ...] = (
    (
        "scientific_safety_status",
        "TEXT NOT NULL DEFAULT 'unknown_threshold_manual_review' CHECK ("
        "scientific_safety_status IN ("
        "'scientifically_verified_safe', 'estimated_threshold_warning', "
        "'unknown_threshold_manual_review', 'human_authorized_exception', "
        "'blocked_unsafe', 'not_applicable_only'"
        "))",
    ),
    ("human_exception_json", "TEXT NULL"),
    (
        "freeze_penalty_per_c",
        "REAL NOT NULL DEFAULT 1.0 CHECK (freeze_penalty_per_c >= 0.0)",
    ),
    (
        "freeze_penalty_units",
        "TEXT NOT NULL DEFAULT 'multiplier_increment_per_C_below_freezing_point'",
    ),
    (
        "freeze_penalty_status",
        "TEXT NOT NULL DEFAULT 'uncalibrated_illustrative_assumption' CHECK ("
        "freeze_penalty_status IN ("
        "'uncalibrated_illustrative_assumption', 'explicit_uncalibrated_assumption', 'calibrated_explicit'"
        "))",
    ),
)


def _get_existing_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name});").fetchall()
    return {str(r["name"]) for r in rows}


def _make_mandi_price_bounds_nullable(conn: sqlite3.Connection) -> bool:
    """Rebuild legacy mandi_prices tables whose optional min/max bounds are NOT NULL."""
    columns = {
        str(row["name"]): row for row in conn.execute("PRAGMA table_info(mandi_prices)")
    }
    if not columns or not any(
        name in columns and int(columns[name]["notnull"]) == 1
        for name in ("min_price_inr_per_kg", "max_price_inr_per_kg")
    ):
        return False

    # mandi_prices has no inbound foreign-key references. Copy every field,
    # including price IDs and M5 provenance, before replacing the legacy table.
    with conn:
        conn.execute("""
            CREATE TABLE mandi_prices_nullable (
                price_id INTEGER PRIMARY KEY AUTOINCREMENT,
                market_id TEXT NOT NULL REFERENCES market_locations(market_id) ON DELETE RESTRICT,
                crop_id TEXT NOT NULL REFERENCES crop_profiles(crop_id) ON DELETE RESTRICT,
                variety TEXT NOT NULL DEFAULT 'Other',
                grade TEXT NOT NULL DEFAULT 'FAQ',
                arrival_date TEXT NOT NULL,
                min_price_inr_per_kg REAL NULL CHECK (min_price_inr_per_kg IS NULL OR min_price_inr_per_kg >= 0.0),
                modal_price_inr_per_kg REAL NOT NULL CHECK (modal_price_inr_per_kg > 0.0),
                max_price_inr_per_kg REAL NULL CHECK (
                    max_price_inr_per_kg IS NULL
                    OR min_price_inr_per_kg IS NULL
                    OR max_price_inr_per_kg >= min_price_inr_per_kg
                ),
                source_type TEXT NOT NULL CHECK (source_type IN ('observed_agmarknet_api', 'observed_agmarknet_csv', 'user_buyer_quote')),
                fetched_at TEXT NOT NULL,
                min_price_inr_per_quintal REAL NULL,
                modal_price_inr_per_quintal REAL NULL,
                max_price_inr_per_quintal REAL NULL,
                price_unit_raw TEXT NULL,
                source_name TEXT NULL,
                source_identifier TEXT NULL,
                source_endpoint TEXT NULL,
                UNIQUE (market_id, crop_id, variety, grade, arrival_date, source_type)
            );
        """)
        conn.execute("""
            INSERT INTO mandi_prices_nullable (
                price_id, market_id, crop_id, variety, grade, arrival_date,
                min_price_inr_per_kg, modal_price_inr_per_kg, max_price_inr_per_kg,
                source_type, fetched_at, min_price_inr_per_quintal,
                modal_price_inr_per_quintal, max_price_inr_per_quintal,
                price_unit_raw, source_name, source_identifier, source_endpoint
            )
            SELECT
                price_id, market_id, crop_id, variety, grade, arrival_date,
                min_price_inr_per_kg, modal_price_inr_per_kg, max_price_inr_per_kg,
                source_type, fetched_at, min_price_inr_per_quintal,
                modal_price_inr_per_quintal, max_price_inr_per_quintal, price_unit_raw,
                source_name, source_identifier, source_endpoint
            FROM mandi_prices;
        """)
        conn.execute("DROP TABLE mandi_prices;")
        conn.execute("ALTER TABLE mandi_prices_nullable RENAME TO mandi_prices;")
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_mandi_prices_crop_date
            ON mandi_prices (crop_id, arrival_date);
        """)
    return True


def migrate_database(conn: sqlite3.Connection) -> list[str]:
    """Idempotently apply schema migrations while preserving existing records."""
    applied: list[str] = []
    _MANDI_PRICES_MIGRATIONS: tuple[tuple[str, str], ...] = (
        ("min_price_inr_per_quintal", "REAL NULL"),
        ("modal_price_inr_per_quintal", "REAL NULL"),
        ("max_price_inr_per_quintal", "REAL NULL"),
        ("price_unit_raw", "TEXT NULL"),
        ("source_name", "TEXT NULL"),
        ("source_identifier", "TEXT NULL"),
        ("source_endpoint", "TEXT NULL"),
    )
    migrations: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
        ("harvest_batches", _HARVEST_BATCHES_MIGRATIONS),
        ("dispatch_recommendations", _DISPATCH_RECOMMENDATIONS_MIGRATIONS),
        ("mandi_prices", _MANDI_PRICES_MIGRATIONS),
    )
    with conn:
        for table_name, column_specs in migrations:
            existing_cols = _get_existing_columns(conn, table_name)
            for col_name, col_def in column_specs:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def};")
                    applied.append(f"{table_name}.{col_name}")
    if _make_mandi_price_bounds_nullable(conn):
        applied.append("mandi_prices.optional_price_bounds_nullable")
    # Existing API observations predate the AGMARKNET 2.0 adapter and were
    # ingested through the data.gov.in resource. Preserve that known provenance.
    with conn:
        conn.execute(
            """
            UPDATE mandi_prices
            SET source_name = COALESCE(source_name, ?),
                source_identifier = COALESCE(source_identifier, ?),
                source_endpoint = COALESCE(source_endpoint, ?)
            WHERE source_type = 'observed_agmarknet_api'
              AND source_name IS NULL
            """,
            (
                "Directorate of Marketing and Inspection — data.gov.in Current Daily Price Dataset",
                "9ef84268-d588-465a-a308-a864a43d0070",
                "https://api.data.gov.in/resource/9ef84268-d588-465a-a308-a864a43d0070",
            ),
        )
    if _make_mandi_price_source_identity_unique(conn):
        applied.append("mandi_prices.source_identity_unique")
    return applied


def _make_mandi_price_source_identity_unique(conn: sqlite3.Connection) -> bool:
    """Rebuild mandi_prices so observations from distinct sources never collide."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='mandi_prices'"
    ).fetchone()
    if row is None:
        return False
    sql = str(row["sql"] or "")
    if "source_identifier)" in sql:
        return False
    with conn:
        conn.execute("""
            CREATE TABLE mandi_prices_source_identity (
                price_id INTEGER PRIMARY KEY AUTOINCREMENT,
                market_id TEXT NOT NULL REFERENCES market_locations(market_id) ON DELETE RESTRICT,
                crop_id TEXT NOT NULL REFERENCES crop_profiles(crop_id) ON DELETE RESTRICT,
                variety TEXT NOT NULL DEFAULT 'Other',
                grade TEXT NOT NULL DEFAULT 'FAQ',
                arrival_date TEXT NOT NULL,
                min_price_inr_per_kg REAL NULL CHECK (min_price_inr_per_kg IS NULL OR min_price_inr_per_kg >= 0.0),
                modal_price_inr_per_kg REAL NOT NULL CHECK (modal_price_inr_per_kg > 0.0),
                max_price_inr_per_kg REAL NULL CHECK (
                    max_price_inr_per_kg IS NULL OR min_price_inr_per_kg IS NULL
                    OR max_price_inr_per_kg >= min_price_inr_per_kg
                ),
                source_type TEXT NOT NULL CHECK (source_type IN ('observed_agmarknet_api', 'observed_agmarknet_csv', 'user_buyer_quote')),
                fetched_at TEXT NOT NULL,
                min_price_inr_per_quintal REAL NULL,
                modal_price_inr_per_quintal REAL NULL,
                max_price_inr_per_quintal REAL NULL,
                price_unit_raw TEXT NULL,
                source_name TEXT NULL,
                source_identifier TEXT NULL,
                source_endpoint TEXT NULL,
                UNIQUE (market_id, crop_id, variety, grade, arrival_date, source_type, source_identifier)
            )
        """)
        conn.execute("""
            INSERT INTO mandi_prices_source_identity (
                price_id, market_id, crop_id, variety, grade, arrival_date,
                min_price_inr_per_kg, modal_price_inr_per_kg, max_price_inr_per_kg,
                source_type, fetched_at, min_price_inr_per_quintal,
                modal_price_inr_per_quintal, max_price_inr_per_quintal,
                price_unit_raw, source_name, source_identifier, source_endpoint
            )
            SELECT
                price_id, market_id, crop_id, variety, grade, arrival_date,
                min_price_inr_per_kg, modal_price_inr_per_kg, max_price_inr_per_kg,
                source_type, fetched_at, min_price_inr_per_quintal,
                modal_price_inr_per_quintal, max_price_inr_per_quintal,
                price_unit_raw, source_name, source_identifier, source_endpoint
            FROM mandi_prices
        """)
        conn.execute("DROP TABLE mandi_prices")
        conn.execute("ALTER TABLE mandi_prices_source_identity RENAME TO mandi_prices")
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_mandi_prices_crop_date
            ON mandi_prices (crop_id, arrival_date)
        """)
    return True


def get_connection(db_path: Path | str) -> sqlite3.Connection:
    """Open a SQLite connection with foreign-key enforcement and WAL mode (for file DBs)."""
    target = str(db_path)
    if target != ":memory:":
        Path(target).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    if target != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL;")
    return conn


def initialize_database(db_path: Path | str) -> sqlite3.Connection:
    """Initialize all 9 HarvestShield tables and indexes and run idempotent column migrations."""
    conn = get_connection(db_path)
    conn.executescript(SCHEMA_SQL)
    migrate_database(conn)
    conn.commit()
    return conn


def initialize_database_for_config(config: object) -> object:
    """Initialize SQLite or PostgreSQL using AppConfig without importing Streamlit."""
    from harvestshield.db.connection import open_postgres_connection, open_sqlite_connection
    from harvestshield.db.postgres_schema import apply_postgres_migrations

    database_url = getattr(config, "database_url", None)
    if database_url:
        conn = open_postgres_connection(str(database_url))
        try:
            apply_postgres_migrations(conn)
        except Exception:
            conn.close()
            raise
        return conn

    db_path = getattr(config, "db_path", None)
    if db_path is None:
        raise ValueError("AppConfig must provide db_path when database_url is unset.")
    conn = open_sqlite_connection(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        migrate_database(conn.raw_connection)
        conn.commit()
    except Exception:
        conn.close()
        raise
    return conn
