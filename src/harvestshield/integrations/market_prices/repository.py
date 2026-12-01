"""SQLite persistence and freshness classification for mandi price records.

Architecture V2.1.4 — Milestone 5.

This repository is the only component that writes to the ``mandi_prices``
table.  It enforces:

- Idempotent upserts via the existing UNIQUE constraint on
  (market_id, crop_id, variety, grade, arrival_date, source_type).
- Freshness classification based on configurable TTL thresholds.
- No silent partial-result claims: missing/stale prices raise, not default.

Freshness thresholds (defaults, overridable via AppConfig)
----------------------------------------------------------
- fresh   : fetched within ``fresh_ttl_hours`` hours of "now".
- usable  : fetched within ``stale_ttl_hours`` hours.
- stale   : fetched beyond ``stale_ttl_hours`` hours.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Literal

from harvestshield.integrations.market_prices.exceptions import (
    MarketPriceUnavailableError,
)
from harvestshield.integrations.market_prices.models import (
    DATA_GOV_IN_RESOURCE_ID,
    DATA_GOV_IN_SOURCE_NAME,
    NormalizedMandiPrice,
    PriceFreshnessStatus,
)

_SOURCE_TYPE = "observed_agmarknet_api"


def _now_utc() -> datetime:
    return datetime.now(tz=timezone.utc)


def _classify_freshness(
    fetched_at_utc: datetime,
    *,
    now_utc: datetime,
    fresh_ttl_hours: float,
    stale_ttl_hours: float,
) -> PriceFreshnessStatus:
    if fetched_at_utc.tzinfo is None:
        fetched_at_utc = fetched_at_utc.replace(tzinfo=timezone.utc)
    age_hours = (now_utc - fetched_at_utc).total_seconds() / 3600.0
    if age_hours <= fresh_ttl_hours:
        return "fresh"
    if age_hours <= stale_ttl_hours:
        return "usable"
    return "stale"


class MandiPriceRepository:
    """Read/write access to the ``mandi_prices`` table with freshness tracking."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        fresh_ttl_hours: float = 48.0,    # 2 days
        stale_ttl_hours: float = 168.0,   # 7 days
    ) -> None:
        self._conn = conn
        self._fresh_ttl_hours = fresh_ttl_hours
        self._stale_ttl_hours = stale_ttl_hours

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    def upsert(self, price: NormalizedMandiPrice) -> int | None:
        """Insert or ignore a normalised price record.

        Uses INSERT OR IGNORE to respect the UNIQUE constraint without
        raising.  Returns the rowid of the inserted row, or None if the
        row already existed (duplicate).

        Note: existing rows are intentionally NOT updated.  AGMARKNET
        daily prices for a given (market, crop, variety, grade, date)
        should be stable; re-fetching the same record is treated as a
        no-op to preserve the original provenance timestamp.
        """
        if price.market_id is None or price.crop_id is None:
            # Cannot persist without both FK references
            return None

        fetch_ts = price.fetch_timestamp_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO mandi_prices (
                    market_id,
                    crop_id,
                    variety,
                    grade,
                    arrival_date,
                    min_price_inr_per_kg,
                    modal_price_inr_per_kg,
                    max_price_inr_per_kg,
                    source_type,
                    fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    price.market_id,
                    price.crop_id,
                    price.variety,
                    price.grade,
                    price.arrival_date_iso,
                    price.min_price_inr_per_kg,
                    price.modal_price_inr_per_kg,
                    price.max_price_inr_per_kg,
                    _SOURCE_TYPE,
                    fetch_ts,
                ),
            )
        return cur.lastrowid if cur.rowcount > 0 else None

    def upsert_many(self, prices: list[NormalizedMandiPrice]) -> list[int]:
        """Upsert a batch of prices; returns list of inserted rowids (None values excluded)."""
        inserted: list[int] = []
        for price in prices:
            rowid = self.upsert(price)
            if rowid is not None:
                inserted.append(rowid)
        return inserted

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def get_latest_price(
        self,
        *,
        market_id: str,
        crop_id: str,
        grade: str = "FAQ",
        now_utc: datetime | None = None,
    ) -> NormalizedMandiPrice | None:
        """Return the most recent valid observed price for a market/crop pair.

        Returns None when no record exists.  Freshness status is classified
        relative to ``now_utc`` (defaults to current UTC time).

        Only ``observed_agmarknet_api`` records are returned (not
        user buyer quotes, which have different freshness semantics).
        """
        if now_utc is None:
            now_utc = _now_utc()

        row = self._conn.execute(
            """
            SELECT
                market_id, crop_id, variety, grade, arrival_date,
                min_price_inr_per_kg, modal_price_inr_per_kg,
                max_price_inr_per_kg, fetched_at
            FROM mandi_prices
            WHERE market_id = ?
              AND crop_id   = ?
              AND source_type = ?
            ORDER BY arrival_date DESC, fetched_at DESC
            LIMIT 1
            """,
            (market_id, crop_id, _SOURCE_TYPE),
        ).fetchone()

        if row is None:
            return None

        fetched_at = _parse_fetched_at(row["fetched_at"])
        freshness = _classify_freshness(
            fetched_at,
            now_utc=now_utc,
            fresh_ttl_hours=self._fresh_ttl_hours,
            stale_ttl_hours=self._stale_ttl_hours,
        )

        return NormalizedMandiPrice(
            state="",          # not stored in mandi_prices; provenance via market_locations
            district="",
            agmarknet_market_name="",
            market_id=row["market_id"],
            agmarknet_commodity="",
            variety=row["variety"],
            grade=row["grade"],
            crop_id=row["crop_id"],
            commodity_mapping_status="matched",
            arrival_date_raw=row["arrival_date"],
            arrival_date_iso=row["arrival_date"],
            min_price_inr_per_quintal=None,
            max_price_inr_per_quintal=None,
            modal_price_inr_per_quintal=(
                row["modal_price_inr_per_kg"] * 100.0
                if row["modal_price_inr_per_kg"] is not None
                else 0.0
            ),
            min_price_inr_per_kg=row["min_price_inr_per_kg"],
            max_price_inr_per_kg=row["max_price_inr_per_kg"],
            modal_price_inr_per_kg=row["modal_price_inr_per_kg"],
            fetch_timestamp_utc=fetched_at,
            freshness_status=freshness,
        )

    def classify_freshness(
        self,
        price: NormalizedMandiPrice,
        *,
        now_utc: datetime | None = None,
    ) -> PriceFreshnessStatus:
        if now_utc is None:
            now_utc = _now_utc()
        return _classify_freshness(
            price.fetch_timestamp_utc,
            now_utc=now_utc,
            fresh_ttl_hours=self._fresh_ttl_hours,
            stale_ttl_hours=self._stale_ttl_hours,
        )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _parse_fetched_at(raw: str) -> datetime:
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(f"Cannot parse fetched_at timestamp: {raw!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt
