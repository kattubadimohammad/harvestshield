"""SQLite persistence and freshness classification for mandi price records.

Architecture V2.1.4 — Milestone 5.

This repository is the only component that writes to the ``mandi_prices``
table.  It enforces:

- Idempotent upserts via the existing UNIQUE constraint on
  (market_id, crop_id, variety, grade, arrival_date, source_type).
- Freshness classification based on source arrival_date and configurable TTL thresholds.
- No silent partial-result claims: missing/stale/ambiguous prices raise, not default.

Freshness thresholds (defaults, overridable via AppConfig)
----------------------------------------------------------
- fresh   : fetched within ``fresh_ttl_hours`` hours of "now".
- usable  : fetched within ``stale_ttl_hours`` hours.
- stale   : fetched beyond ``stale_ttl_hours`` hours.
"""

from __future__ import annotations

from datetime import date, datetime, time, timezone
from typing import Any
from zoneinfo import ZoneInfo

from harvestshield.authz.models import AuthorizationContext, Permission
from harvestshield.authz.service import require_permission
from harvestshield.db.connection import execute_backend_sql, is_postgres_connection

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
    arrival_date_iso: str,
    *,
    now_utc: datetime,
    fresh_ttl_hours: float,
    stale_ttl_hours: float,
) -> PriceFreshnessStatus:
    """Classify age from source arrival_date, anchored at 00:00 Asia/Kolkata.

    data.gov.in supplies a calendar date, not an observation time. Using the
    start of that local date is conservative and avoids inventing a time.
    """
    try:
        source_date = date.fromisoformat(arrival_date_iso)
    except (TypeError, ValueError):
        return "invalid"
    if now_utc.tzinfo is None:
        raise ValueError("now_utc must be timezone-aware")
    observed_at = datetime.combine(
        source_date, time.min, tzinfo=ZoneInfo("Asia/Kolkata")
    )
    age_hours = (
        now_utc.astimezone(timezone.utc) - observed_at.astimezone(timezone.utc)
    ).total_seconds() / 3600.0
    if age_hours < 0:
        return "invalid"
    if age_hours <= fresh_ttl_hours:
        return "fresh"
    if age_hours <= stale_ttl_hours:
        return "usable"
    return "stale"


class MandiPriceRepository:
    """Read/write access to the ``mandi_prices`` table with freshness tracking."""

    def __init__(
        self,
        conn: Any,
        *,
        actor: AuthorizationContext | None = None,
        fresh_ttl_hours: float = 48.0,    # 2 days
        stale_ttl_hours: float = 168.0,   # 7 days
    ) -> None:
        self._conn = conn
        self._actor = actor
        self._fresh_ttl_hours = fresh_ttl_hours
        self._stale_ttl_hours = stale_ttl_hours

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    def upsert(
        self,
        price: NormalizedMandiPrice,
        *,
        actor: AuthorizationContext | None = None,
    ) -> int | None:
        """Insert or update one logical source observation and refresh provenance."""
        require_permission(
            actor or self._actor,
            Permission.MARKET_WEATHER_FETCH,
            conn=self._conn,
        )
        if price.market_id is None or price.crop_id is None:
            return None
        fetch_ts = price.fetch_timestamp_utc.astimezone(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        params = (
            price.market_id, price.crop_id, price.variety, price.grade,
            price.arrival_date_iso, price.min_price_inr_per_kg,
            price.modal_price_inr_per_kg, price.max_price_inr_per_kg,
            _SOURCE_TYPE, fetch_ts, price.min_price_inr_per_quintal,
            price.modal_price_inr_per_quintal, price.max_price_inr_per_quintal,
            price.price_unit_raw, price.source_name, price.source_identifier,
            price.source_endpoint,
        )
        with self._conn:
            if is_postgres_connection(self._conn):
                row = self._conn.execute(
                    """
                    INSERT INTO mandi_prices (
                        market_id, crop_id, variety, grade, arrival_date,
                        min_price_inr_per_kg, modal_price_inr_per_kg,
                        max_price_inr_per_kg, source_type, fetched_at,
                        min_price_inr_per_quintal, modal_price_inr_per_quintal,
                        max_price_inr_per_quintal, price_unit_raw,
                        source_name, source_identifier, source_endpoint
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (market_id, crop_id, variety, grade, arrival_date, source_type, source_identifier)
                    DO UPDATE SET
                        min_price_inr_per_kg = EXCLUDED.min_price_inr_per_kg,
                        modal_price_inr_per_kg = EXCLUDED.modal_price_inr_per_kg,
                        max_price_inr_per_kg = EXCLUDED.max_price_inr_per_kg,
                        fetched_at = EXCLUDED.fetched_at,
                        min_price_inr_per_quintal = EXCLUDED.min_price_inr_per_quintal,
                        modal_price_inr_per_quintal = EXCLUDED.modal_price_inr_per_quintal,
                        max_price_inr_per_quintal = EXCLUDED.max_price_inr_per_quintal,
                        price_unit_raw = EXCLUDED.price_unit_raw,
                        source_name = EXCLUDED.source_name,
                        source_endpoint = EXCLUDED.source_endpoint
                    RETURNING price_id
                    """,
                    params,
                ).fetchone()
                return int(row["price_id"]) if row else None

            self._conn.execute(
                """
                INSERT INTO mandi_prices (
                    market_id, crop_id, variety, grade, arrival_date,
                    min_price_inr_per_kg, modal_price_inr_per_kg,
                    max_price_inr_per_kg, source_type, fetched_at,
                    min_price_inr_per_quintal, modal_price_inr_per_quintal,
                    max_price_inr_per_quintal, price_unit_raw,
                    source_name, source_identifier, source_endpoint
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (market_id, crop_id, variety, grade, arrival_date, source_type, source_identifier)
                DO UPDATE SET
                    min_price_inr_per_kg = excluded.min_price_inr_per_kg,
                    modal_price_inr_per_kg = excluded.modal_price_inr_per_kg,
                    max_price_inr_per_kg = excluded.max_price_inr_per_kg,
                    fetched_at = excluded.fetched_at,
                    min_price_inr_per_quintal = excluded.min_price_inr_per_quintal,
                    modal_price_inr_per_quintal = excluded.modal_price_inr_per_quintal,
                    max_price_inr_per_quintal = excluded.max_price_inr_per_quintal,
                    price_unit_raw = excluded.price_unit_raw,
                    source_name = excluded.source_name,
                    source_endpoint = excluded.source_endpoint
                """,
                params,
            )
            row = self._conn.execute(
                """SELECT price_id FROM mandi_prices
                   WHERE market_id=? AND crop_id=? AND variety=? AND grade=?
                     AND arrival_date=? AND source_type=? AND source_identifier=?""",
                (price.market_id, price.crop_id, price.variety, price.grade,
                 price.arrival_date_iso, _SOURCE_TYPE, price.source_identifier),
            ).fetchone()
        return int(row["price_id"]) if row else None

    def upsert_many(
        self,
        prices: list[NormalizedMandiPrice],
        *,
        actor: AuthorizationContext | None = None,
    ) -> list[int]:
        """Upsert a batch of prices; returns list of inserted rowids (None values excluded)."""
        require_permission(
            actor or self._actor,
            Permission.MARKET_WEATHER_FETCH,
            conn=self._conn,
        )
        inserted: list[int] = []
        for price in prices:
            rowid = self.upsert(price, actor=actor)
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
        variety: str | None = None,
        now_utc: datetime | None = None,
    ) -> NormalizedMandiPrice | None:
        """Return the most recent valid observed price for a market/crop pair.

        Returns None when no record exists. If ``variety`` is omitted and multiple
        varieties share the latest source arrival date, raises rather than
        selecting one arbitrarily. Freshness is classified from source arrival_date.

        Only ``observed_agmarknet_api`` records are returned (not
        user buyer quotes, which have different freshness semantics).
        """
        if now_utc is None:
            now_utc = _now_utc()

        def _query_for_grade(requested_grade: str):
            ph = "%s" if is_postgres_connection(self._conn) else "?"
            params: list[object] = [market_id, crop_id, requested_grade, _SOURCE_TYPE]
            variety_clause = ""
            if variety is not None:
                variety_clause = f" AND variety = {ph}"
                params.append(variety)
            return self._conn.execute(
                f"""
                SELECT
                    market_id, crop_id, variety, grade, arrival_date,
                    min_price_inr_per_kg, modal_price_inr_per_kg,
                    max_price_inr_per_kg, fetched_at,
                    min_price_inr_per_quintal, modal_price_inr_per_quintal,
                    max_price_inr_per_quintal, price_unit_raw,
                    source_name, source_identifier, source_endpoint
                FROM mandi_prices
                WHERE market_id = {ph}
                  AND crop_id = {ph}
                  AND grade = {ph}
                  AND source_type = {ph}{variety_clause}
                ORDER BY arrival_date DESC, fetched_at DESC
                LIMIT 2
                """,
                params,
            ).fetchall()

        rows = _query_for_grade(grade)
        # AGMARKNET 2.0 does not publish grade. Preserve that fact in storage
        # and allow the optimizer's default FAQ request to use an explicitly
        # ungraded observation only when no FAQ-grade record exists.
        if not rows and grade == "FAQ":
            rows = _query_for_grade("Not reported")

        if not rows:
            return None
        if variety is None and len(rows) > 1:
            first, second = rows[0], rows[1]
            if first["arrival_date"] == second["arrival_date"] and first["variety"] != second["variety"]:
                raise MarketPriceUnavailableError(
                    f"Multiple varieties have equally recent prices for market_id={market_id!r}, "
                    f"crop_id={crop_id!r}, grade={grade!r}. Specify a variety; "
                    "the optimizer must not choose an arbitrary variety."
                )
        row = rows[0]
        fetched_at = _parse_fetched_at(row["fetched_at"])
        freshness = _classify_freshness(
            row["arrival_date"],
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
            min_price_inr_per_quintal=row["min_price_inr_per_quintal"],
            max_price_inr_per_quintal=row["max_price_inr_per_quintal"],
            modal_price_inr_per_quintal=row["modal_price_inr_per_quintal"],
            price_unit_raw=row["price_unit_raw"] or "unknown_legacy_unit",
            source_name=row["source_name"] or DATA_GOV_IN_SOURCE_NAME,
            resource_id=(row["source_identifier"] or DATA_GOV_IN_RESOURCE_ID),
            source_identifier=(row["source_identifier"] or DATA_GOV_IN_RESOURCE_ID),
            source_endpoint=row["source_endpoint"] or "",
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
            price.arrival_date_iso,
            now_utc=now_utc,
            fresh_ttl_hours=self._fresh_ttl_hours,
            stale_ttl_hours=self._stale_ttl_hours,
        )

    def list_latest_observations(
        self,
        *,
        crop_id: str,
        market_ids: list[str] | None = None,
        now_utc: datetime | None = None,
    ) -> list[dict[str, object]]:
        """List the latest stored observation per (market_id, variety, grade) for a crop."""
        if now_utc is None:
            now_utc = _now_utc()
        ph = "%s" if is_postgres_connection(self._conn) else "?"
        params: list[object] = [crop_id, _SOURCE_TYPE]
        market_clause = ""
        if market_ids:
            placeholders = ", ".join(ph for _ in market_ids)
            market_clause = f" AND p.market_id IN ({placeholders})"
            params.extend(market_ids)
        rows = self._conn.execute(
            f"""
            SELECT
                p.market_id,
                m.market_name,
                m.district,
                m.state,
                p.variety,
                p.grade,
                p.arrival_date,
                p.modal_price_inr_per_quintal,
                p.modal_price_inr_per_kg,
                p.price_unit_raw,
                p.source_name,
                p.fetched_at
            FROM mandi_prices p
            JOIN market_locations m ON m.market_id = p.market_id
            WHERE p.crop_id = {ph}
              AND p.source_type = {ph}
              AND m.is_verified = 1{market_clause}
            ORDER BY p.arrival_date DESC, p.fetched_at DESC, m.market_name ASC, p.variety ASC
            """,
            params,
        ).fetchall()
        seen: set[tuple[str, str, str]] = set()
        results: list[dict[str, object]] = []
        for row in rows:
            key = (str(row["market_id"]), str(row["variety"]), str(row["grade"]))
            if key in seen:
                continue
            seen.add(key)
            freshness = _classify_freshness(
                str(row["arrival_date"]),
                now_utc=now_utc,
                fresh_ttl_hours=self._fresh_ttl_hours,
                stale_ttl_hours=self._stale_ttl_hours,
            )
            results.append(
                {
                    "market_id": str(row["market_id"]),
                    "market_name": str(row["market_name"]),
                    "district": str(row["district"]),
                    "state": str(row["state"]),
                    "variety": str(row["variety"]),
                    "grade": str(row["grade"]),
                    "arrival_date": str(row["arrival_date"]),
                    "modal_price_inr_per_quintal": row["modal_price_inr_per_quintal"],
                    "modal_price_inr_per_kg": float(row["modal_price_inr_per_kg"]),
                    "price_unit_raw": str(row["price_unit_raw"] or "Rs./Quintal"),
                    "source_name": str(row["source_name"] or DATA_GOV_IN_SOURCE_NAME),
                    "fetched_at": str(row["fetched_at"]),
                    "freshness_status": freshness,
                    "is_historical": freshness == "stale",
                }
            )
        return results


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
