"""Explicit, source-verified market registry bootstrap for the Streamlit app.

The AGMARKNET catalogue is the authority for market/state/district identity.
Coordinates below are an approximate Kolar market-area reference point, not
surveyed gate coordinates; consumers must treat route distances as estimates.
"""
from __future__ import annotations

from dataclasses import dataclass
import sqlite3
from typing import Protocol


class MarketCatalogueClient(Protocol):
    def resolve_market(
        self, *, state_name: str, market_name: str, commodity_name: str
    ) -> tuple[object, dict]: ...


@dataclass(frozen=True, slots=True)
class MarketBootstrapResult:
    market_id: str
    market_name: str
    state: str
    district: str
    agmarknet_market_id: int
    created: bool


# The coordinates are an approximate Kolar market-area reference point
# already used by the project's Kolar integration fixtures. They are not
# represented as surveyed APMC gate coordinates.
KOLAR_APMC = {
    "market_id": "kolar_apmc",
    "market_name": "Kolar APMC",
    "state_name": "Karnataka",
    "district_name": "Kolar",
    "latitude": 13.13,
    "longitude": 78.13,
    "default_commission_pct": 0.0,
    "default_cess_pct": 0.0,
}


def verify_and_configure_kolar_market(
    conn: sqlite3.Connection,
    client: MarketCatalogueClient,
) -> MarketBootstrapResult:
    """Resolve Kolar APMC against the live AGMARKNET catalogue, then upsert it.

    No local market is marked verified unless the live public catalogue returns
    one exact market, state and commodity match. Coordinates remain explicitly
    approximate and are not part of AGMARKNET identity verification.
    """
    resolved, _commodity = client.resolve_market(
        state_name=KOLAR_APMC["state_name"],
        market_name=KOLAR_APMC["market_name"],
        commodity_name="Tomato",
    )
    if (
        str(getattr(resolved, "state_name", "")).strip().casefold()
        != KOLAR_APMC["state_name"].casefold()
        or str(getattr(resolved, "market_name", "")).strip().casefold()
        != KOLAR_APMC["market_name"].casefold()
        or str(getattr(resolved, "district_name", "") or "").strip().casefold()
        != KOLAR_APMC["district_name"].casefold()
        or int(getattr(resolved, "market_id", 0)) <= 0
    ):
        raise ValueError("AGMARKNET catalogue identity did not match the Kolar APMC configuration.")

    existing = conn.execute(
        """
        SELECT market_id FROM market_locations
        WHERE agmarknet_market_name = ? AND district = ? AND state = ?
        """,
        (
            str(getattr(resolved, "market_name")),
            KOLAR_APMC["district_name"],
            KOLAR_APMC["state_name"],
        ),
    ).fetchone()
    if existing is not None:
        # Reuse the existing logical market row so the table's natural unique
        # key is respected and any previously curated coordinates are retained.
        conn.execute(
            """
            UPDATE market_locations
            SET is_verified = 1
            WHERE market_id = ?
            """,
            (existing["market_id"],),
        )
        local_market_id = str(existing["market_id"])
        created = False
    else:
        conn.execute(
            """
            INSERT INTO market_locations (
                market_id, market_name, agmarknet_market_name, district, state,
                latitude, longitude, default_commission_pct, default_cess_pct,
                is_verified
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            """,
            (
                KOLAR_APMC["market_id"],
                KOLAR_APMC["market_name"],
                str(getattr(resolved, "market_name")),
                KOLAR_APMC["district_name"],
                KOLAR_APMC["state_name"],
                KOLAR_APMC["latitude"],
                KOLAR_APMC["longitude"],
                KOLAR_APMC["default_commission_pct"],
                KOLAR_APMC["default_cess_pct"],
            ),
        )
        local_market_id = KOLAR_APMC["market_id"]
        created = True
    conn.commit()
    return MarketBootstrapResult(
        market_id=local_market_id,
        market_name=KOLAR_APMC["market_name"],
        state=KOLAR_APMC["state_name"],
        district=KOLAR_APMC["district_name"],
        agmarknet_market_id=int(getattr(resolved, "market_id")),
        created=created,
    )
