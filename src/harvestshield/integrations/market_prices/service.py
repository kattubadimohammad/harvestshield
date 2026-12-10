"""High-level market price service for the HarvestShield optimizer.

Architecture V2.1.4 — Milestone 5.

This module is the single entry point that the optimizer calls to retrieve
a usable mandi price for a (market_id, crop_id) pair.

Safety contract
---------------
- If no observed price exists: raises MarketPriceUnavailableError —
  never fabricating or interpolating missing prices.
- If the most recent price is stale beyond the configured threshold:
  raises MarketPriceStaleError — never silently using stale data.
- If a usable price is found: returns a NormalizedMandiPrice with its
  freshness_status clearly set ("fresh" or "usable").

The caller (optimizer) is responsible for including the price provenance
in its audit snapshot.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from harvestshield.authz.models import AuthorizationContext, Permission
from harvestshield.authz.service import require_permission
from harvestshield.db.connection import execute_backend_sql

from harvestshield.integrations.market_prices.agmarknet_v2_client import (
    AGMARKNET_V2_SOURCE_NAME,
    AgmarknetV2Client,
)
from harvestshield.integrations.market_prices.data_gov_client import (
    DataGovClientConfig,
    DataGovMandiClient,
)
from harvestshield.integrations.market_prices.exceptions import (
    MarketPriceStaleError,
    MarketPriceUnavailableError,
)
from harvestshield.integrations.market_prices.models import (
    CROP_TO_AGMARKNET_COMMODITIES,
    NormalizedMandiPrice,
)
from harvestshield.integrations.market_prices.normalizer import normalise_record
from harvestshield.integrations.market_prices.repository import MandiPriceRepository
from harvestshield.engine.models import MarketQuoteInput


class MandiPriceService:
    """Orchestrates fetch → normalise → persist → retrieve for mandi prices.

    Parameters
    ----------
    conn:
        Open SQLite connection (FK enforcement must be enabled by caller).
    client:
        Configured DataGovMandiClient.  Injectable for testing.
    repository:
        MandiPriceRepository instance.  Injectable for testing.
    """

    def __init__(
        self,
        conn: Any,
        *,
        client: DataGovMandiClient | None = None,
        agmarknet_v2_client: AgmarknetV2Client | None = None,
        repository: MandiPriceRepository | None = None,
        actor: AuthorizationContext | None = None,
        fresh_ttl_hours: float = 48.0,
        stale_ttl_hours: float = 168.0,
    ) -> None:
        self._conn = conn
        self._actor = actor
        self._client = client
        self._agmarknet_v2_client = agmarknet_v2_client
        self._repo = repository or MandiPriceRepository(
            conn,
            actor=actor,
            fresh_ttl_hours=fresh_ttl_hours,
            stale_ttl_hours=stale_ttl_hours,
        )

    # ------------------------------------------------------------------
    # Primary optimizer integration point
    # ------------------------------------------------------------------

    def get_market_price_for_optimizer(
        self,
        *,
        market_id: str,
        crop_id: str,
        grade: str = "FAQ",
        variety: str | None = None,
        now_utc: datetime | None = None,
    ) -> NormalizedMandiPrice:
        """Return a usable NormalizedMandiPrice for the given market/crop pair.

        Raises
        ------
        MarketPriceUnavailableError
            When no observed price record exists in the database.
            The caller must not proceed with a fabricated or interpolated
            price — never fabricating or interpolating missing prices is a
            core safety constraint.
        MarketPriceStaleError
            When the most recent observation is too old (beyond stale TTL).
        """
        price = self._repo.get_latest_price(
            market_id=market_id,
            crop_id=crop_id,
            grade=grade,
            variety=variety,
            now_utc=now_utc,
        )

        if price is None:
            raise MarketPriceUnavailableError(
                f"No observed market price stored for market_id={market_id!r}, "
                f"crop_id={crop_id!r}. "
                "Cannot evaluate route — never fabricating or interpolating missing prices."
            )

        if price.freshness_status == "invalid":
            raise MarketPriceUnavailableError(
                f"Market price for market_id={market_id!r}, crop_id={crop_id!r} "
                "has an invalid or future source arrival_date and cannot be used."
            )

        if price.freshness_status == "stale":
            raise MarketPriceStaleError(
                f"Most recent price for market_id={market_id!r}, "
                f"crop_id={crop_id!r} is stale "
                f"(arrival_date={price.arrival_date_iso!r}, "
                f"fetched_at={price.fetch_timestamp_utc.isoformat()!r}). "
                "Stale prices must not be used to rank dispatch routes without "
                "explicit acknowledgement — never fabricating or interpolating "
                "missing prices."
            )

        return price

    def list_crop_market_observations(
        self,
        *,
        crop_id: str,
        market_ids: list[str] | None = None,
        now_utc: datetime | None = None,
    ) -> list[dict[str, object]]:
        """List latest persisted observations per verified market and variety."""
        return self._repo.list_latest_observations(
            crop_id=crop_id,
            market_ids=market_ids,
            now_utc=now_utc,
        )

    def get_market_quote_input_for_optimizer(
        self,
        *,
        market_id: str,
        crop_id: str,
        grade: str = "FAQ",
        variety: str | None = None,
        now_utc: datetime | None = None,
    ) -> MarketQuoteInput:
        """Build the optimizer's validated INR/kg quote from a fresh/usable stored record.

        Market coordinates and fee percentages are read from the verified
        market registry. Missing prices, stale prices, and unverified markets
        fail closed; no market data is fabricated.
        """
        price = self.get_market_price_for_optimizer(
            market_id=market_id, crop_id=crop_id, grade=grade,
            variety=variety, now_utc=now_utc
        )
        market = execute_backend_sql(
            self._conn,
            sqlite_sql="""
            SELECT market_id, market_name, latitude, longitude,
                   default_commission_pct, default_cess_pct, is_verified,
                   state, district, agmarknet_market_name
            FROM market_locations
            WHERE market_id = ?
            """,
            postgres_sql="""
            SELECT market_id, market_name, latitude, longitude,
                   default_commission_pct, default_cess_pct, is_verified,
                   state, district, agmarknet_market_name
            FROM market_locations
            WHERE market_id = %s
            """,
            params=(market_id,),
        ).fetchone()
        if market is None or not market["is_verified"]:
            raise MarketPriceUnavailableError(
                f"Market {market_id!r} is missing or not verified; "
                "cannot create an optimizer quote."
            )
        price_audit = price.to_audit_dict()
        price_audit.update({
            "state": market["state"],
            "district": market["district"],
            "agmarknet_market_name": market["agmarknet_market_name"],
        })
        return MarketQuoteInput(
            market_id=market["market_id"],
            market_name=market["market_name"],
            latitude=market["latitude"],
            longitude=market["longitude"],
            modal_price_inr_per_kg=price.modal_price_inr_per_kg,
            min_price_inr_per_kg=price.min_price_inr_per_kg,
            max_price_inr_per_kg=price.max_price_inr_per_kg,
            base_price_source="observed_agmarknet",
            price_observed_at=price.arrival_date_iso,
            commission_pct=market["default_commission_pct"],
            cess_pct=market["default_cess_pct"],
            market_price_audit=price_audit,
        )

    # ------------------------------------------------------------------
    # Fetch-and-store helpers
    # ------------------------------------------------------------------

    def fetch_and_store_agmarknet_v2_prices(
        self,
        *,
        crop_id: str,
        market_id: str,
        fetch_timestamp_utc: datetime | None = None,
    ) -> list[NormalizedMandiPrice]:
        """Fetch public AGMARKNET 2.0 last-week prices and persist observations.

        The verified HarvestShield market registry supplies the exact state and
        AGMARKNET market names. The caller-selected crop_id disambiguates crops
        such as the two tomato profiles. The endpoint does not report grade or
        min/max prices, so grade is explicitly recorded as "Not reported" and
        those bounds remain NULL.
        """
        require_permission(self._actor, Permission.MARKET_WEATHER_FETCH, conn=self._conn)
        if self._agmarknet_v2_client is None:
            raise RuntimeError(
                "MandiPriceService has no AgmarknetV2Client configured. "
                "Pass agmarknet_v2_client= to fetch AGMARKNET 2.0 prices."
            )
        commodity_names = CROP_TO_AGMARKNET_COMMODITIES.get(crop_id, [])
        if not commodity_names:
            return []
        market = execute_backend_sql(
            self._conn,
            sqlite_sql="""
            SELECT state, district, agmarknet_market_name, is_verified
            FROM market_locations WHERE market_id = ?
            """,
            postgres_sql="""
            SELECT state, district, agmarknet_market_name, is_verified
            FROM market_locations WHERE market_id = %s
            """,
            params=(market_id,),
        ).fetchone()
        if market is None or not market["is_verified"]:
            raise MarketPriceUnavailableError(
                f"Market {market_id!r} is missing or not verified; "
                "refusing to store AGMARKNET 2.0 prices."
            )
        fetched_at = fetch_timestamp_utc or datetime.now().astimezone()
        observations = self._agmarknet_v2_client.fetch_last_week_prices(
            state_name=market["state"],
            market_name=market["agmarknet_market_name"],
            commodity_name=commodity_names[0],
        )
        stored: list[NormalizedMandiPrice] = []
        for observation in observations:
            # Validate the resolved live catalogue identity against the local
            # verified registry before attaching a local market_id.
            if (
                observation.state.strip().casefold() != market["state"].strip().casefold()
                or observation.market.strip().casefold()
                != market["agmarknet_market_name"].strip().casefold()
                or (
                    market["district"]
                    and observation.district
                    and observation.district.strip().casefold()
                    != market["district"].strip().casefold()
                )
                or observation.commodity.strip().casefold()
                not in {name.casefold() for name in commodity_names}
            ):
                continue
            price = NormalizedMandiPrice(
                source_name=AGMARKNET_V2_SOURCE_NAME,
                resource_id="agmarknet-v2-public",
                source_identifier="agmarknet-v2-public",
                source_endpoint=(
                    "https://api.agmarknet.gov.in/v1/"
                    "prices-and-arrivals/market-price/lastweek"
                ),
                state=observation.state,
                district=observation.district,
                agmarknet_market_name=observation.market,
                market_id=market_id,
                agmarknet_commodity=observation.commodity,
                variety=observation.variety,
                grade="Not reported",
                crop_id=crop_id,
                commodity_mapping_status="matched",
                arrival_date_raw=observation.arrival_date.isoformat(),
                arrival_date_iso=observation.arrival_date.isoformat(),
                modal_price_inr_per_quintal=observation.modal_price_inr_per_quintal,
                modal_price_inr_per_kg=observation.modal_price_inr_per_kg,
                price_unit_raw=observation.price_unit_raw,
                fetch_timestamp_utc=fetched_at,
            )
            self._repo.upsert(price, actor=self._actor)
            stored.append(price)
        return stored

    def fetch_and_store_prices(
        self,
        *,
        crop_id: str,
        state: str | None = None,
        district: str | None = None,
        market_id: str | None = None,
        agmarknet_market_name: str | None = None,
        fetch_timestamp_utc: datetime | None = None,
    ) -> list[NormalizedMandiPrice]:
        """Fetch prices from data.gov.in API and persist valid, normalised records.

        Parameters
        ----------
        crop_id:
            HarvestShield crop_id; used to select AGMARKNET commodity names.
        state / district:
            Optional geographic filters forwarded to the API.
        market_id:
            HarvestShield market_id FK for the target mandi (from market_locations).
        agmarknet_market_name:
            AGMARKNET market name used as API filter parameter.
        fetch_timestamp_utc:
            Override fetch time for testing.

        Returns
        -------
        list[NormalizedMandiPrice]
            Successfully normalised and stored records (may be empty).

        Raises
        ------
        RuntimeError
            If no API client was configured.
        """
        require_permission(self._actor, Permission.MARKET_WEATHER_FETCH, conn=self._conn)
        if self._client is None:
            raise RuntimeError(
                "MandiPriceService has no DataGovMandiClient configured. "
                "Pass a client= argument to fetch live prices."
            )

        # Unknown crops have no AGMARKNET commodity mapping, so there is
        # nothing to request or persist. Preserve the empty-result contract
        # without requiring a market association for a no-op.
        commodity_names = CROP_TO_AGMARKNET_COMMODITIES.get(crop_id, [])
        if not commodity_names:
            return []

        if market_id is None:
            raise MarketPriceUnavailableError(
                "A verified market_id is required to store AGMARKNET prices; "
                "refusing to return unpersisted records as stored results."
            )

        # A database market_id is a trusted mapping only when its registry row
        # is verified. Never attach a broad API result set to one market_id.
        if market_id is not None:
            market = execute_backend_sql(
                self._conn,
                sqlite_sql="""
                SELECT state, district, agmarknet_market_name, is_verified
                FROM market_locations
                WHERE market_id = ?
                """,
                postgres_sql="""
                SELECT state, district, agmarknet_market_name, is_verified
                FROM market_locations
                WHERE market_id = %s
                """,
                params=(market_id,),
            ).fetchone()
            if market is None or not market["is_verified"]:
                raise MarketPriceUnavailableError(
                    f"Market {market_id!r} is missing or not verified; "
                    "refusing to store API prices against it."
                )

            registry_filters = {
                "state": market["state"],
                "district": market["district"],
                "agmarknet_market_name": market["agmarknet_market_name"],
            }
            supplied_filters = {
                "state": state,
                "district": district,
                "agmarknet_market_name": agmarknet_market_name,
            }
            for field, supplied in supplied_filters.items():
                expected = registry_filters[field]
                if supplied is not None and supplied.strip().casefold() != expected.strip().casefold():
                    raise MarketPriceUnavailableError(
                        f"Supplied {field} does not match verified market_id={market_id!r}; "
                        "refusing to associate prices with the wrong market."
                    )

            state = market["state"]
            district = market["district"]
            agmarknet_market_name = market["agmarknet_market_name"]

        stored: list[NormalizedMandiPrice] = []

        for commodity in commodity_names:
            raw_records = self._client.fetch_prices(
                commodity=commodity,
                state=state,
                district=district,
                market=agmarknet_market_name,
            )

            allowed_commodities = {name.strip().casefold() for name in commodity_names}
            for raw in raw_records:
                # API filters are not a substitute for identity validation.
                # Do not label a different source commodity as the requested crop.
                if raw.commodity.strip().casefold() not in allowed_commodities:
                    continue
                # Only persist records that match the verified registry tuple.
                if market_id is not None and (
                    raw.state.strip().casefold() != state.strip().casefold()
                    or raw.district.strip().casefold() != district.strip().casefold()
                    or raw.market.strip().casefold() != agmarknet_market_name.strip().casefold()
                ):
                    continue

                price = normalise_record(
                    raw,
                    fetch_timestamp_utc=fetch_timestamp_utc,
                    target_crop_id=crop_id,
                    market_id=market_id,
                )
                if price is None:
                    continue
                self._repo.upsert(price, actor=self._actor)
                stored.append(price)

        return stored
