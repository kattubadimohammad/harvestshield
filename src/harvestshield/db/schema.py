"""SQLite schema, ownership migrations, and connection helpers."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Sequence

_POSTGRES_MIGRATION_CACHE_LOCK = threading.Lock()
_INITIALIZED_POSTGRES_TARGETS: set[tuple[str, str]] = set()


def clear_postgres_migration_cache() -> None:
    """Clear the process-level PostgreSQL migration initialization cache."""
    with _POSTGRES_MIGRATION_CACHE_LOCK:
        _INITIALIZED_POSTGRES_TARGETS.clear()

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
    "batch_weather_associations",
    "organization_buyer_quotes",
    "organization_market_terms",
    "organization_facility_offers",
)

AUTH_TABLES: tuple[str, ...] = (
    "users",
    "user_sessions",
    "auth_events",
    "password_reset_tokens",
)

RBAC_TABLES: tuple[str, ...] = (
    "organizations",
    "organization_memberships",
)

AUTH_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    user_id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE CHECK (username = LOWER(username)),
    display_name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    is_admin INTEGER NOT NULL DEFAULT 0 CHECK (is_admin IN (0, 1)),
    failed_login_attempts INTEGER NOT NULL DEFAULT 0 CHECK (failed_login_attempts >= 0),
    locked_until TEXT NULL,
    deactivated_at TEXT NULL,
    last_login_at TEXT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS user_sessions (
    session_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    issued_at TEXT NOT NULL,
    last_active_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT NULL
);

CREATE INDEX IF NOT EXISTS idx_user_sessions_user_revoked
    ON user_sessions (user_id, revoked_at);

CREATE TABLE IF NOT EXISTS auth_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NULL REFERENCES users(user_id) ON DELETE SET NULL,
    username_attempted TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK (
        event_type IN (
            'login_success',
            'login_failed',
            'account_locked',
            'logout',
            'session_expired',
            'account_deactivated',
            'admin_bootstrapped',
            'password_reset_requested',
            'password_reset_completed',
            'role_assigned',
            'role_revoked',
            'authorization_denied'
        )
    ),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TRIGGER IF NOT EXISTS trg_auth_events_no_update
BEFORE UPDATE ON auth_events
BEGIN
    SELECT RAISE(ABORT, 'auth_events is append-only; UPDATE is not permitted');
END;

CREATE TRIGGER IF NOT EXISTS trg_auth_events_no_delete
BEFORE DELETE ON auth_events
BEGIN
    SELECT RAISE(ABORT, 'auth_events is append-only; DELETE is not permitted');
END;

CREATE INDEX IF NOT EXISTS idx_auth_events_user_created
    ON auth_events (user_id, created_at);

CREATE TABLE IF NOT EXISTS password_reset_tokens (
    reset_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    issued_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT NULL
);

CREATE INDEX IF NOT EXISTS idx_password_reset_user_expires
    ON password_reset_tokens (user_id, expires_at);
"""

RBAC_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS organizations (
    org_id TEXT PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE CHECK (slug = LOWER(slug)),
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS organization_memberships (
    membership_id TEXT PRIMARY KEY,
    organization_id TEXT NOT NULL REFERENCES organizations(org_id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (
        role IN ('org_admin', 'fpo_manager', 'operator', 'human_reviewer', 'viewer')
    ),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked')),
    granted_by_user_id TEXT NULL REFERENCES users(user_id) ON DELETE RESTRICT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (organization_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_org_memberships_user_status
    ON organization_memberships (user_id, status);

INSERT OR IGNORE INTO organizations (org_id, slug, name, status)
VALUES ('pilot-default', 'pilot-default', 'Default Pilot FPO', 'active');
"""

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
    organization_id TEXT NOT NULL REFERENCES organizations(org_id) ON DELETE RESTRICT,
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
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (organization_id, batch_id)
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
    organization_id TEXT NOT NULL REFERENCES organizations(org_id) ON DELETE RESTRICT,
    batch_id TEXT NOT NULL,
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
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (organization_id, batch_id, rec_id),
    FOREIGN KEY (organization_id, batch_id)
        REFERENCES harvest_batches(organization_id, batch_id) ON DELETE CASCADE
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
    organization_id TEXT NOT NULL REFERENCES organizations(org_id) ON DELETE RESTRICT,
    batch_id TEXT NOT NULL,
    chosen_rec_id INTEGER NULL REFERENCES dispatch_recommendations(rec_id) ON DELETE SET NULL,
    actual_market_id TEXT NOT NULL REFERENCES market_locations(market_id) ON DELETE RESTRICT,
    actual_sold_weight_kg REAL NOT NULL CHECK (actual_sold_weight_kg >= 0.0),
    actual_spoilage_kg REAL NOT NULL CHECK (actual_spoilage_kg >= 0.0),
    actual_sale_price_inr_per_kg REAL NOT NULL CHECK (actual_sale_price_inr_per_kg >= 0.0),
    actual_total_costs_inr REAL NOT NULL CHECK (actual_total_costs_inr >= 0.0),
    actual_net_return_inr REAL NOT NULL,
    farmer_notes TEXT NULL,
    recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (organization_id, batch_id),
    FOREIGN KEY (organization_id, batch_id)
        REFERENCES harvest_batches(organization_id, batch_id) ON DELETE CASCADE
);
"""


_HARVEST_BATCHES_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("harvest_timestamp", "TEXT NULL"),
    ("initial_weight_kg", "REAL NULL"),
    ("origin_label", "TEXT NULL"),
    ("origin_lat", "REAL NULL"),
    ("origin_lon", "REAL NULL"),
    ("effective_quality_factor", "REAL NULL"),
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
    ("created_by_user_id", "TEXT NULL REFERENCES users(user_id) ON DELETE RESTRICT"),
    ("ai_assessed_by_user_id", "TEXT NULL REFERENCES users(user_id) ON DELETE RESTRICT"),
    ("human_reviewer_user_id", "TEXT NULL REFERENCES users(user_id) ON DELETE RESTRICT"),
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


@dataclass(frozen=True)
class LegacyBatchOwnershipDecision:
    batch_id: str
    disposition: Literal["assigned", "quarantined"]
    evidence: str
    decided_by: str
    organization_id: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class LegacyDataClassificationDecision:
    source_table: str
    source_key: str
    source_component: str
    disposition: Literal["assigned", "shared", "quarantined"]
    evidence: str
    decided_by: str
    organization_id: str | None = None
    reason: str | None = None
    payload: dict[str, Any] | None = None


_OWNERSHIP_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS legacy_organization_ownership (
    source_table TEXT NOT NULL CHECK (
        source_table IN (
            'harvest_batches', 'dispatch_recommendations', 'actual_batch_outcomes',
            'weather_observations', 'mandi_prices', 'market_locations',
            'cold_storage_facilities'
        )
    ),
    source_key TEXT NOT NULL,
    source_component TEXT NOT NULL CHECK (LENGTH(TRIM(source_component)) > 0),
    disposition TEXT NOT NULL CHECK (
        disposition IN ('assigned', 'shared', 'quarantined')
    ),
    organization_id TEXT NULL REFERENCES organizations(org_id) ON DELETE RESTRICT,
    evidence TEXT NOT NULL CHECK (LENGTH(TRIM(evidence)) > 0),
    decided_by TEXT NOT NULL CHECK (LENGTH(TRIM(decided_by)) > 0),
    decided_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    PRIMARY KEY (source_table, source_key, source_component),
    CHECK (
        (disposition = 'assigned' AND organization_id IS NOT NULL)
        OR (disposition IN ('shared', 'quarantined') AND organization_id IS NULL)
    )
);

CREATE TABLE IF NOT EXISTS legacy_ownership_quarantine (
    source_table TEXT NOT NULL,
    source_key TEXT NOT NULL,
    source_component TEXT NOT NULL CHECK (LENGTH(TRIM(source_component)) > 0),
    payload_json TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (LENGTH(TRIM(reason)) > 0),
    evidence TEXT NULL,
    quarantined_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    resolved_by TEXT NULL,
    resolved_organization_id TEXT NULL REFERENCES organizations(org_id) ON DELETE RESTRICT,
    resolved_at TEXT NULL,
    resolution_evidence TEXT NULL,
    PRIMARY KEY (source_table, source_key, source_component),
    CHECK (
        (resolved_by IS NULL AND resolved_organization_id IS NULL
            AND resolved_at IS NULL AND resolution_evidence IS NULL)
        OR (resolved_by IS NOT NULL AND resolved_at IS NOT NULL
            AND resolution_evidence IS NOT NULL
            AND LENGTH(TRIM(resolution_evidence)) > 0)
    )
);
"""

# Effective-period overlap prevention belongs in a transactionally serialized terms service.
_OPERATIONAL_DATA_OWNERSHIP_SQLITE = (
    """
    CREATE TABLE IF NOT EXISTS batch_weather_associations (
        organization_id TEXT NOT NULL REFERENCES organizations(org_id) ON DELETE RESTRICT,
        batch_id TEXT NOT NULL,
        weather_id INTEGER NOT NULL REFERENCES weather_observations(weather_id) ON DELETE RESTRICT,
        associated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
        PRIMARY KEY (organization_id, batch_id, weather_id),
        FOREIGN KEY (organization_id, batch_id)
            REFERENCES harvest_batches(organization_id, batch_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS organization_buyer_quotes (
        quote_id TEXT NOT NULL PRIMARY KEY,
        organization_id TEXT NOT NULL REFERENCES organizations(org_id) ON DELETE RESTRICT,
        market_id TEXT NOT NULL REFERENCES market_locations(market_id) ON DELETE RESTRICT,
        crop_id TEXT NOT NULL REFERENCES crop_profiles(crop_id) ON DELETE RESTRICT,
        variety TEXT NOT NULL,
        grade TEXT NOT NULL,
        quoted_at TEXT NOT NULL,
        valid_until TEXT NOT NULL,
        min_price_inr_per_kg REAL NOT NULL CHECK (min_price_inr_per_kg >= 0),
        modal_price_inr_per_kg REAL NOT NULL CHECK (modal_price_inr_per_kg > 0),
        max_price_inr_per_kg REAL NOT NULL CHECK (max_price_inr_per_kg >= 0),
        price_unit_raw TEXT NOT NULL,
        counterparty_label TEXT NULL,
        source_reference TEXT NULL,
        created_by_user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE RESTRICT,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
        UNIQUE (organization_id, quote_id),
        CHECK (valid_until >= quoted_at),
        CHECK (
            min_price_inr_per_kg <= modal_price_inr_per_kg
            AND modal_price_inr_per_kg <= max_price_inr_per_kg
        )
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS organization_market_terms (
        term_id TEXT NOT NULL PRIMARY KEY,
        organization_id TEXT NOT NULL REFERENCES organizations(org_id) ON DELETE RESTRICT,
        market_id TEXT NOT NULL REFERENCES market_locations(market_id) ON DELETE RESTRICT,
        effective_from TEXT NOT NULL,
        effective_to TEXT NULL,
        commission_pct REAL NOT NULL CHECK (commission_pct >= 0 AND commission_pct <= 100),
        cess_pct REAL NOT NULL CHECK (cess_pct >= 0 AND cess_pct <= 100),
        other_charges_json TEXT NOT NULL DEFAULT '{}',
        provenance TEXT NOT NULL,
        created_by_user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE RESTRICT,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
        UNIQUE (organization_id, term_id),
        CHECK (effective_to IS NULL OR effective_to >= effective_from)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS organization_facility_offers (
        offer_id TEXT NOT NULL PRIMARY KEY,
        organization_id TEXT NOT NULL REFERENCES organizations(org_id) ON DELETE RESTRICT,
        facility_id TEXT NOT NULL REFERENCES cold_storage_facilities(facility_id) ON DELETE RESTRICT,
        available_capacity_kg REAL NOT NULL CHECK (available_capacity_kg >= 0),
        reserved_capacity_kg REAL NOT NULL CHECK (reserved_capacity_kg >= 0),
        operational_status TEXT NOT NULL CHECK (
            operational_status IN ('active', 'maintenance', 'inactive')
        ),
        daily_fee_inr_per_kg REAL NOT NULL CHECK (daily_fee_inr_per_kg >= 0),
        handling_fee_inr_per_kg REAL NOT NULL CHECK (handling_fee_inr_per_kg >= 0),
        capacity_confirmed_at TEXT NOT NULL,
        capacity_ttl_hours INTEGER NOT NULL CHECK (capacity_ttl_hours > 0),
        effective_from TEXT NOT NULL,
        effective_to TEXT NULL,
        terms_json TEXT NOT NULL DEFAULT '{}',
        provenance TEXT NOT NULL,
        created_by_user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE RESTRICT,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
        UNIQUE (organization_id, offer_id),
        CHECK (reserved_capacity_kg <= available_capacity_kg),
        CHECK (effective_to IS NULL OR effective_to >= effective_from)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_batch_weather_associations_weather
        ON batch_weather_associations (weather_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_org_buyer_quotes_market_crop_time
        ON organization_buyer_quotes (organization_id, market_id, crop_id, quoted_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_org_market_terms_effective
        ON organization_market_terms (organization_id, market_id, effective_from)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_org_facility_offers_effective
        ON organization_facility_offers (organization_id, facility_id, effective_from)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_batch_weather_public_observation_insert
    BEFORE INSERT ON batch_weather_associations
    WHEN NOT EXISTS (
        SELECT 1 FROM weather_observations
        WHERE weather_id = NEW.weather_id
          AND weather_source_mode IN ('api_observed_forecast', 'cached_api_snapshot')
    )
    BEGIN
        SELECT RAISE(ABORT, 'batch weather associations require a shared public observation');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_batch_weather_public_observation_update
    BEFORE UPDATE OF weather_id ON batch_weather_associations
    WHEN NOT EXISTS (
        SELECT 1 FROM weather_observations
        WHERE weather_id = NEW.weather_id
          AND weather_source_mode IN ('api_observed_forecast', 'cached_api_snapshot')
    )
    BEGIN
        SELECT RAISE(ABORT, 'batch weather associations require a shared public observation');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_weather_observations_no_legacy_batch_insert
    BEFORE INSERT ON weather_observations
    WHEN NEW.batch_id IS NOT NULL
    BEGIN
        SELECT RAISE(ABORT, 'weather batch links must use batch_weather_associations');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_weather_observations_no_legacy_batch_update
    BEFORE UPDATE OF batch_id ON weather_observations
    WHEN NEW.batch_id IS NOT NULL
    BEGIN
        SELECT RAISE(ABORT, 'weather batch links must use batch_weather_associations');
    END
    """,
)


def _sqlite_table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    return {
        str(row["name"])
        for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    }


def _sqlite_ownership_schema_complete(conn: sqlite3.Connection) -> bool:
    source_keys = {
        "harvest_batches": "CAST(t.batch_id AS TEXT)",
        "dispatch_recommendations": "CAST(t.rec_id AS TEXT)",
        "actual_batch_outcomes": "CAST(t.outcome_id AS TEXT)",
    }
    for table, source_key in source_keys.items():
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        if exists is None:
            return False
        organization_column = next(
            (
                row
                for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
                if row["name"] == "organization_id"
            ),
            None,
        )
        if organization_column is None:
            return False
        if organization_column["notnull"]:
            continue
        unquarantined = conn.execute(
            f"""
            SELECT 1
            FROM {table} t
            WHERE t.organization_id IS NULL
              AND NOT EXISTS (
                  SELECT 1 FROM legacy_organization_ownership l
                  WHERE l.source_table = ? AND l.source_key = {source_key}
                    AND l.source_component = 'record'
                    AND l.disposition = 'quarantined'
              )
            LIMIT 1
            """,
            (table,),
        ).fetchone()
        if unquarantined is not None:
            return False
    return True


def _rewrite_ownership_table_sql(
    create_sql: str,
    *,
    table_name: str,
    shadow_name: str,
    parent_batch_table: str,
    parent_recommendation_table: str,
    organization_not_null: bool,
) -> str:
    escaped_table_name = re.escape(table_name)
    statement = re.sub(
        rf'^(CREATE TABLE(?: IF NOT EXISTS)?\s+)(?:"{escaped_table_name}"|'
        rf"`{escaped_table_name}`|\[{escaped_table_name}\]|{escaped_table_name})(?=\s|\()",
        rf"\g<1>{shadow_name}",
        create_sql.strip(),
        count=1,
        flags=re.IGNORECASE,
    )
    if statement == create_sql.strip():
        raise RuntimeError(f"Unable to rebuild the {table_name} ownership schema safely.")

    statement = re.sub(
        r"batch_id\s+TEXT\s+NOT\s+NULL\s+REFERENCES\s+harvest_batches\(batch_id\)\s+ON\s+DELETE\s+CASCADE",
        "batch_id TEXT NOT NULL",
        statement,
        flags=re.IGNORECASE,
    )
    statement = re.sub(
        r"REFERENCES\s+harvest_batches\s*\(",
        f"REFERENCES {parent_batch_table} (",
        statement,
        flags=re.IGNORECASE,
    )
    if table_name == "actual_batch_outcomes":
        statement = re.sub(
            r"REFERENCES\s+dispatch_recommendations\s*\(",
            f"REFERENCES {parent_recommendation_table} (",
            statement,
            flags=re.IGNORECASE,
        )

    columns = _sqlite_create_table_columns(statement)
    if "organization_id" in columns:
        organization_nullability = "NOT NULL" if organization_not_null else "NULL"
        statement = re.sub(
            r"(organization_id\s+TEXT)\s+(?:NULL|NOT NULL)",
            rf"\1 {organization_nullability}",
            statement,
            count=1,
            flags=re.IGNORECASE,
        )
    else:
        nullability = "NOT NULL" if organization_not_null else "NULL"
        statement = _sqlite_insert_table_column(
            statement,
            f"organization_id TEXT {nullability} REFERENCES organizations(org_id) ON DELETE RESTRICT",
        )

    if table_name == "harvest_batches":
        if "UNIQUE (organization_id, batch_id)" not in statement:
            statement = _sqlite_insert_table_clause(
                statement, "UNIQUE (organization_id, batch_id)"
            )
    elif table_name in ("dispatch_recommendations", "actual_batch_outcomes"):
        if table_name == "dispatch_recommendations":
            unique_clause = "UNIQUE (organization_id, batch_id, rec_id)"
            if unique_clause not in statement:
                statement = _sqlite_insert_table_clause(statement, unique_clause)
        if "FOREIGN KEY (organization_id, batch_id)" not in statement:
            statement = _sqlite_insert_table_clause(
                statement,
                "FOREIGN KEY (organization_id, batch_id) "
                f"REFERENCES {parent_batch_table}(organization_id, batch_id) ON DELETE CASCADE",
            )
        if table_name == "actual_batch_outcomes":
            unique_clause = "UNIQUE (organization_id, batch_id)"
            if unique_clause not in statement:
                statement = _sqlite_insert_table_clause(statement, unique_clause)
    return statement


def _sqlite_create_table_columns(create_sql: str) -> set[str]:
    body = create_sql[create_sql.find("(") + 1 : create_sql.rfind(")")]
    return {
        match.group(1).strip('"`[]')
        for line in body.splitlines()
        if (match := re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s+", line))
    }


def _sqlite_insert_table_column(create_sql: str, column_clause: str) -> str:
    opening = create_sql.find("(")
    if opening < 0:
        raise RuntimeError("Unable to locate the start of a SQLite table definition.")
    first_column_start = create_sql.find("\n", opening) + 1
    first_column_end = create_sql.find("\n", first_column_start)
    if first_column_start <= 0 or first_column_end < 0:
        raise RuntimeError("Unable to locate the first SQLite table column.")
    return (
        create_sql[:first_column_end]
        + f"\n    {column_clause},"
        + create_sql[first_column_end:]
    )


def _sqlite_insert_table_clause(create_sql: str, clause: str) -> str:
    closing = create_sql.rfind(")")
    if closing < 0:
        raise RuntimeError("Unable to locate the end of a SQLite table definition.")
    before = create_sql[:closing].rstrip()
    separator = "" if before.endswith("(") else ","
    return f"{before}{separator}\n    {clause}\n{create_sql[closing:]}"


def _rebuild_ownership_tables_sqlite(
    conn: sqlite3.Connection, *, organization_not_null: bool
) -> None:
    tables = ("harvest_batches", "dispatch_recommendations", "actual_batch_outcomes")
    if conn.in_transaction:
        raise RuntimeError(
            "Organization ownership rebuild requires no active transaction."
        )
    if _sqlite_ownership_schema_complete(conn):
        ownership_not_null = [
            next(
                row
                for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
                if row["name"] == "organization_id"
            )["notnull"]
            for table in tables
        ]
        if (
            organization_not_null
            and all(ownership_not_null)
        ) or (
            not organization_not_null
            and not any(ownership_not_null)
        ):
            return

    existing_columns = {table: _sqlite_table_columns(conn, table) for table in tables}

    source_sql: dict[str, str] = {}
    source_indexes: list[tuple[str, str]] = []
    source_triggers: list[str] = []
    sequences: dict[str, int] = {}
    for table in tables:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        if row is None or not row["sql"]:
            raise RuntimeError(f"Missing SQLite table definition for {table}.")
        source_sql[table] = str(row["sql"])
    index_rows = conn.execute(
        """
        SELECT name, sql FROM sqlite_master
        WHERE type = 'index' AND tbl_name IN (?, ?, ?) AND sql IS NOT NULL
        """,
        tables,
    ).fetchall()
    source_indexes = [(str(row["name"]), str(row["sql"])) for row in index_rows]
    trigger_rows = conn.execute(
        """
        SELECT sql FROM sqlite_master
        WHERE type = 'trigger' AND tbl_name IN (?, ?, ?) AND sql IS NOT NULL
        """,
        tables,
    ).fetchall()
    source_triggers = [str(row["sql"]) for row in trigger_rows]
    try:
        for table in ("dispatch_recommendations", "actual_batch_outcomes"):
            row = conn.execute(
                "SELECT seq FROM sqlite_sequence WHERE name = ?", (table,)
            ).fetchone()
            if row is not None:
                sequences[table] = int(row["seq"])
    except sqlite3.OperationalError:
        pass

    shadows = {
        "harvest_batches": "harvest_batches_ownership_new",
        "dispatch_recommendations": "dispatch_recommendations_ownership_new",
        "actual_batch_outcomes": "actual_batch_outcomes_ownership_new",
    }
    foreign_keys_enabled = bool(conn.execute("PRAGMA foreign_keys").fetchone()[0])
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN")
        for table in tables:
            statement = _rewrite_ownership_table_sql(
                source_sql[table],
                table_name=table,
                shadow_name=shadows[table],
                parent_batch_table=shadows["harvest_batches"],
                parent_recommendation_table=shadows["dispatch_recommendations"],
                organization_not_null=organization_not_null,
            )
            conn.execute(statement)
            source_columns = sorted(existing_columns[table])
            target_columns = source_columns
            select_columns = source_columns
            if "organization_id" not in existing_columns[table]:
                target_columns = [*source_columns, "organization_id"]
                select_columns = [*source_columns, "NULL"]
            conn.execute(
                f"INSERT INTO {shadows[table]} ({', '.join(target_columns)}) "
                f"SELECT {', '.join(select_columns)} FROM {table}"
            )

        for table in ("actual_batch_outcomes", "dispatch_recommendations", "harvest_batches"):
            conn.execute(f"DROP TABLE {table}")
        for table in tables:
            conn.execute(f"ALTER TABLE {shadows[table]} RENAME TO {table}")

        for name, statement in source_indexes:
            if name in {
                "idx_harvest_batches_crop_created",
                "idx_rec_unique_scenario",
                "idx_rec_batch_rank",
            }:
                continue
            conn.execute(statement)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_harvest_batches_crop_created "
            "ON harvest_batches (organization_id, crop_id, created_at)"
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_rec_unique_scenario
            ON dispatch_recommendations (
                organization_id, run_id, batch_id, strategy_type, target_market_id,
                COALESCE(cold_facility_id, ''), hold_hours
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_rec_batch_rank "
            "ON dispatch_recommendations (organization_id, batch_id, rank_order)"
        )
        for statement in source_triggers:
            conn.execute(statement)
        for table, sequence in sequences.items():
            updated = conn.execute(
                "UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name = ?",
                (sequence, table),
            )
            if updated.rowcount == 0:
                conn.execute(
                    "INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)",
                    (table, sequence),
                )
        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        unhandled_violations = [
            row
            for row in violations
            if not (
                row["table"] == "weather_observations"
                and row["parent"] == "harvest_batches"
            )
        ]
        if unhandled_violations:
            raise sqlite3.IntegrityError(
                "Organization ownership migration produced foreign-key violations."
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute(
            "PRAGMA foreign_keys = ON" if foreign_keys_enabled else "PRAGMA foreign_keys = OFF"
        )


def _ensure_ownership_transition_triggers_sqlite(conn: sqlite3.Connection) -> None:
    source_keys = {
        "harvest_batches": "CAST(NEW.batch_id AS TEXT)",
        "dispatch_recommendations": "CAST(NEW.rec_id AS TEXT)",
        "actual_batch_outcomes": "CAST(NEW.outcome_id AS TEXT)",
    }
    for table, source_key in source_keys.items():
        for operation in ("INSERT", "UPDATE"):
            trigger_name = f"trg_{table}_organization_required_{operation.lower()}"
            conn.execute(f"DROP TRIGGER IF EXISTS {trigger_name}")
            conn.execute(
                f"""
                CREATE TRIGGER {trigger_name}
                BEFORE {operation} ON {table}
                WHEN NEW.organization_id IS NULL AND NOT EXISTS (
                    SELECT 1 FROM legacy_organization_ownership
                    WHERE source_table = '{table}' AND source_key = {source_key}
                      AND source_component = 'record'
                      AND disposition = 'quarantined'
                )
                BEGIN
                    SELECT RAISE(ABORT, 'organization ownership or explicit quarantine is required');
                END
                """
            )

    for operation in ("INSERT", "UPDATE"):
        trigger_name = f"trg_outcome_recommendation_owner_{operation.lower()}"
        conn.execute(f"DROP TRIGGER IF EXISTS {trigger_name}")
        conn.execute(
            f"""
            CREATE TRIGGER {trigger_name}
            BEFORE {operation} ON actual_batch_outcomes
            WHEN NEW.organization_id IS NOT NULL
              AND NEW.chosen_rec_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM dispatch_recommendations
                WHERE rec_id = NEW.chosen_rec_id
                  AND organization_id = NEW.organization_id
                  AND batch_id = NEW.batch_id
            )
            BEGIN
                SELECT RAISE(ABORT, 'outcome recommendation must match organization and batch');
            END
            """
        )

    conn.execute("DROP TRIGGER IF EXISTS trg_recommendation_owner_update")
    conn.execute(
        """
        CREATE TRIGGER trg_recommendation_owner_update
        BEFORE UPDATE OF rec_id, organization_id, batch_id ON dispatch_recommendations
        WHEN EXISTS (
            SELECT 1 FROM actual_batch_outcomes
            WHERE chosen_rec_id = OLD.rec_id
              AND (organization_id != NEW.organization_id OR batch_id != NEW.batch_id)
        )
        BEGIN
            SELECT RAISE(ABORT, 'recommendation ownership cannot diverge from its outcome');
        END
        """
    )


def _ensure_ownership_indexes_sqlite(conn: sqlite3.Connection) -> bool:
    indexes = {
        str(row["name"]): str(row["sql"] or "")
        for row in conn.execute(
            """
            SELECT name, sql FROM sqlite_master
            WHERE type = 'index'
              AND name IN (
                  'idx_harvest_batches_crop_created',
                  'idx_rec_unique_scenario',
                  'idx_rec_batch_rank'
              )
            """
        ).fetchall()
    }
    definitions = {
        "idx_harvest_batches_crop_created": (
            "CREATE INDEX idx_harvest_batches_crop_created "
            "ON harvest_batches (organization_id, crop_id, created_at)"
        ),
        "idx_rec_unique_scenario": """
            CREATE UNIQUE INDEX idx_rec_unique_scenario
            ON dispatch_recommendations (
                organization_id, run_id, batch_id, strategy_type, target_market_id,
                COALESCE(cold_facility_id, ''), hold_hours
            )
        """,
        "idx_rec_batch_rank": (
            "CREATE INDEX idx_rec_batch_rank "
            "ON dispatch_recommendations (organization_id, batch_id, rank_order)"
        ),
    }
    changed = False
    for name, definition in definitions.items():
        if "organization_id" in indexes.get(name, "").lower():
            continue
        conn.execute(f"DROP INDEX IF EXISTS {name}")
        conn.execute(definition)
        changed = True
    return changed


def _ensure_ownership_migration_tables_sqlite(conn: sqlite3.Connection) -> None:
    conn.executescript(_OWNERSHIP_TABLES_SQL)


def _upgrade_legacy_classification_tables_sqlite(conn: sqlite3.Connection) -> bool:
    changed = False
    ownership_columns = _sqlite_table_columns(conn, "legacy_organization_ownership")
    ownership_info = conn.execute(
        "PRAGMA table_info(legacy_organization_ownership)"
    ).fetchall()
    ownership_primary_key = tuple(
        str(row["name"])
        for row in sorted(ownership_info, key=lambda row: int(row["pk"]))
        if int(row["pk"])
    )
    ownership_sql_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' "
        "AND name = 'legacy_organization_ownership'"
    ).fetchone()
    ownership_sql = str(ownership_sql_row["sql"] or "") if ownership_sql_row else ""
    if (
        "source_component" not in ownership_columns
        or ownership_primary_key != ("source_table", "source_key", "source_component")
        or "'shared'" not in ownership_sql
        or "'mandi_prices'" not in ownership_sql
    ):
        for table in ("harvest_batches", "dispatch_recommendations", "actual_batch_outcomes"):
            conn.execute(f"DROP TRIGGER IF EXISTS trg_{table}_organization_required_insert")
            conn.execute(f"DROP TRIGGER IF EXISTS trg_{table}_organization_required_update")
        conn.execute("""
            CREATE TABLE legacy_organization_ownership_new (
                source_table TEXT NOT NULL CHECK (
                    source_table IN (
                        'harvest_batches', 'dispatch_recommendations',
                        'actual_batch_outcomes', 'weather_observations',
                        'mandi_prices', 'market_locations', 'cold_storage_facilities'
                    )
                ),
                source_key TEXT NOT NULL,
                source_component TEXT NOT NULL CHECK (LENGTH(TRIM(source_component)) > 0),
                disposition TEXT NOT NULL CHECK (
                    disposition IN ('assigned', 'shared', 'quarantined')
                ),
                organization_id TEXT NULL REFERENCES organizations(org_id) ON DELETE RESTRICT,
                evidence TEXT NOT NULL CHECK (LENGTH(TRIM(evidence)) > 0),
                decided_by TEXT NOT NULL CHECK (LENGTH(TRIM(decided_by)) > 0),
                decided_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                PRIMARY KEY (source_table, source_key, source_component),
                CHECK (
                    (disposition = 'assigned' AND organization_id IS NOT NULL)
                    OR (disposition IN ('shared', 'quarantined') AND organization_id IS NULL)
                )
            )
        """)
        if ownership_columns:
            if "source_component" in ownership_columns:
                conn.execute("""
                    INSERT INTO legacy_organization_ownership_new (
                        source_table, source_key, source_component, disposition,
                        organization_id, evidence, decided_by, decided_at
                    )
                    SELECT source_table, source_key, source_component, disposition,
                           organization_id, evidence, decided_by, decided_at
                    FROM legacy_organization_ownership
                """)
            else:
                conn.execute("""
                    INSERT INTO legacy_organization_ownership_new (
                        source_table, source_key, source_component, disposition,
                        organization_id, evidence, decided_by, decided_at
                    )
                    SELECT source_table, source_key, 'record', disposition,
                           organization_id, evidence, decided_by, decided_at
                    FROM legacy_organization_ownership
                """)
            conn.execute("DROP TABLE legacy_organization_ownership")
        conn.execute(
            "ALTER TABLE legacy_organization_ownership_new "
            "RENAME TO legacy_organization_ownership"
        )
        changed = True

    quarantine_columns = _sqlite_table_columns(conn, "legacy_ownership_quarantine")
    quarantine_info = conn.execute(
        "PRAGMA table_info(legacy_ownership_quarantine)"
    ).fetchall()
    quarantine_primary_key = tuple(
        str(row["name"])
        for row in sorted(quarantine_info, key=lambda row: int(row["pk"]))
        if int(row["pk"])
    )
    if (
        not {
            "source_component",
            "evidence",
            "resolved_by",
            "resolved_organization_id",
            "resolved_at",
            "resolution_evidence",
        }.issubset(quarantine_columns)
        or quarantine_primary_key != ("source_table", "source_key", "source_component")
    ):
        current_ownership_columns = _sqlite_table_columns(
            conn, "legacy_organization_ownership"
        )
        conn.execute("""
            CREATE TABLE legacy_ownership_quarantine_new (
                source_table TEXT NOT NULL,
                source_key TEXT NOT NULL,
                source_component TEXT NOT NULL CHECK (LENGTH(TRIM(source_component)) > 0),
                payload_json TEXT NOT NULL,
                reason TEXT NOT NULL CHECK (LENGTH(TRIM(reason)) > 0),
                evidence TEXT NULL,
                quarantined_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                resolved_by TEXT NULL,
                resolved_organization_id TEXT NULL REFERENCES organizations(org_id) ON DELETE RESTRICT,
                resolved_at TEXT NULL,
                resolution_evidence TEXT NULL,
                PRIMARY KEY (source_table, source_key, source_component),
                CHECK (
                    (resolved_by IS NULL AND resolved_organization_id IS NULL
                        AND resolved_at IS NULL AND resolution_evidence IS NULL)
                    OR (resolved_by IS NOT NULL AND resolved_at IS NOT NULL
                        AND resolution_evidence IS NOT NULL
                        AND LENGTH(TRIM(resolution_evidence)) > 0)
                )
            )
        """)
        if quarantine_columns:
            if "source_component" in quarantine_columns:
                evidence_expr = (
                    "(SELECT evidence FROM legacy_organization_ownership l "
                    "WHERE l.source_table = q.source_table AND l.source_key = q.source_key "
                    "AND l.source_component = q.source_component)"
                    if "evidence" in current_ownership_columns
                    and "source_component" in current_ownership_columns
                    else "q.evidence"
                    if "evidence" in quarantine_columns
                    else "NULL"
                )
                conn.execute(f"""
                    INSERT INTO legacy_ownership_quarantine_new (
                        source_table, source_key, source_component, payload_json,
                        reason, evidence, quarantined_at
                    )
                    SELECT q.source_table, q.source_key, q.source_component, q.payload_json,
                           q.reason, {evidence_expr}, q.quarantined_at
                    FROM legacy_ownership_quarantine q
                """)
            else:
                evidence_expr = (
                    "(SELECT evidence FROM legacy_organization_ownership l "
                    "WHERE l.source_table = q.source_table AND l.source_key = q.source_key "
                    "AND l.source_component = 'record')"
                    if "evidence" in current_ownership_columns
                    and "source_component" in current_ownership_columns
                    else "q.evidence"
                    if "evidence" in quarantine_columns
                    else "NULL"
                )
                conn.execute(f"""
                    INSERT INTO legacy_ownership_quarantine_new (
                        source_table, source_key, source_component, payload_json,
                        reason, evidence, quarantined_at
                    )
                    SELECT q.source_table, q.source_key, 'record', q.payload_json,
                           q.reason, {evidence_expr}, q.quarantined_at
                    FROM legacy_ownership_quarantine q
                """)
            conn.execute("DROP TABLE legacy_ownership_quarantine")
        conn.execute(
            "ALTER TABLE legacy_ownership_quarantine_new "
            "RENAME TO legacy_ownership_quarantine"
        )
        changed = True
    if changed:
        _ensure_ownership_transition_triggers_sqlite(conn)
    return changed


_LEGACY_CLASSIFIABLE_TABLES = frozenset(
    {
        "harvest_batches",
        "dispatch_recommendations",
        "actual_batch_outcomes",
        "weather_observations",
        "mandi_prices",
        "market_locations",
        "cold_storage_facilities",
    }
)


def _persist_legacy_data_classification(
    conn: Any, decision: LegacyDataClassificationDecision
) -> bool:
    if (
        decision.source_table not in _LEGACY_CLASSIFIABLE_TABLES
        or not decision.source_key.strip()
        or not decision.source_component.strip()
        or not decision.evidence.strip()
        or not decision.decided_by.strip()
    ):
        raise ValueError("Legacy classifications require a supported source and evidence.")
    if decision.disposition == "assigned":
        if not decision.organization_id or decision.reason is not None:
            raise ValueError("Assigned legacy records require an organization and no quarantine reason.")
        if _ownership_execute(
            conn,
            "SELECT 1 FROM organizations WHERE org_id = ?",
            (decision.organization_id,),
        ).fetchone() is None:
            raise ValueError("Legacy classification references an unknown organization.")
    elif decision.disposition == "shared":
        if decision.organization_id is not None or decision.reason is not None:
            raise ValueError("Shared legacy records cannot have an organization or quarantine reason.")
    elif decision.disposition == "quarantined":
        if (
            decision.organization_id is not None
            or not (decision.reason or "").strip()
            or decision.payload is None
        ):
            raise ValueError("Quarantined legacy records require a reason and preserved payload.")
    else:
        raise ValueError("Unsupported legacy data classification.")

    prior = _ownership_execute(
        conn,
        """
        SELECT disposition, organization_id, evidence, decided_by
        FROM legacy_organization_ownership
        WHERE source_table = ? AND source_key = ? AND source_component = ?
        """,
        (decision.source_table, decision.source_key, decision.source_component),
    ).fetchone()
    payload_json = (
        json.dumps(decision.payload, sort_keys=True, default=str)
        if decision.payload is not None
        else None
    )
    if prior is not None:
        same = (
            prior["disposition"] == decision.disposition
            and prior["organization_id"] == decision.organization_id
            and prior["evidence"] == decision.evidence
            and prior["decided_by"] == decision.decided_by
        )
        if same and decision.disposition == "quarantined":
            quarantine = _ownership_execute(
                conn,
                """
                SELECT reason, payload_json, evidence FROM legacy_ownership_quarantine
                WHERE source_table = ? AND source_key = ? AND source_component = ?
                """,
                (decision.source_table, decision.source_key, decision.source_component),
            ).fetchone()
            same = quarantine is not None and (
                quarantine["reason"] == decision.reason
                and quarantine["payload_json"] == payload_json
                and quarantine["evidence"] == decision.evidence
            )
            if not same and quarantine is None:
                _ownership_execute(
                    conn,
                    """
                    INSERT INTO legacy_ownership_quarantine (
                        source_table, source_key, source_component, payload_json,
                        reason, evidence
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        decision.source_table,
                        decision.source_key,
                        decision.source_component,
                        payload_json,
                        decision.reason,
                        decision.evidence,
                    ),
                )
                return True
        if same:
            return False
        if prior["disposition"] == "quarantined" and decision.disposition in {
            "assigned",
            "shared",
        }:
            from datetime import datetime, timezone

            resolved_at = (
                datetime.now(timezone.utc)
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z")
            )
            updated = _ownership_execute(
                conn,
                """
                UPDATE legacy_organization_ownership
                SET disposition = ?, organization_id = ?, evidence = ?, decided_by = ?,
                    decided_at = ?
                WHERE source_table = ? AND source_key = ? AND source_component = ?
                """,
                (
                    decision.disposition,
                    decision.organization_id,
                    decision.evidence,
                    decision.decided_by,
                    resolved_at,
                    decision.source_table,
                    decision.source_key,
                    decision.source_component,
                ),
            )
            resolved = _ownership_execute(
                conn,
                """
                UPDATE legacy_ownership_quarantine
                SET resolved_by = ?, resolved_organization_id = ?, resolved_at = ?,
                    resolution_evidence = ?
                WHERE source_table = ? AND source_key = ? AND source_component = ?
                """,
                (
                    decision.decided_by,
                    decision.organization_id,
                    resolved_at,
                    decision.evidence,
                    decision.source_table,
                    decision.source_key,
                    decision.source_component,
                ),
            )
            if updated.rowcount != 1 or resolved.rowcount != 1:
                raise ValueError("Quarantined legacy record is missing classification metadata.")
            return True
        raise ValueError("A conflicting legacy data classification already exists.")

    _ownership_execute(
        conn,
        """
        INSERT INTO legacy_organization_ownership (
            source_table, source_key, source_component, disposition,
            organization_id, evidence, decided_by
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            decision.source_table,
            decision.source_key,
            decision.source_component,
            decision.disposition,
            decision.organization_id,
            decision.evidence,
            decision.decided_by,
        ),
    )
    if decision.disposition == "quarantined":
        _ownership_execute(
            conn,
            """
            INSERT INTO legacy_ownership_quarantine (
                source_table, source_key, source_component, payload_json, reason, evidence
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                decision.source_table,
                decision.source_key,
                decision.source_component,
                payload_json,
                decision.reason,
                decision.evidence,
            ),
        )
    return True


def record_legacy_data_classification(
    conn: Any, decision: LegacyDataClassificationDecision
) -> None:
    """Record or resolve a non-destructive legacy data classification."""
    with conn:
        _persist_legacy_data_classification(conn, decision)


def _classify_legacy_operational_data_sqlite(conn: sqlite3.Connection) -> bool:
    changed = False
    actor = "migration:0005_operational_data_ownership"

    def apply(decision: LegacyDataClassificationDecision) -> None:
        nonlocal changed
        changed = _persist_legacy_data_classification(conn, decision) or changed

    for row in conn.execute("SELECT * FROM weather_observations").fetchall():
        payload = dict(row)
        weather_id = str(row["weather_id"])
        mode = str(row["weather_source_mode"])
        batch_id = row["batch_id"]
        if mode in {"api_observed_forecast", "cached_api_snapshot"}:
            apply(LegacyDataClassificationDecision(
                source_table="weather_observations",
                source_key=weather_id,
                source_component="observation",
                disposition="shared",
                evidence=f"Public weather cache source mode is {mode}.",
                decided_by=actor,
            ))
            if batch_id is None:
                continue
            batch = conn.execute(
                "SELECT organization_id FROM harvest_batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            if batch is not None and batch["organization_id"] is not None:
                apply(LegacyDataClassificationDecision(
                    source_table="weather_observations",
                    source_key=weather_id,
                    source_component="batch_association",
                    disposition="assigned",
                    organization_id=str(batch["organization_id"]),
                    evidence=(
                        "Legacy batch_id references a persisted batch organization; "
                        "fetched_at is the only available association timestamp."
                    ),
                    decided_by=actor,
                ))
                inserted = conn.execute(
                    """
                    INSERT INTO batch_weather_associations (
                        organization_id, batch_id, weather_id, associated_at
                    ) VALUES (?, ?, ?, ?)
                    ON CONFLICT (organization_id, batch_id, weather_id) DO NOTHING
                    """,
                    (
                        batch["organization_id"],
                        batch_id,
                        row["weather_id"],
                        row["fetched_at"],
                    ),
                )
                changed = inserted.rowcount > 0 or changed
            else:
                reason = (
                    "Legacy batch reference is dangling or its persisted organization "
                    "cannot be established."
                )
                apply(LegacyDataClassificationDecision(
                    source_table="weather_observations",
                    source_key=weather_id,
                    source_component="batch_association",
                    disposition="quarantined",
                    evidence=reason,
                    decided_by=actor,
                    reason=reason,
                    payload=payload,
                ))
        else:
            reason = (
                "Persisted weather assumptions are transient-only and cannot be promoted "
                "to the shared public cache."
                if mode == "user_override_assumption"
                else f"Unrecognized legacy weather source mode: {mode}."
            )
            apply(LegacyDataClassificationDecision(
                source_table="weather_observations",
                source_key=weather_id,
                source_component="override" if mode == "user_override_assumption" else "observation",
                disposition="quarantined",
                evidence=reason,
                decided_by=actor,
                reason=reason,
                payload=payload,
            ))
            if batch_id is not None:
                association_reason = (
                    "Legacy batch reference from a transient or unrecognized weather "
                    "observation is quarantined and cannot become a shared association."
                )
                apply(LegacyDataClassificationDecision(
                    source_table="weather_observations",
                    source_key=weather_id,
                    source_component="batch_association",
                    disposition="quarantined",
                    evidence=association_reason,
                    decided_by=actor,
                    reason=association_reason,
                    payload=payload,
                ))

    for row in conn.execute("SELECT * FROM mandi_prices").fetchall():
        payload = dict(row)
        price_id = str(row["price_id"])
        if row["source_type"] in {"observed_agmarknet_api", "observed_agmarknet_csv"}:
            apply(LegacyDataClassificationDecision(
                source_table="mandi_prices",
                source_key=price_id,
                source_component="public_observation",
                disposition="shared",
                evidence=f"Existing source_type is {row['source_type']}.",
                decided_by=actor,
            ))
        else:
            reason = "Buyer quote has no trustworthy persisted organization owner."
            apply(LegacyDataClassificationDecision(
                source_table="mandi_prices",
                source_key=price_id,
                source_component="buyer_quote",
                disposition="quarantined",
                evidence=reason,
                decided_by=actor,
                reason=reason,
                payload=payload,
            ))

    for row in conn.execute("SELECT * FROM market_locations").fetchall():
        payload = dict(row)
        market_id = str(row["market_id"])
        apply(LegacyDataClassificationDecision(
            source_table="market_locations",
            source_key=market_id,
            source_component="catalogue",
            disposition="shared",
            evidence="Market identity and geography remain shared catalogue data.",
            decided_by=actor,
        ))
        reason = "Legacy commission and cess have no verified public or organization provenance."
        terms_payload = {
            "market_id": market_id,
            "default_commission_pct": row["default_commission_pct"],
            "default_cess_pct": row["default_cess_pct"],
        }
        apply(LegacyDataClassificationDecision(
            source_table="market_locations",
            source_key=market_id,
            source_component="commercial_terms",
            disposition="quarantined",
            evidence=reason,
            decided_by=actor,
            reason=reason,
            payload=terms_payload,
        ))

    for row in conn.execute("SELECT * FROM cold_storage_facilities").fetchall():
        reason = (
            "Legacy facility record has no trustworthy organization ownership or verified "
            "public provenance for capacity and commercial terms."
        )
        apply(LegacyDataClassificationDecision(
            source_table="cold_storage_facilities",
            source_key=str(row["facility_id"]),
            source_component="record",
            disposition="quarantined",
            evidence=reason,
            decided_by=actor,
            reason=reason,
            payload=dict(row),
        ))
    return changed


def _migrate_operational_data_ownership_sqlite(conn: sqlite3.Connection) -> bool:
    table_names = {
        str(row["name"])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    new_tables = {
        "batch_weather_associations",
        "organization_buyer_quotes",
        "organization_market_terms",
        "organization_facility_offers",
    }
    classify_legacy_rows = not new_tables.issubset(table_names)
    changed = classify_legacy_rows
    outer_transaction = conn.in_transaction
    savepoint = "operational_data_ownership_migration"
    conn.execute(f"SAVEPOINT {savepoint}" if outer_transaction else "BEGIN")
    try:
        changed = _upgrade_legacy_classification_tables_sqlite(conn) or changed
        for statement in _OPERATIONAL_DATA_OWNERSHIP_SQLITE:
            conn.execute(statement)
        if classify_legacy_rows:
            changed = _classify_legacy_operational_data_sqlite(conn) or changed
        cleared_legacy_batch_links = conn.execute(
            "UPDATE weather_observations SET batch_id = NULL WHERE batch_id IS NOT NULL"
        ).rowcount
        changed = cleared_legacy_batch_links > 0 or changed
        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        unquarantined_weather_references = [
            row
            for row in violations
            if row["table"] == "weather_observations"
            and row["parent"] == "harvest_batches"
            and conn.execute(
                """
                SELECT 1 FROM legacy_organization_ownership
                WHERE source_table = 'weather_observations'
                  AND source_key = ? AND source_component = 'batch_association'
                  AND disposition = 'quarantined'
                """,
                (str(row["rowid"]),),
            ).fetchone()
            is None
        ]
        unhandled_violations = [
            row
            for row in violations
            if (row["table"], row["parent"])
            != ("weather_observations", "harvest_batches")
        ]
        if unhandled_violations or unquarantined_weather_references:
            raise sqlite3.IntegrityError(
                "Operational data ownership migration produced foreign-key violations."
            )
        if outer_transaction:
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        else:
            conn.commit()
    except Exception:
        if outer_transaction:
            conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        else:
            conn.rollback()
        raise
    return changed


def _migrate_organization_ownership_sqlite(conn: sqlite3.Connection) -> bool:
    migration_tables_before = {
        str(row["name"])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name IN ('legacy_organization_ownership', 'legacy_ownership_quarantine')"
        ).fetchall()
    }
    _ensure_ownership_migration_tables_sqlite(conn)
    if not _sqlite_ownership_schema_complete(conn):
        _rebuild_ownership_tables_sqlite(conn, organization_not_null=False)
        changed = True
    else:
        changed = False
    if len(migration_tables_before) != 2:
        changed = True
    if _ensure_ownership_indexes_sqlite(conn):
        changed = True
    _ensure_ownership_transition_triggers_sqlite(conn)
    return changed


def _ownership_execute(conn: Any, sql: str, params: Sequence[object] = ()) -> Any:
    from harvestshield.db.connection import execute_backend_sql

    return execute_backend_sql(
        conn,
        sqlite_sql=sql,
        postgres_sql=re.sub(r"\?", "%s", sql),
        params=params,
    )


def _record_legacy_ownership_decision(
    conn: Any,
    *,
    source_table: str,
    source_key: str,
    disposition: str,
    organization_id: str | None,
    evidence: str,
    decided_by: str,
) -> None:
    prior = _ownership_execute(
        conn,
        """
        SELECT disposition, organization_id, evidence, decided_by
        FROM legacy_organization_ownership
        WHERE source_table = ? AND source_key = ? AND source_component = 'record'
        """,
        (source_table, source_key),
    ).fetchone()
    if prior is not None:
        if (
            prior["disposition"] != disposition
            or prior["organization_id"] != organization_id
            or prior["evidence"] != evidence
            or prior["decided_by"] != decided_by
        ):
            if not (
                prior["disposition"] == "quarantined"
                and disposition == "assigned"
                and organization_id is not None
            ):
                raise ValueError("A conflicting legacy ownership decision already exists.")
            from datetime import datetime, timezone

            resolved_at = (
                datetime.now(timezone.utc)
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z")
            )
            updated = _ownership_execute(
                conn,
                """
                UPDATE legacy_organization_ownership
                SET disposition = 'assigned', organization_id = ?, evidence = ?,
                    decided_by = ?, decided_at = ?
                WHERE source_table = ? AND source_key = ? AND source_component = 'record'
                  AND disposition = 'quarantined'
                """,
                (
                    organization_id,
                    evidence,
                    decided_by,
                    resolved_at,
                    source_table,
                    source_key,
                ),
            )
            resolved = _ownership_execute(
                conn,
                """
                UPDATE legacy_ownership_quarantine
                SET resolved_by = ?, resolved_organization_id = ?, resolved_at = ?,
                    resolution_evidence = ?
                WHERE source_table = ? AND source_key = ? AND source_component = 'record'
                """,
                (
                    decided_by,
                    organization_id,
                    resolved_at,
                    evidence,
                    source_table,
                    source_key,
                ),
            )
            if updated.rowcount != 1 or resolved.rowcount != 1:
                raise ValueError("Quarantined legacy record is missing classification metadata.")
        return
    _ownership_execute(
        conn,
        """
        INSERT INTO legacy_organization_ownership
            (source_table, source_key, source_component, disposition,
             organization_id, evidence, decided_by)
        VALUES (?, ?, 'record', ?, ?, ?, ?)
        """,
        (source_table, source_key, disposition, organization_id, evidence, decided_by),
    )


def apply_legacy_batch_ownership_decisions(
    conn: Any, decisions: Sequence[LegacyBatchOwnershipDecision]
) -> int:
    """Apply explicit, evidence-backed ownership decisions on SQLite or PostgreSQL."""
    applied = 0
    with conn:
        for decision in decisions:
            if not decision.evidence.strip() or not decision.decided_by.strip():
                raise ValueError("Legacy ownership decisions require evidence and an adjudicator.")
            if decision.disposition == "assigned":
                if not decision.organization_id or decision.reason is not None:
                    raise ValueError("Assigned legacy records require an organization and no quarantine reason.")
                org = _ownership_execute(
                    conn,
                    "SELECT 1 FROM organizations WHERE org_id = ?",
                    (decision.organization_id,),
                ).fetchone()
                if org is None:
                    raise ValueError("Legacy ownership references an unknown organization.")
            elif decision.disposition == "quarantined":
                if decision.organization_id is not None or not (decision.reason or "").strip():
                    raise ValueError("Quarantined legacy records require a reason and no organization.")
            else:
                raise ValueError("Unsupported legacy ownership disposition.")

            prior = _ownership_execute(
                conn,
                """
                SELECT disposition, organization_id, evidence, decided_by
                FROM legacy_organization_ownership
                WHERE source_table = 'harvest_batches' AND source_key = ?
                """,
                (decision.batch_id,),
            ).fetchone()
            if prior is not None:
                same_decision = (
                    prior["disposition"] == decision.disposition
                    and prior["organization_id"] == decision.organization_id
                    and prior["evidence"] == decision.evidence
                    and prior["decided_by"] == decision.decided_by
                )
                if same_decision:
                    applied += 1
                    continue
                if not (
                    prior["disposition"] == "quarantined"
                    and decision.disposition == "assigned"
                ):
                    raise ValueError("A conflicting legacy ownership decision already exists.")

            batch = _ownership_execute(
                conn,
                "SELECT * FROM harvest_batches WHERE batch_id = ?",
                (decision.batch_id,),
            ).fetchone()
            if batch is None:
                raise ValueError(f"Legacy batch {decision.batch_id!r} does not exist.")
            recommendations = _ownership_execute(
                conn,
                "SELECT * FROM dispatch_recommendations WHERE batch_id = ?",
                (decision.batch_id,),
            ).fetchall()
            outcomes = _ownership_execute(
                conn,
                "SELECT * FROM actual_batch_outcomes WHERE batch_id = ?",
                (decision.batch_id,),
            ).fetchall()
            weather = _ownership_execute(
                conn,
                "SELECT * FROM weather_observations WHERE batch_id = ?",
                (decision.batch_id,),
            ).fetchall()

            if decision.disposition == "assigned":
                existing_org = batch["organization_id"]
                if existing_org not in (None, decision.organization_id):
                    raise ValueError("Legacy batch already belongs to a different organization.")
                if any(
                    row["organization_id"] not in (None, decision.organization_id)
                    for row in (*recommendations, *outcomes)
                ):
                    raise ValueError("A legacy child record already belongs to a different organization.")
                _ownership_execute(
                    conn,
                    "UPDATE harvest_batches SET organization_id = ? WHERE batch_id = ?",
                    (decision.organization_id, decision.batch_id),
                )
                _ownership_execute(
                    conn,
                    "UPDATE dispatch_recommendations SET organization_id = ? WHERE batch_id = ?",
                    (decision.organization_id, decision.batch_id),
                )
                _ownership_execute(
                    conn,
                    "UPDATE actual_batch_outcomes SET organization_id = ? WHERE batch_id = ?",
                    (decision.organization_id, decision.batch_id),
                )
                disposition = "assigned"
            else:
                if batch["organization_id"] is not None:
                    raise ValueError("An owned batch cannot be moved into legacy quarantine.")
                reason = (decision.reason or "").strip()
                all_rows = [
                    ("harvest_batches", batch),
                    *(("dispatch_recommendations", row) for row in recommendations),
                    *(("actual_batch_outcomes", row) for row in outcomes),
                    *(("weather_observations", row) for row in weather),
                ]
                for source_table, row in all_rows:
                    source_key = str(
                        row["batch_id"]
                        if source_table == "harvest_batches"
                        else row["rec_id"]
                        if source_table == "dispatch_recommendations"
                        else row["outcome_id"]
                        if source_table == "actual_batch_outcomes"
                        else row["weather_id"]
                    )
                    payload = json.dumps(dict(row), sort_keys=True, default=str)
                    _ownership_execute(
                        conn,
                        """
                        INSERT INTO legacy_ownership_quarantine
                            (source_table, source_key, source_component, payload_json,
                             reason, evidence)
                        VALUES (?, ?, 'record', ?, ?, ?)
                        ON CONFLICT (source_table, source_key, source_component) DO NOTHING
                        """,
                        (source_table, source_key, payload, reason, decision.evidence),
                    )
                    _record_legacy_ownership_decision(
                        conn,
                        source_table=source_table,
                        source_key=source_key,
                        disposition="quarantined",
                        organization_id=None,
                        evidence=decision.evidence,
                        decided_by=decision.decided_by,
                    )
                disposition = "quarantined"

            if disposition == "assigned":
                owned_rows = [
                    ("harvest_batches", decision.batch_id),
                    *(("dispatch_recommendations", str(row["rec_id"])) for row in recommendations),
                    *(("actual_batch_outcomes", str(row["outcome_id"])) for row in outcomes),
                ]
                for source_table, source_key in owned_rows:
                    _record_legacy_ownership_decision(
                        conn,
                        source_table=source_table,
                        source_key=source_key,
                        disposition="assigned",
                        organization_id=decision.organization_id,
                        evidence=decision.evidence,
                        decided_by=decision.decided_by,
                    )
            applied += 1
    return applied


def finalize_organization_ownership_sqlite(conn: sqlite3.Connection) -> None:
    """Require ownership for active rows while retaining explicitly quarantined sources."""
    source_keys = {
        "harvest_batches": "CAST(t.batch_id AS TEXT)",
        "dispatch_recommendations": "CAST(t.rec_id AS TEXT)",
        "actual_batch_outcomes": "CAST(t.outcome_id AS TEXT)",
    }
    has_quarantined_rows = False
    for table, source_key in source_keys.items():
        count = int(
            conn.execute(
                f"""
                SELECT COUNT(*)
                FROM {table} t
                WHERE t.organization_id IS NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM legacy_organization_ownership l
                      WHERE l.source_table = ? AND l.source_key = {source_key}
                        AND l.source_component = 'record'
                        AND l.disposition = 'quarantined'
                  )
                """,
                (table,),
            ).fetchone()[0]
        )
        if count:
            raise ValueError(f"Cannot finalize ownership: {table} has {count} unclassified rows.")
        has_quarantined_rows = has_quarantined_rows or conn.execute(
            f"SELECT 1 FROM {table} WHERE organization_id IS NULL LIMIT 1"
        ).fetchone() is not None
    mismatch = conn.execute(
        """
        SELECT COUNT(*)
        FROM actual_batch_outcomes o
        LEFT JOIN dispatch_recommendations r
          ON r.rec_id = o.chosen_rec_id
         AND r.organization_id = o.organization_id
         AND r.batch_id = o.batch_id
        WHERE o.organization_id IS NOT NULL
          AND o.chosen_rec_id IS NOT NULL AND r.rec_id IS NULL
        """
    ).fetchone()[0]
    if int(mismatch):
        raise ValueError(
            "Cannot finalize ownership: outcome recommendations cross organization or batch boundaries."
        )
    if all(
        next(
            row
            for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
            if row["name"] == "organization_id"
        )["notnull"]
        for table in ("harvest_batches", "dispatch_recommendations", "actual_batch_outcomes")
    ):
        return
    _rebuild_ownership_tables_sqlite(
        conn, organization_not_null=not has_quarantined_rows
    )
    with conn:
        _ensure_ownership_transition_triggers_sqlite(conn)
        if conn.execute("PRAGMA foreign_key_check").fetchall():
            raise sqlite3.IntegrityError(
                "Organization ownership finalization produced foreign-key violations."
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


def _upgrade_auth_events_for_rbac(conn: sqlite3.Connection) -> bool:
    """Upgrade legacy auth_events CHECK constraint to include RBAC event types."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='auth_events'"
    ).fetchone()
    if row is None:
        return False
    sql = str(row["sql"] or "")
    if "role_assigned" in sql:
        return False
    with conn:
        conn.execute("""
            CREATE TABLE auth_events_rbac (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NULL REFERENCES users(user_id) ON DELETE SET NULL,
                username_attempted TEXT NOT NULL,
                event_type TEXT NOT NULL CHECK (
                    event_type IN (
                        'login_success',
                        'login_failed',
                        'account_locked',
                        'logout',
                        'session_expired',
                        'account_deactivated',
                        'admin_bootstrapped',
                        'password_reset_requested',
                        'password_reset_completed',
                        'role_assigned',
                        'role_revoked',
                        'authorization_denied'
                    )
                ),
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
            )
        """)
        conn.execute("""
            INSERT INTO auth_events_rbac (event_id, user_id, username_attempted, event_type, created_at)
            SELECT event_id, user_id, username_attempted, event_type, created_at
            FROM auth_events
        """)
        conn.execute("DROP TABLE auth_events")
        conn.execute("ALTER TABLE auth_events_rbac RENAME TO auth_events")
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_auth_events_user_created
            ON auth_events (user_id, created_at)
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS trg_auth_events_no_update
            BEFORE UPDATE ON auth_events
            BEGIN
                SELECT RAISE(ABORT, 'auth_events is append-only; UPDATE is not permitted');
            END
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS trg_auth_events_no_delete
            BEFORE DELETE ON auth_events
            BEGIN
                SELECT RAISE(ABORT, 'auth_events is append-only; DELETE is not permitted');
            END
        """)
    return True


def migrate_database(conn: sqlite3.Connection) -> list[str]:
    """Idempotently apply schema migrations while preserving existing records."""
    applied: list[str] = []
    conn.executescript(AUTH_SCHEMA_SQL)
    conn.executescript(RBAC_SCHEMA_SQL)
    if _upgrade_auth_events_for_rbac(conn):
        applied.append("auth_events.rbac_event_types")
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
    if _migrate_organization_ownership_sqlite(conn):
        applied.append("organization_ownership.expand")
    if _migrate_operational_data_ownership_sqlite(conn):
        applied.append("operational_data_ownership.expand")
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
    """Initialize HarvestShield tables and run idempotent schema migrations."""
    conn = get_connection(db_path)
    conn.executescript(SCHEMA_SQL)
    conn.executescript(AUTH_SCHEMA_SQL)
    conn.executescript(RBAC_SCHEMA_SQL)
    migrate_database(conn)
    conn.commit()
    return conn


def initialize_database_for_config(
    config: object, *, force_migrate: bool = False
) -> object:
    """Initialize SQLite or PostgreSQL using AppConfig without importing Streamlit."""
    from harvestshield.db.connection import (
        open_postgres_connection,
        open_sqlite_connection,
        redact_database_url,
    )
    from harvestshield.db.postgres_schema import (
        LATEST_POSTGRES_MIGRATION_VERSION,
        apply_postgres_migrations,
    )

    database_url = getattr(config, "database_url", None)
    if database_url:
        normalized_url = str(database_url).strip()
        url_hash = hashlib.sha256(normalized_url.encode("utf-8")).hexdigest()
        target_key = (url_hash, LATEST_POSTGRES_MIGRATION_VERSION)
        with _POSTGRES_MIGRATION_CACHE_LOCK:
            already_initialized = (
                not force_migrate and target_key in _INITIALIZED_POSTGRES_TARGETS
            )

        conn = open_postgres_connection(normalized_url)
        if not already_initialized:
            try:
                apply_postgres_migrations(conn)
            except Exception as exc:
                conn.close()
                safe_msg = redact_database_url(str(exc), normalized_url)
                raise RuntimeError(
                    f"PostgreSQL migration initialization failed ({type(exc).__name__}): {safe_msg}"
                ) from None
            with _POSTGRES_MIGRATION_CACHE_LOCK:
                _INITIALIZED_POSTGRES_TARGETS.add(target_key)
        return conn

    db_path = getattr(config, "db_path", None)
    if db_path is None:
        raise ValueError("AppConfig must provide db_path when database_url is unset.")
    conn = open_sqlite_connection(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.executescript(AUTH_SCHEMA_SQL)
        conn.executescript(RBAC_SCHEMA_SQL)
        migrate_database(conn.raw_connection)
        conn.commit()
    except Exception:
        conn.close()
        raise
    return conn
