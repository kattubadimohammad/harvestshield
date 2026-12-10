"""Tests for live-catalogue-gated market configuration."""
from dataclasses import dataclass

import pytest

from authz_test_utils import create_test_context
from harvestshield.authz import Role
from harvestshield.db.schema import initialize_database
from harvestshield.integrations.market_prices.market_registry import (
    verify_and_configure_kolar_market,
    verify_and_register_market,
)


@dataclass
class ResolvedMarket:
    market_id: int = 112
    market_name: str = "Kolar APMC"
    state_name: str = "Karnataka"
    district_name: str = "Kolar"


class FakeCatalogueClient:
    def __init__(self, resolved=None):
        self.resolved = resolved or ResolvedMarket()
        self.calls = []

    def resolve_market(self, **kwargs):
        self.calls.append(kwargs)
        return self.resolved, {"cmdt_id": 65, "cmdt_name": "Tomato"}


def test_kolar_market_is_persisted_only_after_exact_live_catalogue_match(tmp_path):
    conn = initialize_database(tmp_path / "market.db")
    actor = create_test_context(conn, username="market_operator", role=Role.OPERATOR)
    client = FakeCatalogueClient()

    result = verify_and_configure_kolar_market(conn, client, actor=actor)

    assert result.created is True
    assert result.agmarknet_market_id == 112
    assert client.calls == [{
        "state_name": "Karnataka",
        "market_name": "Kolar APMC",
        "commodity_name": "Tomato",
    }]
    row = conn.execute(
        """SELECT market_id, agmarknet_market_name, district, state,
                  latitude, longitude, is_verified
           FROM market_locations WHERE market_id = 'kolar_apmc'"""
    ).fetchone()
    assert row["agmarknet_market_name"] == "Kolar APMC"
    assert row["district"] == "Kolar"
    assert row["state"] == "Karnataka"
    assert row["is_verified"] == 1
    # The point is a documented approximate area reference, not a surveyed pin.
    assert row["latitude"] == pytest.approx(13.13)
    assert row["longitude"] == pytest.approx(78.13)
    conn.close()


def test_market_is_not_persisted_when_catalogue_identity_does_not_match(tmp_path):
    conn = initialize_database(tmp_path / "market.db")
    actor = create_test_context(conn, username="market_operator", role=Role.OPERATOR)
    client = FakeCatalogueClient(
        ResolvedMarket(market_id=112, market_name="Kolar Rural", district_name="Kolar")
    )

    with pytest.raises(ValueError, match="did not match"):
        verify_and_configure_kolar_market(conn, client, actor=actor)

    count = conn.execute("SELECT COUNT(*) FROM market_locations").fetchone()[0]
    assert count == 0
    conn.close()


def test_configuration_is_idempotent_and_keeps_existing_coordinates(tmp_path):
    conn = initialize_database(tmp_path / "market.db")
    actor = create_test_context(conn, username="market_operator", role=Role.OPERATOR)
    client = FakeCatalogueClient()
    first = verify_and_configure_kolar_market(conn, client, actor=actor)
    conn.execute(
        "UPDATE market_locations SET latitude = 13.135, longitude = 78.135 WHERE market_id = ?",
        ("kolar_apmc",),
    )
    conn.commit()

    second = verify_and_configure_kolar_market(conn, client, actor=actor)

    assert first.created is True
    assert second.created is False
    row = conn.execute(
        "SELECT latitude, longitude, is_verified FROM market_locations WHERE market_id = ?",
        ("kolar_apmc",),
    ).fetchone()
    assert row["latitude"] == pytest.approx(13.135)
    assert row["longitude"] == pytest.approx(78.135)
    assert row["is_verified"] == 1
    assert conn.execute("SELECT COUNT(*) FROM market_locations").fetchone()[0] == 1
    conn.close()

def test_existing_unverified_market_row_is_reused_without_duplicate(tmp_path):
    conn = initialize_database(tmp_path / "market.db")
    actor = create_test_context(conn, username="market_operator", role=Role.OPERATOR)
    conn.execute(
        """INSERT INTO market_locations
           (market_id, market_name, agmarknet_market_name, district, state,
            latitude, longitude, is_verified)
           VALUES ('existing_kolar', 'Kolar Market', 'Kolar APMC', 'Kolar',
                   'Karnataka', 13.14, 78.14, 0)"""
    )
    conn.commit()

    result = verify_and_configure_kolar_market(conn, FakeCatalogueClient(), actor=actor)

    assert result.market_id == "existing_kolar"
    assert result.created is False
    rows = conn.execute(
        "SELECT market_id, latitude, longitude, is_verified FROM market_locations"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["market_id"] == "existing_kolar"
    assert rows[0]["latitude"] == pytest.approx(13.14)
    assert rows[0]["longitude"] == pytest.approx(78.14)
    assert rows[0]["is_verified"] == 1
    conn.close()


def test_verify_and_register_additional_market_for_multi_market_comparison(tmp_path):
    conn = initialize_database(tmp_path / "market.db")
    actor = create_test_context(conn, username="market_operator", role=Role.OPERATOR)
    verify_and_configure_kolar_market(conn, FakeCatalogueClient(), actor=actor)

    bengaluru_client = FakeCatalogueClient(
        ResolvedMarket(
            market_id=205,
            market_name="Bengaluru",
            state_name="Karnataka",
            district_name="Bengaluru",
        )
    )
    res = verify_and_register_market(
        conn,
        bengaluru_client,
        actor=actor,
        market_id="bengaluru_apmc",
        market_name="Bengaluru",
        state_name="Karnataka",
        district_name="Bengaluru",
        latitude=12.9716,
        longitude=77.5946,
        default_commission_pct=2.0,
    )

    assert res.created is True
    assert res.market_id == "bengaluru_apmc"
    assert res.agmarknet_market_id == 205
    count = conn.execute(
        "SELECT COUNT(*) FROM market_locations WHERE is_verified = 1"
    ).fetchone()[0]
    assert count == 2
    conn.close()


def test_verify_and_register_market_rejects_invalid_coordinates(tmp_path):
    conn = initialize_database(tmp_path / "market.db")
    actor = create_test_context(conn, username="market_operator", role=Role.OPERATOR)
    with pytest.raises(ValueError, match="Latitude"):
        verify_and_register_market(
            conn,
            FakeCatalogueClient(),
            actor=actor,
            market_id="bad_mkt",
            market_name="Kolar APMC",
            state_name="Karnataka",
            district_name="Kolar",
            latitude=120.0,
            longitude=78.0,
        )
    assert conn.execute("SELECT COUNT(*) FROM market_locations").fetchone()[0] == 0
    conn.close()


def test_unauthorized_market_verification_skips_external_lookup_and_write(tmp_path):
    from unittest.mock import Mock

    conn = initialize_database(tmp_path / "unauthorized_market.db")
    actor = create_test_context(conn, username="market_viewer", role=Role.VIEWER)
    client = Mock()

    with pytest.raises(PermissionError, match="market_weather_fetch"):
        verify_and_register_market(
            conn,
            client,
            actor=actor,
            market_id="new_market",
            market_name="New Market",
            state_name="Karnataka",
            district_name="Kolar",
            latitude=13.1,
            longitude=78.1,
        )

    client.resolve_market.assert_not_called()
    assert conn.execute("SELECT COUNT(*) FROM market_locations").fetchone()[0] == 0
    conn.close()
