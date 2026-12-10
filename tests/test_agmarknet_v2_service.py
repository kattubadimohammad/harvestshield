"""Service and persistence tests for AGMARKNET 2.0 integration."""
from datetime import date, datetime, timezone

from authz_test_utils import create_test_context
from harvestshield.authz import Role
from harvestshield.db.schema import initialize_database
from harvestshield.integrations.market_prices.agmarknet_v2_client import (
    AgmarknetV2PriceObservation,
)
from harvestshield.integrations.market_prices.models import NormalizedMandiPrice
from harvestshield.integrations.market_prices.repository import MandiPriceRepository
from harvestshield.integrations.market_prices.service import MandiPriceService


class FakeAgmarknetV2Client:
    def __init__(self, observations):
        self.observations = observations
        self.calls = []

    def fetch_last_week_prices(self, **kwargs):
        self.calls.append(kwargs)
        return self.observations


def _database(tmp_path):
    conn = initialize_database(tmp_path / "market.db")
    conn.execute(
        """INSERT INTO crop_profiles
           (crop_id, common_name, agmarknet_commodity_name, category,
            ethylene_profile, default_packaging_type)
           VALUES ('tomato_firm_ripe', 'Tomato Firm Ripe', 'Tomato',
                   'vegetable', 'neutral', 'crate')"""
    )
    conn.execute(
        """INSERT INTO market_locations
           (market_id, market_name, agmarknet_market_name, district, state,
            latitude, longitude, is_verified)
           VALUES ('kolar', 'Kolar', 'Kolar APMC', 'Kolar', 'Karnataka',
                   13.13, 78.13, 1)"""
    )
    return conn


def _observation(price=1130.0, arrival=date(2026, 11, 29)):
    return AgmarknetV2PriceObservation(
        state="Karnataka",
        district="Kolar",
        market="Kolar APMC",
        market_id=112,
        commodity="Tomato",
        commodity_id=65,
        variety="Local",
        arrival_date=arrival,
        modal_price_inr_per_quintal=price,
        modal_price_inr_per_kg=price / 100,
        price_unit_raw="Rs./Quintal",
    )


def test_v2_service_persists_normalized_price_and_source_provenance(tmp_path):
    conn = _database(tmp_path)
    actor = create_test_context(conn, username="market_operator", role=Role.OPERATOR)
    client = FakeAgmarknetV2Client([_observation()])
    service = MandiPriceService(
        conn, actor=actor, agmarknet_v2_client=client,
        repository=MandiPriceRepository(conn, actor=actor),
    )

    stored = service.fetch_and_store_agmarknet_v2_prices(
        crop_id="tomato_firm_ripe",
        market_id="kolar",
        fetch_timestamp_utc=datetime(2026, 11, 30, tzinfo=timezone.utc),
    )

    assert len(stored) == 1
    assert stored[0].modal_price_inr_per_kg == 11.3
    row = conn.execute(
        """SELECT source_name, source_identifier, source_endpoint,
                  price_unit_raw, grade, modal_price_inr_per_quintal
           FROM mandi_prices"""
    ).fetchone()
    assert row["source_name"].startswith("AGMARKNET 2.0")
    assert row["source_identifier"] == "agmarknet-v2-public"
    assert row["source_endpoint"].endswith("/market-price/lastweek")
    assert row["price_unit_raw"] == "Rs./Quintal"
    assert row["grade"] == "Not reported"
    assert row["modal_price_inr_per_quintal"] == 1130.0
    assert client.calls == [{
        "state_name": "Karnataka",
        "market_name": "Kolar APMC",
        "commodity_name": "Tomato",
    }]


def test_different_sources_do_not_overwrite_same_market_crop_date(tmp_path):
    conn = _database(tmp_path)
    actor = create_test_context(conn, username="market_operator", role=Role.OPERATOR)
    repo = MandiPriceRepository(conn, actor=actor)
    legacy = NormalizedMandiPrice(
        source_name="Legacy data.gov.in",
        resource_id="9ef84268-d588-465a-a308-a864a43d0070",
        source_identifier="9ef84268-d588-465a-a308-a864a43d0070",
        source_endpoint="https://api.data.gov.in/resource/9ef84268-d588-465a-a308-a864a43d0070",
        state="Karnataka", district="Kolar", agmarknet_market_name="Kolar APMC",
        market_id="kolar", agmarknet_commodity="Tomato", variety="Local",
        grade="Not reported", crop_id="tomato_firm_ripe",
        commodity_mapping_status="matched",
        arrival_date_raw="2026-11-29", arrival_date_iso="2026-11-29",
        modal_price_inr_per_quintal=1000, modal_price_inr_per_kg=10,
        price_unit_raw="INR/quintal",
        fetch_timestamp_utc=datetime(2026, 11, 30, tzinfo=timezone.utc),
    )
    v2 = NormalizedMandiPrice(
        source_name="AGMARKNET 2.0 public endpoint",
        resource_id="agmarknet-v2-public",
        source_identifier="agmarknet-v2-public",
        source_endpoint="https://api.agmarknet.gov.in/v1/prices-and-arrivals/market-price/lastweek",
        state="Karnataka", district="Kolar", agmarknet_market_name="Kolar APMC",
        market_id="kolar", agmarknet_commodity="Tomato", variety="Local",
        grade="Not reported", crop_id="tomato_firm_ripe",
        commodity_mapping_status="matched",
        arrival_date_raw="2026-11-29", arrival_date_iso="2026-11-29",
        modal_price_inr_per_quintal=1130, modal_price_inr_per_kg=11.3,
        price_unit_raw="Rs./Quintal",
        fetch_timestamp_utc=datetime(2026, 11, 30, 1, tzinfo=timezone.utc),
    )

    legacy_id = repo.upsert(legacy)
    v2_id = repo.upsert(v2)
    assert legacy_id != v2_id
    rows = conn.execute(
        """SELECT source_identifier, modal_price_inr_per_kg
           FROM mandi_prices ORDER BY source_identifier"""
    ).fetchall()
    assert len(rows) == 2
    assert {row["source_identifier"] for row in rows} == {
        "9ef84268-d588-465a-a308-a864a43d0070",
        "agmarknet-v2-public",
    }
    assert {row["modal_price_inr_per_kg"] for row in rows} == {10.0, 11.3}



def test_optimizer_default_grade_can_retrieve_explicitly_ungraded_v2_price(tmp_path):
    conn = _database(tmp_path)
    actor = create_test_context(conn, username="market_operator", role=Role.OPERATOR)
    client = FakeAgmarknetV2Client([_observation()])
    service = MandiPriceService(conn, actor=actor, agmarknet_v2_client=client)
    service.fetch_and_store_agmarknet_v2_prices(
        crop_id="tomato_firm_ripe",
        market_id="kolar",
        fetch_timestamp_utc=datetime(2026, 11, 30, tzinfo=timezone.utc),
    )

    price = service.get_market_price_for_optimizer(
        market_id="kolar",
        crop_id="tomato_firm_ripe",
        now_utc=datetime(2026, 11, 30, 12, tzinfo=timezone.utc),
    )

    assert price.grade == "Not reported"
    assert price.modal_price_inr_per_kg == 11.3
    assert price.source_identifier == "agmarknet-v2-public"
