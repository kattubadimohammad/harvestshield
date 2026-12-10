"""Explicit, source-verified market registry bootstrap for the Streamlit app.

The AGMARKNET catalogue is the authority for market/state/district identity.
Coordinates below are an approximate Kolar market-area reference point, not
surveyed gate coordinates; consumers must treat route distances as estimates.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from harvestshield.authz.models import AuthorizationContext, Permission
from harvestshield.authz.service import require_permission
from harvestshield.db.connection import execute_backend_sql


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


def verify_and_register_market(
    conn: Any,
    client: MarketCatalogueClient,
    *,
    actor: AuthorizationContext | None = None,
    market_id: str,
    market_name: str,
    state_name: str,
    district_name: str,
    latitude: float,
    longitude: float,
    commodity_name: str = "Tomato",
    default_commission_pct: float = 0.0,
    default_cess_pct: float = 0.0,
) -> MarketBootstrapResult:
    """Resolve a target mandi against the live AGMARKNET catalogue, then upsert it.

    No local market is marked verified unless the live public catalogue returns
    one exact market, state, and commodity match. Coordinates must be explicitly
    supplied by the caller and are never fabricated.
    """
    require_permission(actor, Permission.MARKET_WEATHER_FETCH, conn=conn)
    clean_market_id = market_id.strip()
    clean_market_name = market_name.strip()
    clean_state = state_name.strip()
    clean_district = district_name.strip()
    if not clean_market_id or not clean_market_name or not clean_state or not clean_district:
        raise ValueError("market_id, market_name, state_name, and district_name are required.")
    if not (-90.0 <= latitude <= 90.0) or not (-180.0 <= longitude <= 180.0):
        raise ValueError("Latitude must be in [-90, 90] and longitude in [-180, 180].")
    if not (0.0 <= default_commission_pct <= 100.0) or not (0.0 <= default_cess_pct <= 100.0):
        raise ValueError("Commission and cess percentages must be in [0, 100].")

    resolved, _commodity = client.resolve_market(
        state_name=clean_state,
        market_name=clean_market_name,
        commodity_name=commodity_name,
    )
    resolved_district = str(getattr(resolved, "district_name", "") or "").strip()
    if (
        str(getattr(resolved, "state_name", "")).strip().casefold() != clean_state.casefold()
        or str(getattr(resolved, "market_name", "")).strip().casefold() != clean_market_name.casefold()
        or (resolved_district and resolved_district.casefold() != clean_district.casefold())
        or int(getattr(resolved, "market_id", 0)) <= 0
    ):
        raise ValueError(
            f"AGMARKNET catalogue identity did not match {clean_market_name} ({clean_district}, {clean_state})."
        )

    existing = execute_backend_sql(
        conn,
        sqlite_sql="""
        SELECT market_id FROM market_locations
        WHERE agmarknet_market_name = ? AND district = ? AND state = ?
        """,
        postgres_sql="""
        SELECT market_id FROM market_locations
        WHERE agmarknet_market_name = %s AND district = %s AND state = %s
        """,
        params=(
            str(getattr(resolved, "market_name")),
            clean_district,
            clean_state,
        ),
    ).fetchone()
    if existing is not None:
        # Reuse the existing logical market row so the table's natural unique
        # key is respected and any previously curated coordinates are retained.
        execute_backend_sql(
            conn,
            sqlite_sql="""
            UPDATE market_locations
            SET is_verified = 1
            WHERE market_id = ?
            """,
            postgres_sql="""
            UPDATE market_locations
            SET is_verified = 1
            WHERE market_id = %s
            """,
            params=(existing["market_id"],),
        )
        local_market_id = str(existing["market_id"])
        created = False
    else:
        execute_backend_sql(
            conn,
            sqlite_sql="""
            INSERT INTO market_locations (
                market_id, market_name, agmarknet_market_name, district, state,
                latitude, longitude, default_commission_pct, default_cess_pct,
                is_verified
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            """,
            postgres_sql="""
            INSERT INTO market_locations (
                market_id, market_name, agmarknet_market_name, district, state,
                latitude, longitude, default_commission_pct, default_cess_pct,
                is_verified
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 1)
            """,
            params=(
                clean_market_id,
                clean_market_name,
                str(getattr(resolved, "market_name")),
                clean_district,
                clean_state,
                float(latitude),
                float(longitude),
                float(default_commission_pct),
                float(default_cess_pct),
            ),
        )
        local_market_id = clean_market_id
        created = True
    conn.commit()
    return MarketBootstrapResult(
        market_id=local_market_id,
        market_name=clean_market_name,
        state=clean_state,
        district=clean_district,
        agmarknet_market_id=int(getattr(resolved, "market_id")),
        created=created,
    )


def verify_and_configure_kolar_market(
    conn: Any,
    client: MarketCatalogueClient,
    *,
    actor: AuthorizationContext | None = None,
) -> MarketBootstrapResult:
    """Resolve Kolar APMC against the live AGMARKNET catalogue, then upsert it."""
    return verify_and_register_market(
        conn,
        client,
        actor=actor,
        market_id=str(KOLAR_APMC["market_id"]),
        market_name=str(KOLAR_APMC["market_name"]),
        state_name=str(KOLAR_APMC["state_name"]),
        district_name=str(KOLAR_APMC["district_name"]),
        latitude=float(KOLAR_APMC["latitude"]),
        longitude=float(KOLAR_APMC["longitude"]),
        commodity_name="Tomato",
        default_commission_pct=float(KOLAR_APMC["default_commission_pct"]),
        default_cess_pct=float(KOLAR_APMC["default_cess_pct"]),
    )
