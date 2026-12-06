"""Read-only client for the public AGMARKNET 2.0 last-week price endpoint.

This adapter is deliberately separate from the legacy data.gov.in client.
It only uses the public filter catalogue and public last-week endpoint; it
does not call authentication, CAPTCHA-gated, or private endpoints.

The API returns one modal-price observation per date and variety in
Rs./Quintal. NR and other non-numeric values are omitted, never imputed.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import math
import re
import time
from typing import Any
from urllib.parse import urljoin

import requests

from harvestshield.integrations.market_prices.exceptions import (
    MarketPriceApiError,
    MarketPriceAuthError,
    MarketPriceRateLimitError,
    MarketPriceTimeoutError,
    MarketPriceValidationError,
)

AGMARKNET_V2_BASE_URL = "https://api.agmarknet.gov.in/v1/"
AGMARKNET_V2_SOURCE_NAME = (
    "AGMARKNET 2.0 public prices-and-arrivals market-price lastweek endpoint"
)
AGMARKNET_V2_PRICE_UNIT = "Rs./Quintal"

_DEFAULT_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://agmarknet.gov.in",
    "Referer": "https://agmarknet.gov.in/",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/135.0.0.0 Safari/537.36"
    ),
}
_DATE_KEY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_UNAVAILABLE_TOKENS = frozenset({"", "nr", "na", "n/a", "null", "-", "none"})
_SUPPORTED_UNIT_DIVISORS: dict[str, float] = {
    "rs./quintal": 100.0,
}


@dataclass(frozen=True)
class AgmarknetV2Market:
    market_id: int
    market_name: str
    state_id: int
    state_name: str
    district_id: int | None = None
    district_name: str | None = None


@dataclass(frozen=True)
class AgmarknetV2PriceObservation:
    """One observed modal price for a single date and variety."""

    state: str
    district: str
    market: str
    market_id: int
    commodity: str
    commodity_id: int
    variety: str
    arrival_date: date
    modal_price_inr_per_quintal: float
    modal_price_inr_per_kg: float
    price_unit_raw: str
    source_name: str = AGMARKNET_V2_SOURCE_NAME
    source_endpoint: str = (
        "prices-and-arrivals/market-price/lastweek"
    )


class AgmarknetV2Client:
    """Fetch and parse public AGMARKNET 2.0 last-week modal-price observations.

    Market and commodity IDs are always resolved from the live filter
    catalogue. Names must match exactly (case-insensitive) to avoid silently
    choosing a similarly named market or commodity.
    """

    def __init__(
        self,
        *,
        base_url: str = AGMARKNET_V2_BASE_URL,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        backoff_seconds: float = 0.5,
        session: requests.Session | None = None,
        sleep_fn=time.sleep,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be greater than zero")
        if max_retries < 0:
            raise ValueError("max_retries cannot be negative")
        if backoff_seconds < 0:
            raise ValueError("backoff_seconds cannot be negative")
        self.base_url = base_url.rstrip("/") + "/"
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.backoff_seconds = backoff_seconds
        self.session = session or requests.Session()
        self.sleep_fn = sleep_fn
        self.session.headers.update(_DEFAULT_HEADERS)
        self.last_fetch_notes: list[str] = []

    def _get_json(self, path: str, *, params: dict[str, Any] | None = None) -> dict:
        url = urljoin(self.base_url, path)
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = self.session.get(
                    url, params=params, timeout=self.timeout_seconds
                )
            except requests.Timeout as exc:
                last_error = exc
                if attempt < self.max_retries:
                    self.sleep_fn(self.backoff_seconds * (attempt + 1))
                    continue
                raise MarketPriceTimeoutError(
                    f"AGMARKNET 2.0 request timed out after {attempt + 1} attempt(s)."
                ) from exc
            except requests.RequestException as exc:
                last_error = exc
                if attempt < self.max_retries:
                    self.sleep_fn(self.backoff_seconds * (attempt + 1))
                    continue
                raise MarketPriceApiError(
                    f"AGMARKNET 2.0 network request failed ({type(exc).__name__})."
                ) from exc

            status = response.status_code
            if status in (401, 403):
                raise MarketPriceAuthError(
                    f"AGMARKNET 2.0 returned HTTP {status}."
                )
            if status == 429:
                if attempt < self.max_retries:
                    self.sleep_fn(self.backoff_seconds * (attempt + 1))
                    continue
                raise MarketPriceRateLimitError(
                    "AGMARKNET 2.0 rate limit (HTTP 429) persisted after retries."
                )
            if status >= 500 and attempt < self.max_retries:
                self.sleep_fn(self.backoff_seconds * (attempt + 1))
                continue
            if status < 200 or status >= 300:
                raise MarketPriceApiError(
                    f"AGMARKNET 2.0 returned HTTP {status}."
                )
            try:
                payload = response.json()
            except (ValueError, requests.JSONDecodeError) as exc:
                raise MarketPriceValidationError(
                    "AGMARKNET 2.0 returned invalid JSON."
                ) from exc
            if not isinstance(payload, dict):
                raise MarketPriceValidationError(
                    "AGMARKNET 2.0 response must be a JSON object."
                )
            return payload

        raise MarketPriceApiError("AGMARKNET 2.0 request failed.") from last_error

    @staticmethod
    def _catalogue_rows(data: dict, key: str) -> list[dict]:
        rows = data.get(key)
        if not isinstance(rows, list):
            raise MarketPriceValidationError(
                f"AGMARKNET filter catalogue is missing list field {key!r}."
            )
        return [row for row in rows if isinstance(row, dict)]

    def fetch_filter_catalogue(self) -> dict[str, list[dict]]:
        """Return validated commodity/state/district/market catalogue rows."""
        payload = self._get_json("daily-price-arrival/filters")
        if payload.get("status") is not True:
            raise MarketPriceValidationError(
                "AGMARKNET filter catalogue did not report status=true."
            )
        data = payload.get("data")
        if not isinstance(data, dict):
            raise MarketPriceValidationError(
                "AGMARKNET filter catalogue data must be an object."
            )
        keys = ("cmdt_data", "state_data", "district_data", "market_data")
        return {key: self._catalogue_rows(data, key) for key in keys}

    @staticmethod
    def _exact_match(rows: list[dict], field: str, wanted: str, label: str) -> dict:
        needle = wanted.strip().casefold()
        matches = [
            row for row in rows
            if str(row.get(field, "")).strip().casefold() == needle
        ]
        if not matches:
            raise MarketPriceValidationError(
                f"{label} {wanted!r} was not found as an exact catalogue match."
            )
        if len(matches) > 1:
            raise MarketPriceValidationError(
                f"{label} {wanted!r} is ambiguous in the live catalogue."
            )
        return matches[0]

    def resolve_market(
        self, *, state_name: str, market_name: str, commodity_name: str
    ) -> tuple[AgmarknetV2Market, dict]:
        catalogue = self.fetch_filter_catalogue()
        state = self._exact_match(
            catalogue["state_data"], "state_name", state_name, "State"
        )
        commodity = self._exact_match(
            catalogue["cmdt_data"], "cmdt_name", commodity_name, "Commodity"
        )
        state_id = int(state["state_id"])
        market_rows = [
            row for row in catalogue["market_data"]
            if str(row.get("state_id")) == str(state_id)
            and row.get("id") is not None
            and str(row.get("mkt_name", "")).casefold() != "all markets"
        ]
        market = self._exact_match(
            market_rows, "mkt_name", market_name, "Market"
        )
        district_rows = [
            row for row in catalogue["district_data"]
            if str(row.get("id")) == str(market.get("district_id"))
        ]
        district_name = (
            str(district_rows[0].get("district_name"))
            if len(district_rows) == 1 else None
        )
        resolved = AgmarknetV2Market(
            market_id=int(market["id"]),
            market_name=str(market["mkt_name"]),
            state_id=state_id,
            state_name=str(state["state_name"]),
            district_id=(
                int(market["district_id"])
                if market.get("district_id") is not None else None
            ),
            district_name=district_name,
        )
        return resolved, commodity

    def fetch_last_week_prices(
        self, *, state_name: str, market_name: str, commodity_name: str
    ) -> list[AgmarknetV2PriceObservation]:
        market, commodity = self.resolve_market(
            state_name=state_name,
            market_name=market_name,
            commodity_name=commodity_name,
        )
        payload = self._get_json(
            "prices-and-arrivals/market-price/lastweek",
            params={
                "marketId": market.market_id,
                "stateId": market.state_id,
                "commodityId": int(commodity["cmdt_id"]),
                "includeExcel": "false",
            },
        )
        if payload.get("success") is not True:
            raise MarketPriceValidationError(
                "AGMARKNET price endpoint did not report success=true."
            )
        records = payload.get("data")
        if not isinstance(records, list):
            raise MarketPriceValidationError(
                "AGMARKNET price endpoint data must be a list."
            )

        self.last_fetch_notes = []
        observations: list[AgmarknetV2PriceObservation] = []
        for row_index, row in enumerate(records):
            if not isinstance(row, dict):
                raise MarketPriceValidationError(
                    f"AGMARKNET price row {row_index} is not an object."
                )
            variety = str(row.get("variety", "")).strip()
            raw_unit = row.get("unitOfPrice")
            unit = str(raw_unit).strip() if raw_unit is not None else ""
            unit_key = unit.casefold()
            if raw_unit is None or unit_key in _UNAVAILABLE_TOKENS:
                has_numeric = any(
                    _DATE_KEY.fullmatch(str(k))
                    and v is not None
                    and str(v).strip().casefold() not in _UNAVAILABLE_TOKENS
                    for k, v in row.items()
                )
                reason = (
                    f"Skipped row {row_index} (variety={variety or 'unknown'!r}): "
                    f"price unit is unavailable/ambiguous ({unit or 'missing'!r}); "
                    "refusing to assume Rs./Quintal."
                    if has_numeric
                    else f"Skipped row {row_index} (variety={variety or 'unknown'!r}): "
                    f"AGMARKNET reported unitOfPrice={unit or 'missing'!r} with no reported prices."
                )
                self.last_fetch_notes.append(reason)
                continue
            divisor = _SUPPORTED_UNIT_DIVISORS.get(unit_key)
            if divisor is None:
                raise MarketPriceValidationError(
                    f"Unsupported AGMARKNET price unit {unit!r}; "
                    f"expected {AGMARKNET_V2_PRICE_UNIT!r}."
                )
            if not variety:
                raise MarketPriceValidationError(
                    f"AGMARKNET price row {row_index} is missing variety."
                )
            for key, raw_value in row.items():
                if not _DATE_KEY.fullmatch(str(key)):
                    continue
                try:
                    observation_date = date.fromisoformat(key)
                except ValueError as exc:
                    raise MarketPriceValidationError(
                        f"Invalid date column {key!r} in AGMARKNET response."
                    ) from exc
                if raw_value is None or str(raw_value).strip().casefold() in _UNAVAILABLE_TOKENS:
                    continue
                try:
                    price_quintal = float(raw_value)
                except (TypeError, ValueError) as exc:
                    raise MarketPriceValidationError(
                        f"Non-numeric price {raw_value!r} for {key}."
                    ) from exc
                if not math.isfinite(price_quintal) or price_quintal <= 0:
                    continue
                observations.append(
                    AgmarknetV2PriceObservation(
                        state=market.state_name,
                        district=market.district_name or "",
                        market=market.market_name,
                        market_id=market.market_id,
                        commodity=str(commodity["cmdt_name"]),
                        commodity_id=int(commodity["cmdt_id"]),
                        variety=variety,
                        arrival_date=observation_date,
                        modal_price_inr_per_quintal=price_quintal,
                        modal_price_inr_per_kg=price_quintal / divisor,
                        price_unit_raw=unit,
                    )
                )
        return observations
