"""HTTP client for the data.gov.in AGMARKNET mandi price API.

Architecture V2.1.4 — Milestone 5.

Authentication
--------------
Requires a DATA_GOV_IN_API_KEY passed at construction time (loaded from
environment by AppConfig).  The key is never logged, printed, or stored.

Pagination
----------
The API uses offset/limit pagination.  This client fetches pages until fewer
records than ``limit`` are returned or ``max_records`` is reached.

Retry policy
------------
HTTP 429, 500, 502, 503, 504 trigger a bounded exponential-backoff retry up to
``max_retries`` times.  401 / 403 raise immediately (non-retryable).
"""

from __future__ import annotations

import os
import time
from urllib.parse import quote, quote_plus
from collections.abc import Callable
from dataclasses import dataclass, field

import requests

from harvestshield.integrations.market_prices.exceptions import (
    MarketPriceApiError,
    MarketPriceAuthError,
    MarketPriceRateLimitError,
    MarketPriceTimeoutError,
    MarketPriceValidationError,
)
from harvestshield.integrations.market_prices.models import (
    DATA_GOV_IN_RESOURCE_ID,
    RawMandiRecord,
)

_DATA_GOV_BASE_URL = os.environ.get(
    "DATA_GOV_IN_API_BASE_URL",
    f"https://api.data.gov.in/resource/{DATA_GOV_IN_RESOURCE_ID}",
).strip()

_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
_REQUIRED_FIELDS: tuple[str, ...] = (
    "state",
    "district",
    "market",
    "commodity",
    "arrival_date",
    "modal_price",
)


@dataclass(frozen=True, slots=True)
class DataGovClientConfig:
    """Configurable API endpoint, timeout, and retry settings.

    Parameters
    ----------
    api_key:
        DATA_GOV_IN_API_KEY — required, never stored in logs or repr.
    base_url:
        Override for the API endpoint (used in tests to point at a mock server).
    timeout_seconds:
        Per-request connect+read timeout in seconds.
    max_retries:
        Maximum number of retry attempts for retryable failures (>= 0).
    backoff_seconds:
        Base backoff interval; each retry waits backoff * 2^attempt seconds.
    page_limit:
        Records per API page (max accepted by data.gov.in is 100).
    max_records:
        Hard ceiling on total records fetched across all pages (safety limit).
    """

    api_key: str = field(repr=False)
    base_url: str = _DATA_GOV_BASE_URL
    timeout_seconds: float = 10.0
    max_retries: int = 2
    backoff_seconds: float = 1.0
    page_limit: int = 100
    max_records: int = 5_000

    def __post_init__(self) -> None:
        if not self.api_key or not self.api_key.strip():
            raise ValueError(
                "DataGovClientConfig.api_key must be a non-empty string. "
                "Set DATA_GOV_IN_API_KEY in your environment."
            )
        if self.timeout_seconds <= 0.0:
            raise ValueError("timeout_seconds must be > 0")
        if self.max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        if self.backoff_seconds < 0.0:
            raise ValueError("backoff_seconds must be >= 0")
        if not (1 <= self.page_limit <= 100):
            raise ValueError("page_limit must be in [1, 100]")
        if self.max_records < 1:
            raise ValueError("max_records must be >= 1")


class DataGovMandiClient:
    """HTTP client for the data.gov.in AGMARKNET mandi price API.

    The ``_sleep_fn`` parameter is injectable for testing (avoids real sleeps).
    """

    def __init__(
        self,
        config: DataGovClientConfig,
        *,
        session: requests.Session | None = None,
        _sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self._config = config
        self._session = session or requests.Session()
        self._sleep = _sleep_fn or time.sleep

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def fetch_prices(
        self,
        *,
        commodity: str | None = None,
        state: str | None = None,
        district: str | None = None,
        market: str | None = None,
    ) -> list[RawMandiRecord]:
        """Fetch all matching mandi price records up to ``max_records``.

        Parameters are combined as AND filters via the data.gov.in API query
        syntax.  All parameters are optional; omit to fetch the full dataset
        (subject to ``max_records``).

        Returns
        -------
        list[RawMandiRecord]
            Validated raw records; may be empty if no data matches.

        Raises
        ------
        MarketPriceAuthError
            On HTTP 401 or 403.
        MarketPriceRateLimitError
            On HTTP 429 after all retries.
        MarketPriceTimeoutError
            On request timeout after all retries.
        MarketPriceApiError
            On other HTTP or connection errors.
        MarketPriceValidationError
            On invalid JSON or structurally malformed response.
        """
        all_records: list[RawMandiRecord] = []
        offset = 0

        while True:
            page = self._fetch_page(
                commodity=commodity,
                state=state,
                district=district,
                market=market,
                offset=offset,
                limit=self._config.page_limit,
            )
            all_records.extend(page)

            if len(page) < self._config.page_limit:
                break
            if len(all_records) >= self._config.max_records:
                break
            offset += self._config.page_limit

        return all_records[: self._config.max_records]

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _fetch_page(
        self,
        *,
        commodity: str | None,
        state: str | None,
        district: str | None,
        market: str | None,
        offset: int,
        limit: int,
    ) -> list[RawMandiRecord]:
        params: dict[str, str | int] = {
            "api-key": self._config.api_key,
            "format": "json",
            "offset": offset,
            "limit": limit,
        }
        # Build filter string
        filters: list[str] = []
        if commodity:
            filters.append(f"commodity:{commodity}")
        if state:
            filters.append(f"state:{state}")
        if district:
            filters.append(f"district:{district}")
        if market:
            filters.append(f"market:{market}")
        # data.gov.in filter syntax: filters[field]=value as separate params.
        for filt in filters:
            fname, fval = filt.split(":", 1)
            params[f"filters[{fname}]"] = fval

        raw_json = self._get_with_retry(params)
        return self._parse_records(raw_json)

    def _get_with_retry(self, params: dict[str, str | int]) -> dict:
        last_exc: Exception | None = None
        for attempt in range(self._config.max_retries + 1):
            if attempt > 0:
                wait = self._config.backoff_seconds * (2 ** (attempt - 1))
                self._sleep(wait)
            try:
                resp = self._session.get(
                    self._config.base_url,
                    params=params,
                    timeout=self._config.timeout_seconds,
                )
            except requests.Timeout as exc:
                last_exc = MarketPriceTimeoutError(
                    f"data.gov.in request timed out after {self._config.timeout_seconds}s "
                    f"(attempt {attempt + 1}/{self._config.max_retries + 1})"
                )
                continue
            except requests.ConnectionError as exc:
                safe_error = self._redact_secret(str(exc))
                last_exc = MarketPriceApiError(
                    f"data.gov.in connection error: {safe_error} "
                    f"(attempt {attempt + 1}/{self._config.max_retries + 1})"
                )
                continue

            if resp.status_code in (401, 403):
                raise MarketPriceAuthError(
                    f"data.gov.in authentication failed (HTTP {resp.status_code}). "
                    "Check DATA_GOV_IN_API_KEY."
                )
            if resp.status_code == 429:
                last_exc = MarketPriceRateLimitError(
                    f"data.gov.in rate limit exceeded (HTTP 429) "
                    f"on attempt {attempt + 1}/{self._config.max_retries + 1}."
                )
                continue
            if resp.status_code in _RETRYABLE_STATUS_CODES:
                last_exc = MarketPriceApiError(
                    f"data.gov.in server error (HTTP {resp.status_code}) "
                    f"on attempt {attempt + 1}/{self._config.max_retries + 1}."
                )
                continue
            if not resp.ok:
                safe_body = self._redact_secret(resp.text[:200])
                raise MarketPriceApiError(
                    f"data.gov.in HTTP {resp.status_code}: {safe_body}"
                )

            try:
                return resp.json()
            except ValueError as exc:
                safe_error = self._redact_secret(str(exc))
                raise MarketPriceValidationError(
                    f"data.gov.in returned invalid JSON: {safe_error}"
                ) from exc

        # All retries exhausted
        if isinstance(last_exc, MarketPriceRateLimitError):
            raise last_exc
        if isinstance(last_exc, MarketPriceTimeoutError):
            raise last_exc
        raise last_exc or MarketPriceApiError("Unknown error — all retries exhausted.")

    def _redact_secret(self, value: str) -> str:
        """Remove raw and URL-encoded API-key forms from diagnostic text."""
        safe = value
        for secret_form in {
            self._config.api_key,
            quote(self._config.api_key, safe=""),
            quote_plus(self._config.api_key),
        }:
            if secret_form:
                safe = safe.replace(secret_form, "***REDACTED***")
        return safe

    def _parse_records(self, payload: dict) -> list[RawMandiRecord]:
        """Extract and validate individual mandi records from an API response payload."""
        if not isinstance(payload, dict):
            raise MarketPriceValidationError(
                f"Expected dict at top level of API response, got {type(payload).__name__}."
            )

        if "error" in payload or str(payload.get("status", "")).casefold() == "error":
            # A successful HTTP status does not guarantee a successful API payload.
            # Do not misreport provider-side errors as an ordinary empty result.
            raise MarketPriceValidationError(
                "data.gov.in returned an API error payload."
            )
        if "records" not in payload and "data" not in payload:
            raise MarketPriceValidationError(
                "data.gov.in response is missing the 'records'/'data' array."
            )

        raw_records = payload.get("records", payload.get("data"))
        if raw_records is None:
            raw_records = []
        if not isinstance(raw_records, list):
            raise MarketPriceValidationError(
                f"Expected 'records' to be a list, got {type(raw_records).__name__}."
            )

        result: list[RawMandiRecord] = []
        for idx, record in enumerate(raw_records):
            if not isinstance(record, dict):
                raise MarketPriceValidationError(
                    f"Record [{idx}] is not a dict: {type(record).__name__}."
                )
            parsed = self._parse_one_record(record, idx)
            if parsed is not None:
                result.append(parsed)
        return result

    def _parse_one_record(self, record: dict, idx: int) -> RawMandiRecord | None:
        """Parse a single raw API record dict into a RawMandiRecord.

        Returns None (skips) if required fields are missing, so that one bad
        record does not abort the entire fetch.  Missing required fields are
        not silently substituted with zero.
        """
        # Check required fields
        for req in _REQUIRED_FIELDS:
            if record.get(req) is None and record.get(req.replace("_", " ")) is None:
                # Try alternate spellings used by data.gov.in
                alt_keys = {
                    "arrival_date": ["arrival_date", "arriveddate", "arrived_date"],
                    "modal_price": ["modal_price", "modalprice", "modal price"],
                    "min_price": ["min_price", "minprice", "min price"],
                    "max_price": ["max_price", "maxprice", "max price"],
                }
                found = any(
                    record.get(alt) is not None
                    for alt in alt_keys.get(req, [req])
                )
                if not found and req == "modal_price":
                    # modal_price is strictly required; skip record
                    return None

        def _get(key: str, *alts: str) -> str | None:
            for k in (key, *alts):
                v = record.get(k)
                if v is not None:
                    return str(v).strip() or None
            return None

        def _get_float(key: str, *alts: str) -> float | None:
            for k in (key, *alts):
                v = record.get(k)
                if v is not None:
                    raw_value = str(v).strip()
                    if not raw_value:
                        return None
                    try:
                        return float(raw_value)
                    except (ValueError, TypeError) as exc:
                        # A malformed supplied bound is not the same as an
                        # omitted bound; reject the response instead of
                        # silently weakening price-range validation.
                        raise MarketPriceValidationError(
                            f"Record [{idx}] has an invalid numeric value for {k!r}."
                        ) from exc
            return None

        state = _get("state", "State")
        district = _get("district", "District")
        market = _get("market", "Market")
        commodity = _get("commodity", "Commodity")
        arrival_date = _get(
            "arrival_date", "arriveddate", "arrived_date", "Arrival Date"
        )
        modal_price_raw = _get_float("modal_price", "modalprice", "modal price", "Modal Price")

        if not all([state, district, market, commodity, arrival_date]):
            return None
        if modal_price_raw is None:
            return None

        variety = _get("variety", "Variety") or "Other"
        grade = _get("grade", "Grade") or "FAQ"
        min_price_raw = _get_float("min_price", "minprice", "min price", "Min Price")
        max_price_raw = _get_float("max_price", "maxprice", "max price", "Max Price")

        return RawMandiRecord(
            state=state,          # type: ignore[arg-type]
            district=district,    # type: ignore[arg-type]
            market=market,        # type: ignore[arg-type]
            commodity=commodity,  # type: ignore[arg-type]
            variety=variety,
            grade=grade,
            arrival_date=arrival_date,  # type: ignore[arg-type]
            min_price=min_price_raw,
            max_price=max_price_raw,
            modal_price=modal_price_raw,
        )
