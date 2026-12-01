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

import sqlite3
from datetime import datetime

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
        conn: sqlite3.Connection,
        *,
        client: DataGovMandiClient | None = None,
        repository: MandiPriceRepository | None = None,
        fresh_ttl_hours: float = 48.0,
        stale_ttl_hours: float = 168.0,
    ) -> None:
        self._conn = conn
        self._client = client
        self._repo = repository or MandiPriceRepository(
            conn,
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
            now_utc=now_utc,
        )

        if price is None:
            raise MarketPriceUnavailableError(
                f"No observed market price stored for market_id={market_id!r}, "
                f"crop_id={crop_id!r}. "
                "Cannot evaluate route — never fabricating or interpolating missing prices."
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

    # ------------------------------------------------------------------
    # Fetch-and-store helpers
    # ------------------------------------------------------------------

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
        if self._client is None:
            raise RuntimeError(
                "MandiPriceService has no DataGovMandiClient configured. "
                "Pass a client= argument to fetch live prices."
            )

        commodity_names = CROP_TO_AGMARKNET_COMMODITIES.get(crop_id, [])
        if not commodity_names:
            return []

        stored: list[NormalizedMandiPrice] = []

        for commodity in commodity_names:
            raw_records = self._client.fetch_prices(
                commodity=commodity,
                state=state,
                district=district,
                market=agmarknet_market_name,
            )

            for raw in raw_records:
                price = normalise_record(
                    raw,
                    fetch_timestamp_utc=fetch_timestamp_utc,
                    target_crop_id=crop_id,
                    market_id=market_id,
                )
                if price is None:
                    continue
                self._repo.upsert(price)
                stored.append(price)

        return stored
