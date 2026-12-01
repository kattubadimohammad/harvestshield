"""Regression tests for mandi-price source provenance migrations."""
from __future__ import annotations

from harvestshield.db.schema import initialize_database, migrate_database


def _seed(conn):
    conn.execute(
        """INSERT INTO crop_profiles
           (crop_id, common_name, agmarknet_commodity_name, category,
            ethylene_profile, default_packaging_type)
           VALUES ('tomato_firm_ripe', 'Tomato', 'Tomato', 'vegetable',
                   'neutral', 'crate')"""
    )
    conn.execute(
        """INSERT INTO market_locations
           (market_id, market_name, agmarknet_market_name, district, state,
            latitude, longitude, is_verified)
           VALUES ('kolar_test', 'Kolar', 'Kolar APMC', 'Kolar', 'Karnataka',
                   13.13, 78.13, 1)"""
    )


def test_fresh_schema_has_explicit_source_provenance_columns(tmp_path):
    conn = initialize_database(tmp_path / "fresh.db")
    try:
        columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(mandi_prices)")
        }
        assert {"source_name", "source_identifier", "source_endpoint"} <= columns
    finally:
        conn.close()


def test_migration_backfills_known_legacy_data_gov_provenance(tmp_path):
    conn = initialize_database(tmp_path / "legacy.db")
    try:
        _seed(conn)
        conn.execute(
            """INSERT INTO mandi_prices
               (market_id, crop_id, variety, grade, arrival_date,
                modal_price_inr_per_kg, source_type, fetched_at,
                price_unit_raw)
               VALUES ('kolar_test', 'tomato_firm_ripe', 'Local', 'FAQ',
                       '2026-11-29', 11.3, 'observed_agmarknet_api',
                       '2026-11-30T00:00:00Z', 'INR/quintal')"""
        )
        applied = migrate_database(conn)
        row = conn.execute(
            """SELECT source_name, source_identifier, source_endpoint
               FROM mandi_prices WHERE market_id='kolar_test'"""
        ).fetchone()
        assert row["source_name"].startswith("Directorate of Marketing")
        assert row["source_identifier"] == "9ef84268-d588-465a-a308-a864a43d0070"
        assert row["source_endpoint"].startswith("https://api.data.gov.in/resource/")
        assert migrate_database(conn) == []
    finally:
        conn.close()


def test_migration_does_not_overwrite_explicit_source_provenance(tmp_path):
    conn = initialize_database(tmp_path / "explicit.db")
    try:
        _seed(conn)
        conn.execute(
            """INSERT INTO mandi_prices
               (market_id, crop_id, variety, grade, arrival_date,
                modal_price_inr_per_kg, source_type, fetched_at,
                price_unit_raw, source_name, source_identifier, source_endpoint)
               VALUES ('kolar_test', 'tomato_firm_ripe', 'Local', 'FAQ',
                       '2026-11-29', 11.3, 'observed_agmarknet_api',
                       '2026-11-30T00:00:00Z', 'Rs./Quintal',
                       'AGMARKNET 2.0 public endpoint', 'agmarknet-v2',
                       'https://api.agmarknet.gov.in/v1/prices-and-arrivals/market-price/lastweek')"""
        )
        migrate_database(conn)
        row = conn.execute(
            "SELECT source_name, source_identifier FROM mandi_prices"
        ).fetchone()
        assert row["source_name"] == "AGMARKNET 2.0 public endpoint"
        assert row["source_identifier"] == "agmarknet-v2"
    finally:
        conn.close()
