"""Milestone 5 — AGMARKNET Market Price Integration Tests.

Architecture V2.1.4.

All HTTP calls are mocked — no live API key or network access required.
Tests cover:
  - Successful fetch, empty response, pagination
  - Auth failure (401/403), rate limit (429), server errors, timeout
  - Invalid JSON, missing fields, missing modal price
  - Price validation (zero modal, range violations, negative)
  - Unit conversion (INR/quintal → INR/kg)
  - Commodity mapping (matched, ambiguous, unmatched)
  - Arrival date parsing (DD/MM/YYYY → ISO)
  - Database persistence and duplicate prevention (INSERT OR IGNORE)
  - Freshness classification (fresh / usable / stale)
  - Optimizer integration (get_market_price_for_optimizer)
  - Missing-price and stale-price safety (raises, never fabricates)
  - Regression: all M1–M4 tables still present after M5 schema init
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
import requests

from authz_test_utils import create_test_context
from harvestshield.authz import Role
from harvestshield.db.schema import initialize_database
from harvestshield.integrations.market_prices.data_gov_client import (
    DataGovClientConfig,
    DataGovMandiClient,
)
from harvestshield.integrations.market_prices.exceptions import (
    MarketPriceAuthError,
    MarketPriceRateLimitError,
    MarketPriceStaleError,
    MarketPriceTimeoutError,
    MarketPriceUnavailableError,
    MarketPriceValidationError,
)
from harvestshield.integrations.market_prices.models import (
    CROP_TO_AGMARKNET_COMMODITIES,
    QUINTAL_TO_KG_DIVISOR,
    NormalizedMandiPrice,
    RawMandiRecord,
)
from harvestshield.integrations.market_prices.normalizer import (
    normalise_record,
    _parse_arrival_date,
    _validate_prices,
    _resolve_commodity_mapping,
)
from harvestshield.integrations.market_prices.repository import (
    MandiPriceRepository,
    _classify_freshness,
)
from harvestshield.integrations.market_prices.service import MandiPriceService

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

_FAKE_API_KEY = "test-api-key-do-not-use"  # noqa: S105 — test only


def _make_client(
    *,
    session: MagicMock | None = None,
    sleep_fn=None,
    page_limit: int = 100,
    max_records: int = 5000,
    max_retries: int = 2,
    base_url: str = "https://mock.example.com/api",
) -> DataGovMandiClient:
    cfg = DataGovClientConfig(
        api_key=_FAKE_API_KEY,
        base_url=base_url,
        timeout_seconds=1.0,
        max_retries=max_retries,
        backoff_seconds=0.0,
        page_limit=page_limit,
        max_records=max_records,
    )
    return DataGovMandiClient(cfg, session=session or MagicMock(), _sleep_fn=sleep_fn or (lambda _: None))


def _mock_response(status_code: int, json_body=None, raise_timeout=False) -> MagicMock:
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status_code
    resp.ok = status_code < 400
    resp.text = str(json_body or "")[:200]
    if raise_timeout:
        resp.json.side_effect = requests.Timeout()
    elif json_body is not None:
        resp.json.return_value = json_body
    else:
        resp.json.return_value = {"records": []}
    return resp


def _make_api_record(
    *,
    state: str = "Maharashtra",
    district: str = "Pune",
    market: str = "Pune",
    commodity: str = "Tomato",
    variety: str = "Local",
    grade: str = "FAQ",
    arrival_date: str = "29/11/2026",
    min_price: float = 500.0,
    max_price: float = 1500.0,
    modal_price: float = 1000.0,
) -> dict:
    return {
        "state": state,
        "district": district,
        "market": market,
        "commodity": commodity,
        "variety": variety,
        "grade": grade,
        "arrival_date": arrival_date,
        "min_price": min_price,
        "max_price": max_price,
        "modal_price": modal_price,
    }


def _fresh_conn() -> sqlite3.Connection:
    conn = initialize_database(":memory:")
    return conn


def _seed_market_and_crop(conn: sqlite3.Connection) -> None:
    """Insert minimal market_locations and crop_profiles rows for FK tests."""
    conn.execute(
        """
        INSERT OR IGNORE INTO crop_profiles
            (crop_id, common_name, agmarknet_commodity_name, category,
             ethylene_profile, default_packaging_type, default_pack_cost_per_kg)
        VALUES ('tomato_firm_ripe', 'Tomato (Firm Ripe)', 'Tomato',
                'vegetable', 'producer', 'crate', 1.5)
        """
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO crop_profiles
            (crop_id, common_name, agmarknet_commodity_name, category,
             ethylene_profile, default_packaging_type, default_pack_cost_per_kg)
        VALUES ('spinach_fresh_leafy', 'Spinach (Fresh Leafy)', 'Spinach',
                'leafy', 'neutral', 'crate', 1.0)
        """
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO market_locations
            (market_id, market_name, agmarknet_market_name, district, state,
             latitude, longitude, default_commission_pct, default_cess_pct)
        VALUES ('mkt_pune', 'Pune APMC', 'Pune', 'Pune', 'Maharashtra',
                18.52, 73.86, 6.0, 1.0)
        """
    )
    conn.commit()


def _authorized_repository(conn: sqlite3.Connection, **kwargs) -> MandiPriceRepository:
    actor = create_test_context(
        conn, username="market_price_test_operator", role=Role.OPERATOR
    )
    return MandiPriceRepository(conn, actor=actor, **kwargs)


# ===========================================================================
# TEST CLASS 1: Client — success, empty response, pagination
# ===========================================================================


class TestClientSuccessAndPagination:
    def test_successful_single_page(self) -> None:
        """Client parses a single-page API response correctly."""
        session = MagicMock()
        session.get.return_value = _mock_response(200, {
            "records": [_make_api_record()]
        })
        client = _make_client(session=session)
        records = client.fetch_prices(commodity="Tomato")

        assert len(records) == 1
        r = records[0]
        assert r.commodity == "Tomato"
        assert r.state == "Maharashtra"
        assert r.modal_price == 1000.0
        assert r.min_price == 500.0
        assert r.max_price == 1500.0

    def test_empty_records_list(self) -> None:
        """Client returns empty list when API returns empty records."""
        session = MagicMock()
        session.get.return_value = _mock_response(200, {"records": []})
        client = _make_client(session=session)
        records = client.fetch_prices(commodity="Mango")
        assert records == []

    def test_pagination_fetches_multiple_pages(self) -> None:
        """Client fetches pages until fewer than page_limit records returned."""
        page1 = {"records": [_make_api_record()] * 2}
        page2 = {"records": [_make_api_record(commodity="Onion")] * 1}

        session = MagicMock()
        session.get.side_effect = [
            _mock_response(200, page1),
            _mock_response(200, page2),
        ]
        client = _make_client(session=session, page_limit=2)
        records = client.fetch_prices()

        # page1 full (2), page2 partial (1) → stop
        assert len(records) == 3
        assert session.get.call_count == 2

    def test_max_records_ceiling_respected(self) -> None:
        """Client stops at max_records even if pages keep returning full results."""
        full_page = {"records": [_make_api_record()] * 3}
        session = MagicMock()
        session.get.return_value = _mock_response(200, full_page)

        client = _make_client(session=session, page_limit=3, max_records=5)
        records = client.fetch_prices()

        assert len(records) == 5

    def test_records_key_or_data_key_accepted(self) -> None:
        """Client accepts both 'records' and 'data' as the records array key."""
        session = MagicMock()
        session.get.return_value = _mock_response(200, {
            "data": [_make_api_record(commodity="Spinach")]
        })
        client = _make_client(session=session)
        records = client.fetch_prices()
        assert len(records) == 1
        assert records[0].commodity == "Spinach"

    def test_missing_modal_price_record_skipped(self) -> None:
        """Records with missing modal_price are silently skipped (not raised)."""
        bad = _make_api_record()
        bad.pop("modal_price")
        good = _make_api_record(modal_price=800.0)

        session = MagicMock()
        session.get.return_value = _mock_response(200, {"records": [bad, good]})
        client = _make_client(session=session)
        records = client.fetch_prices()
        assert len(records) == 1
        assert records[0].modal_price == 800.0

    def test_success_http_with_api_error_payload_is_rejected(self) -> None:
        session = MagicMock()
        session.get.return_value = _mock_response(200, {
            "error": "Invalid API key"
        })
        client = _make_client(session=session)
        with pytest.raises(MarketPriceValidationError, match="API error payload"):
            client.fetch_prices()

    @pytest.mark.parametrize("field", ["min_price", "max_price", "modal_price"])
    def test_malformed_supplied_price_is_rejected_not_treated_as_missing(
        self, field: str
    ) -> None:
        record = _make_api_record()
        record[field] = "not-a-number"
        session = MagicMock()
        session.get.return_value = _mock_response(200, {"records": [record]})
        client = _make_client(session=session)
        with pytest.raises(MarketPriceValidationError, match="invalid numeric value"):
            client.fetch_prices()

    def test_blank_optional_price_bound_remains_missing(self) -> None:
        record = _make_api_record()
        record["min_price"] = ""
        session = MagicMock()
        session.get.return_value = _mock_response(200, {"records": [record]})
        client = _make_client(session=session)
        records = client.fetch_prices()
        assert len(records) == 1
        assert records[0].min_price is None


# ===========================================================================
# TEST CLASS 2: Client — error handling
# ===========================================================================


class TestClientErrorHandling:
    def test_auth_401_raises_immediately(self) -> None:
        session = MagicMock()
        session.get.return_value = _mock_response(401)
        client = _make_client(session=session)
        with pytest.raises(MarketPriceAuthError, match="401"):
            client.fetch_prices()
        # No retries on auth failure
        assert session.get.call_count == 1

    def test_auth_403_raises_immediately(self) -> None:
        session = MagicMock()
        session.get.return_value = _mock_response(403)
        client = _make_client(session=session)
        with pytest.raises(MarketPriceAuthError, match="403"):
            client.fetch_prices()
        assert session.get.call_count == 1

    def test_rate_limit_429_retries_then_raises(self) -> None:
        session = MagicMock()
        session.get.return_value = _mock_response(429)
        client = _make_client(session=session, max_retries=2)
        with pytest.raises(MarketPriceRateLimitError):
            client.fetch_prices()
        # 1 initial + 2 retries = 3 attempts
        assert session.get.call_count == 3

    def test_server_500_retries_then_raises(self) -> None:
        session = MagicMock()
        session.get.return_value = _mock_response(500)
        client = _make_client(session=session, max_retries=1)
        from harvestshield.integrations.market_prices.exceptions import MarketPriceApiError
        with pytest.raises(MarketPriceApiError):
            client.fetch_prices()
        assert session.get.call_count == 2

    def test_timeout_retries_then_raises(self) -> None:
        session = MagicMock()
        session.get.side_effect = requests.Timeout("timed out")
        client = _make_client(session=session, max_retries=1)
        with pytest.raises(MarketPriceTimeoutError, match="timed out"):
            client.fetch_prices()
        assert session.get.call_count == 2

    def test_invalid_json_raises_validation_error(self) -> None:
        resp = MagicMock(spec=requests.Response)
        resp.status_code = 200
        resp.ok = True
        resp.text = "not json"
        resp.json.side_effect = ValueError("not JSON")

        session = MagicMock()
        session.get.return_value = resp
        client = _make_client(session=session)
        with pytest.raises(MarketPriceValidationError, match="invalid JSON"):
            client.fetch_prices()

    def test_non_dict_top_level_raises_validation_error(self) -> None:
        resp = MagicMock(spec=requests.Response)
        resp.status_code = 200
        resp.ok = True
        resp.json.return_value = ["not", "a", "dict"]

        session = MagicMock()
        session.get.return_value = resp
        client = _make_client(session=session)
        with pytest.raises(MarketPriceValidationError, match="Expected dict"):
            client.fetch_prices()

    def test_retry_success_on_third_attempt(self) -> None:
        """Client succeeds when retryable error clears on the final attempt."""
        session = MagicMock()
        session.get.side_effect = [
            _mock_response(503),
            _mock_response(200, {"records": [_make_api_record()]}),
        ]
        client = _make_client(session=session, max_retries=2)
        records = client.fetch_prices()
        assert len(records) == 1

    def test_connection_error_redacts_api_key(self) -> None:
        from harvestshield.integrations.market_prices.exceptions import MarketPriceApiError

        session = MagicMock()
        session.get.side_effect = requests.ConnectionError(
            "failed request https://api.example/?api-key=test-api-key-do-not-use"
        )
        client = _make_client(session=session, max_retries=0)
        with pytest.raises(MarketPriceApiError) as exc_info:
            client.fetch_prices()
        assert "test-api-key-do-not-use" not in str(exc_info.value)
        assert "***REDACTED***" in str(exc_info.value)

    def test_http_error_body_redacts_api_key(self) -> None:
        from harvestshield.integrations.market_prices.exceptions import MarketPriceApiError

        response = _mock_response(404)
        response.text = "upstream echoed test-api-key-do-not-use"
        session = MagicMock()
        session.get.return_value = response
        client = _make_client(session=session, max_retries=0)
        with pytest.raises(MarketPriceApiError) as exc_info:
            client.fetch_prices()
        assert "test-api-key-do-not-use" not in str(exc_info.value)
        assert "***REDACTED***" in str(exc_info.value)


# ===========================================================================
# TEST CLASS 3: Normalizer — validation, conversion, mapping, date parsing
# ===========================================================================


class TestNormalizer:
    _NOW = datetime(2026, 11, 29, 8, 0, 0, tzinfo=timezone.utc)

    def _raw(self, **kwargs) -> RawMandiRecord:
        defaults = dict(
            state="Maharashtra",
            district="Pune",
            market="Pune",
            commodity="Tomato",
            variety="Local",
            grade="FAQ",
            arrival_date="29/11/2026",
            min_price=500.0,
            max_price=1500.0,
            modal_price=1000.0,
        )
        defaults.update(kwargs)
        return RawMandiRecord(**defaults)

    def test_unit_conversion_correct(self) -> None:
        """INR/quintal divided by 100 to get INR/kg, all values preserved."""
        price = normalise_record(self._raw(), fetch_timestamp_utc=self._NOW)
        assert price is not None
        assert price.modal_price_inr_per_quintal == 1000.0
        assert price.modal_price_inr_per_kg == pytest.approx(10.0)
        assert price.min_price_inr_per_quintal == 500.0
        assert price.min_price_inr_per_kg == pytest.approx(5.0)
        assert price.max_price_inr_per_quintal == 1500.0
        assert price.max_price_inr_per_kg == pytest.approx(15.0)
        assert price.price_unit_raw == "INR/quintal"
        assert price.price_unit_normalised == "INR/kg"

    def test_arrival_date_ddmmyyyy_parsed(self) -> None:
        price = normalise_record(self._raw(arrival_date="29/11/2026"), fetch_timestamp_utc=self._NOW)
        assert price is not None
        assert price.arrival_date_iso == "2026-11-29"
        assert price.arrival_date_raw == "29/11/2026"

    def test_arrival_date_iso_parsed(self) -> None:
        price = normalise_record(self._raw(arrival_date="2026-11-29"), fetch_timestamp_utc=self._NOW)
        assert price is not None
        assert price.arrival_date_iso == "2026-11-29"

    def test_arrival_date_bad_format_returns_none(self) -> None:
        price = normalise_record(self._raw(arrival_date="NOTADATE"), fetch_timestamp_utc=self._NOW)
        assert price is None

    @pytest.mark.parametrize("field,value", [("modal_price", float("nan")), ("modal_price", float("inf")), ("min_price", float("nan")), ("max_price", float("inf"))])
    def test_non_finite_prices_are_rejected(self, field: str, value: float) -> None:
        assert normalise_record(self._raw(**{field: value}), fetch_timestamp_utc=self._NOW) is None

    def test_zero_modal_price_returns_none(self) -> None:
        price = normalise_record(self._raw(modal_price=0.0), fetch_timestamp_utc=self._NOW)
        assert price is None

    def test_missing_modal_price_returns_none(self) -> None:
        price = normalise_record(self._raw(modal_price=None), fetch_timestamp_utc=self._NOW)
        assert price is None

    def test_min_exceeds_modal_returns_none(self) -> None:
        price = normalise_record(self._raw(min_price=2000.0, modal_price=1000.0), fetch_timestamp_utc=self._NOW)
        assert price is None

    def test_max_below_modal_returns_none(self) -> None:
        price = normalise_record(self._raw(max_price=500.0, modal_price=1000.0), fetch_timestamp_utc=self._NOW)
        assert price is None

    def test_commodity_mapping_matched(self) -> None:
        # onion_cured_dry is the only crop that maps to "Onion(Dry)"
        raw = self._raw(commodity="Onion(Dry)")
        price = normalise_record(raw, fetch_timestamp_utc=self._NOW)
        assert price is not None
        assert price.crop_id == "onion_cured_dry"
        assert price.commodity_mapping_status == "matched"

    def test_commodity_mapping_ambiguous(self) -> None:
        # "Tomato" maps to both tomato_firm_ripe and tomato_mature_green
        raw = self._raw(commodity="Tomato")
        price = normalise_record(raw, fetch_timestamp_utc=self._NOW)
        assert price is not None
        assert price.commodity_mapping_status == "ambiguous"
        assert price.crop_id is None

    def test_commodity_mapping_unmatched(self) -> None:
        raw = self._raw(commodity="Wheat")
        price = normalise_record(raw, fetch_timestamp_utc=self._NOW)
        assert price is not None
        assert price.commodity_mapping_status == "unmatched"
        assert price.crop_id is None

    def test_target_crop_id_overrides_ambiguity(self) -> None:
        raw = self._raw(commodity="Tomato")
        price = normalise_record(
            raw,
            fetch_timestamp_utc=self._NOW,
            target_crop_id="tomato_firm_ripe",
        )
        assert price is not None
        assert price.crop_id == "tomato_firm_ripe"
        assert price.commodity_mapping_status == "matched"

    def test_missing_min_max_price_allowed(self) -> None:
        raw = self._raw(min_price=None, max_price=None)
        price = normalise_record(raw, fetch_timestamp_utc=self._NOW)
        assert price is not None
        assert price.min_price_inr_per_kg is None
        assert price.max_price_inr_per_kg is None
        assert price.modal_price_inr_per_kg == pytest.approx(10.0)

    def test_audit_dict_contains_conversion_formula(self) -> None:
        price = normalise_record(
            self._raw(),
            fetch_timestamp_utc=self._NOW,
            target_crop_id="tomato_firm_ripe",
        )
        assert price is not None
        audit = price.to_audit_dict()
        assert audit["conversion_formula"] == "INR/kg = INR/quintal / 100"
        assert audit["price_unit_raw"] == "INR/quintal"
        assert audit["price_unit_normalised"] == "INR/kg"

    def test_validate_prices_zero_modal(self) -> None:
        assert _validate_prices(min_q=0.0, modal_q=0.0, max_q=100.0) == "zero_modal_price"

    def test_validate_prices_range_violated(self) -> None:
        assert _validate_prices(min_q=200.0, modal_q=100.0, max_q=300.0) == "price_range_violated"
        assert _validate_prices(min_q=50.0, modal_q=100.0, max_q=80.0) == "price_range_violated"


# ===========================================================================
# TEST CLASS 4: Repository — persistence, deduplication, freshness
# ===========================================================================


class TestRepository:
    _NOW = datetime(2026, 11, 29, 8, 0, 0, tzinfo=timezone.utc)

    def _make_price(
        self,
        *,
        market_id: str = "mkt_pune",
        crop_id: str = "tomato_firm_ripe",
        modal_quintal: float = 1000.0,
        fetch_timestamp_utc: datetime | None = None,
        grade: str = "FAQ",
    ) -> NormalizedMandiPrice:
        if fetch_timestamp_utc is None:
            fetch_timestamp_utc = self._NOW
        modal_kg = modal_quintal / QUINTAL_TO_KG_DIVISOR
        return NormalizedMandiPrice(
            state="Maharashtra",
            district="Pune",
            agmarknet_market_name="Pune",
            market_id=market_id,
            agmarknet_commodity="Tomato",
            variety="Local",
            grade=grade,
            crop_id=crop_id,
            commodity_mapping_status="matched",
            arrival_date_raw="29/11/2026",
            arrival_date_iso="2026-11-29",
            min_price_inr_per_quintal=500.0,
            max_price_inr_per_quintal=1500.0,
            modal_price_inr_per_quintal=modal_quintal,
            min_price_inr_per_kg=500.0 / 100,
            max_price_inr_per_kg=1500.0 / 100,
            modal_price_inr_per_kg=modal_kg,
            fetch_timestamp_utc=fetch_timestamp_utc,
        )

    def test_upsert_inserts_new_record(self) -> None:
        conn = _fresh_conn()
        _seed_market_and_crop(conn)
        repo = _authorized_repository(conn)
        price = self._make_price()
        rowid = repo.upsert(price)
        assert rowid is not None and rowid > 0
        row = conn.execute(
            "SELECT modal_price_inr_per_quintal, price_unit_raw, "
            "modal_price_inr_per_kg FROM mandi_prices WHERE price_id=?",
            (rowid,),
        ).fetchone()
        assert row["modal_price_inr_per_quintal"] == pytest.approx(1000.0)
        assert row["price_unit_raw"] == "INR/quintal"
        assert row["modal_price_inr_per_kg"] == pytest.approx(10.0)

    def test_duplicate_upsert_refreshes_existing_record(self) -> None:
        conn = _fresh_conn()
        _seed_market_and_crop(conn)
        repo = _authorized_repository(conn)
        price = self._make_price()
        rowid1 = repo.upsert(price)
        updated = NormalizedMandiPrice(
            **{
                **price.model_dump(),
                "modal_price_inr_per_quintal": 1234.567,
                "modal_price_inr_per_kg": 12.34567,
                "fetch_timestamp_utc": self._NOW + timedelta(hours=1),
            }
        )
        rowid2 = repo.upsert(updated)
        assert rowid1 is not None
        assert rowid2 == rowid1

        rows = conn.execute(
            "SELECT COUNT(*) AS n, modal_price_inr_per_quintal, "
            "modal_price_inr_per_kg, fetched_at FROM mandi_prices"
        ).fetchone()
        assert rows["n"] == 1
        assert rows["modal_price_inr_per_quintal"] == pytest.approx(1234.567)
        assert rows["modal_price_inr_per_kg"] == pytest.approx(12.34567)
        assert rows["fetched_at"] == "2026-11-29T09:00:00Z"

    def test_m5_migration_preserves_legacy_rows_and_is_idempotent(self) -> None:
        conn = _fresh_conn()
        _seed_market_and_crop(conn)
        repo = _authorized_repository(conn)
        repo.upsert(self._make_price())
        # Simulate the pre-M5 database schema while retaining the existing row.
        for column in (
            "min_price_inr_per_quintal",
            "modal_price_inr_per_quintal",
            "max_price_inr_per_quintal",
            "price_unit_raw",
        ):
            conn.execute(f"ALTER TABLE mandi_prices DROP COLUMN {column}")
        from harvestshield.db.schema import migrate_database
        applied = migrate_database(conn)
        assert {
            "mandi_prices.min_price_inr_per_quintal",
            "mandi_prices.modal_price_inr_per_quintal",
            "mandi_prices.max_price_inr_per_quintal",
            "mandi_prices.price_unit_raw",
        }.issubset(set(applied))
        row = conn.execute(
            "SELECT modal_price_inr_per_kg, modal_price_inr_per_quintal, "
            "price_unit_raw FROM mandi_prices"
        ).fetchone()
        assert row["modal_price_inr_per_kg"] == pytest.approx(10.0)
        assert row["modal_price_inr_per_quintal"] is None
        assert row["price_unit_raw"] is None
        assert migrate_database(conn) == []

    def test_upsert_persists_missing_optional_min_and_max_prices(self) -> None:
        conn = _fresh_conn()
        _seed_market_and_crop(conn)
        repo = _authorized_repository(conn)
        price = NormalizedMandiPrice(
            **{
                **self._make_price().model_dump(),
                "min_price_inr_per_quintal": None,
                "max_price_inr_per_quintal": None,
                "min_price_inr_per_kg": None,
                "max_price_inr_per_kg": None,
            }
        )
        rowid = repo.upsert(price)
        assert rowid is not None
        row = conn.execute(
            "SELECT min_price_inr_per_kg, max_price_inr_per_kg, "
            "min_price_inr_per_quintal, max_price_inr_per_quintal "
            "FROM mandi_prices WHERE price_id=?",
            (rowid,),
        ).fetchone()
        assert row["min_price_inr_per_kg"] is None
        assert row["max_price_inr_per_kg"] is None
        assert row["min_price_inr_per_quintal"] is None
        assert row["max_price_inr_per_quintal"] is None

    def test_different_grades_stored_separately(self) -> None:
        conn = _fresh_conn()
        _seed_market_and_crop(conn)
        repo = _authorized_repository(conn)
        repo.upsert(self._make_price(grade="FAQ"))
        repo.upsert(self._make_price(grade="A"))
        rows = conn.execute("SELECT COUNT(*) as n FROM mandi_prices").fetchone()
        assert rows["n"] == 2

    def test_get_latest_price_returns_most_recent(self) -> None:
        conn = _fresh_conn()
        _seed_market_and_crop(conn)
        repo = _authorized_repository(conn)

        older = self._make_price(
            modal_quintal=800.0,
            fetch_timestamp_utc=self._NOW - timedelta(hours=5),
        )
        # Different arrival_date to avoid UNIQUE constraint collision
        newer_price = NormalizedMandiPrice(
            **{
                **older.model_dump(),
                "arrival_date_iso": "2026-11-30",
                "arrival_date_raw": "30/11/2026",
                "modal_price_inr_per_quintal": 1200.0,
                "modal_price_inr_per_kg": 12.0,
                "fetch_timestamp_utc": self._NOW,
            }
        )
        repo.upsert(older)
        repo.upsert(newer_price)

        result = repo.get_latest_price(
            market_id="mkt_pune", crop_id="tomato_firm_ripe", now_utc=self._NOW
        )
        assert result is not None
        assert result.modal_price_inr_per_kg == pytest.approx(12.0)

    def test_get_latest_price_returns_none_when_absent(self) -> None:
        conn = _fresh_conn()
        _seed_market_and_crop(conn)
        repo = _authorized_repository(conn)
        result = repo.get_latest_price(market_id="mkt_pune", crop_id="tomato_firm_ripe")
        assert result is None

    def test_freshness_classification_uses_source_arrival_date(self) -> None:
        now = datetime(2026, 11, 29, 18, 30, 0, tzinfo=timezone.utc)
        assert _classify_freshness("2026-11-28", now_utc=now,
            fresh_ttl_hours=48.0, stale_ttl_hours=168.0) == "fresh"

    def test_freshness_classification_usable_after_48_hours(self) -> None:
        now = datetime(2026, 11, 29, 19, 30, 0, tzinfo=timezone.utc)
        assert _classify_freshness("2026-11-28", now_utc=now,
            fresh_ttl_hours=48.0, stale_ttl_hours=168.0) == "usable"

    def test_freshness_classification_stale_after_seven_days(self) -> None:
        now = datetime(2026, 12, 5, 0, 1, 0, tzinfo=timezone.utc)
        assert _classify_freshness("2026-11-28", now_utc=now,
            fresh_ttl_hours=48.0, stale_ttl_hours=168.0) == "stale"

    def test_old_source_record_fetched_just_now_remains_stale(self) -> None:
        now = datetime(2026, 12, 6, 0, 0, 0, tzinfo=timezone.utc)
        assert _classify_freshness("2026-11-28", now_utc=now,
            fresh_ttl_hours=48.0, stale_ttl_hours=168.0) == "stale"

    def test_invalid_or_future_arrival_date_is_invalid(self) -> None:
        now = datetime(2026, 11, 29, 8, 0, 0, tzinfo=timezone.utc)
        assert _classify_freshness("not-a-date", now_utc=now,
            fresh_ttl_hours=48.0, stale_ttl_hours=168.0) == "invalid"
        assert _classify_freshness("2026-12-01", now_utc=now,
            fresh_ttl_hours=48.0, stale_ttl_hours=168.0) == "invalid"

    def test_upsert_without_market_id_or_crop_id_returns_none(self) -> None:
        conn = _fresh_conn()
        repo = _authorized_repository(conn)
        price = NormalizedMandiPrice(
            state="Maharashtra",
            district="Pune",
            agmarknet_market_name="Pune",
            market_id=None,   # FK missing
            agmarknet_commodity="Tomato",
            variety="Local",
            grade="FAQ",
            crop_id=None,     # FK missing
            commodity_mapping_status="unmatched",
            arrival_date_raw="29/11/2026",
            arrival_date_iso="2026-11-29",
            modal_price_inr_per_quintal=1000.0,
            modal_price_inr_per_kg=10.0,
            fetch_timestamp_utc=self._NOW,
        )
        result = repo.upsert(price)
        assert result is None


# ===========================================================================
# TEST CLASS 5: Service — optimizer integration and safety constraints
# ===========================================================================


class TestService:
    _NOW = datetime(2026, 11, 29, 8, 0, 0, tzinfo=timezone.utc)

    def _make_price(
        self,
        *,
        market_id: str = "mkt_pune",
        crop_id: str = "tomato_firm_ripe",
        fetch_timestamp_utc: datetime | None = None,
        freshness_status: str = "fresh",
        arrival_date_iso: str = "2026-11-29",
    ) -> NormalizedMandiPrice:
        if fetch_timestamp_utc is None:
            fetch_timestamp_utc = self._NOW
        return NormalizedMandiPrice(
            state="Maharashtra",
            district="Pune",
            agmarknet_market_name="Pune",
            market_id=market_id,
            agmarknet_commodity="Tomato",
            variety="Local",
            grade="FAQ",
            crop_id=crop_id,
            commodity_mapping_status="matched",
            arrival_date_raw="29/11/2026",
            arrival_date_iso=arrival_date_iso,
            min_price_inr_per_quintal=500.0,
            max_price_inr_per_quintal=1500.0,
            modal_price_inr_per_quintal=1000.0,
            min_price_inr_per_kg=5.0,
            max_price_inr_per_kg=15.0,
            modal_price_inr_per_kg=10.0,
            fetch_timestamp_utc=fetch_timestamp_utc,
            freshness_status=freshness_status,  # type: ignore[arg-type]
        )

    def test_get_price_returns_fresh_price(self) -> None:
        conn = _fresh_conn()
        _seed_market_and_crop(conn)
        repo = _authorized_repository(conn, fresh_ttl_hours=48.0, stale_ttl_hours=168.0)
        repo.upsert(self._make_price())

        svc = MandiPriceService(conn, repository=repo)
        result = svc.get_market_price_for_optimizer(
            market_id="mkt_pune",
            crop_id="tomato_firm_ripe",
            now_utc=self._NOW,
        )
        assert result is not None
        assert result.modal_price_inr_per_kg == pytest.approx(10.0)
        assert result.freshness_status in ("fresh", "usable")

    def test_missing_price_raises_unavailable_error(self) -> None:
        """Missing price must raise MarketPriceUnavailableError — never fabricating."""
        conn = _fresh_conn()
        _seed_market_and_crop(conn)
        repo = _authorized_repository(conn)
        svc = MandiPriceService(conn, repository=repo)

        with pytest.raises(MarketPriceUnavailableError) as exc_info:
            svc.get_market_price_for_optimizer(
                market_id="mkt_pune",
                crop_id="spinach_fresh_leafy",
                now_utc=self._NOW,
            )
        msg = str(exc_info.value)
        assert "spinach_fresh_leafy" in msg
        assert "never fabricating" in msg

    def test_stale_price_raises_stale_error(self) -> None:
        """Price older than stale_ttl_hours must raise MarketPriceStaleError."""
        conn = _fresh_conn()
        _seed_market_and_crop(conn)
        # Very small stale_ttl so our recent fetch is immediately stale
        repo = _authorized_repository(conn, fresh_ttl_hours=0.001, stale_ttl_hours=0.002)

        stale_price = self._make_price(
            fetch_timestamp_utc=self._NOW - timedelta(hours=1)
        )
        repo.upsert(stale_price)

        svc = MandiPriceService(conn, repository=repo)
        with pytest.raises(MarketPriceStaleError) as exc_info:
            svc.get_market_price_for_optimizer(
                market_id="mkt_pune",
                crop_id="tomato_firm_ripe",
                now_utc=self._NOW,
            )
        msg = str(exc_info.value)
        assert "stale" in msg.lower()
        assert "never fabricating" in msg

    def test_optimizer_adapter_builds_quote_with_provenance(self) -> None:
        conn = _fresh_conn()
        _seed_market_and_crop(conn)
        conn.execute("UPDATE market_locations SET is_verified=1 WHERE market_id='mkt_pune'")
        repo = _authorized_repository(conn)
        repo.upsert(self._make_price())
        svc = MandiPriceService(conn, repository=repo)
        quote = svc.get_market_quote_input_for_optimizer(
            market_id="mkt_pune", crop_id="tomato_firm_ripe", now_utc=self._NOW
        )
        assert quote.modal_price_inr_per_kg == pytest.approx(10.0)
        assert quote.base_price_source == "observed_agmarknet"
        assert quote.price_observed_at == "2026-11-29"
        assert quote.market_price_audit is not None
        assert quote.market_price_audit["modal_price_inr_per_quintal"] == 1000.0

    def test_optimizer_rejects_ambiguous_varieties_without_explicit_selection(self) -> None:
        conn = _fresh_conn()
        _seed_market_and_crop(conn)
        conn.execute("UPDATE market_locations SET is_verified=1 WHERE market_id='mkt_pune'")
        repo = _authorized_repository(conn)
        first = self._make_price()
        second = NormalizedMandiPrice(
            **{**first.model_dump(), "variety": "Hybrid"}
        )
        repo.upsert(first)
        repo.upsert(second)
        svc = MandiPriceService(conn, repository=repo)
        with pytest.raises(MarketPriceUnavailableError, match="Specify a variety"):
            svc.get_market_quote_input_for_optimizer(
                market_id="mkt_pune", crop_id="tomato_firm_ripe",
                now_utc=self._NOW,
            )
        selected = svc.get_market_quote_input_for_optimizer(
            market_id="mkt_pune", crop_id="tomato_firm_ripe",
            variety="Local", now_utc=self._NOW,
        )
        assert selected.market_price_audit is not None
        assert selected.market_price_audit["variety"] == "Local"

    def test_optimizer_adapter_rejects_unverified_market(self) -> None:
        conn = _fresh_conn()
        _seed_market_and_crop(conn)
        repo = _authorized_repository(conn)
        repo.upsert(self._make_price())
        svc = MandiPriceService(conn, repository=repo)
        with pytest.raises(MarketPriceUnavailableError, match="not verified"):
            svc.get_market_quote_input_for_optimizer(
                market_id="mkt_pune", crop_id="tomato_firm_ripe", now_utc=self._NOW
            )

    def test_fetch_and_store_requires_client(self) -> None:
        """fetch_and_store_prices raises RuntimeError when no client configured."""
        conn = _fresh_conn()
        actor = create_test_context(conn, username="market_operator", role=Role.OPERATOR)
        svc = MandiPriceService(conn, actor=actor)  # no client
        with pytest.raises(RuntimeError, match="no DataGovMandiClient"):
            svc.fetch_and_store_prices(crop_id="tomato_firm_ripe")

    def test_fetch_and_store_requires_market_id(self) -> None:
        conn = _fresh_conn()
        actor = create_test_context(conn, username="market_operator", role=Role.OPERATOR)
        session = MagicMock()
        svc = MandiPriceService(conn, client=_make_client(session=session), actor=actor)

        with pytest.raises(MarketPriceUnavailableError, match="verified market_id is required"):
            svc.fetch_and_store_prices(crop_id="tomato_firm_ripe")

        session.get.assert_not_called()
        assert conn.execute("SELECT COUNT(*) FROM mandi_prices").fetchone()[0] == 0

    def test_fetch_and_store_persists_valid_records(self) -> None:
        """fetch_and_store_prices normalises and persists fetched records."""
        conn = _fresh_conn()
        _seed_market_and_crop(conn)
        actor = create_test_context(conn, username="market_operator", role=Role.OPERATOR)
        conn.execute("UPDATE market_locations SET is_verified=1 WHERE market_id='mkt_pune'")

        session = MagicMock()
        session.get.return_value = _mock_response(200, {
            "records": [_make_api_record()]
        })
        client = _make_client(session=session)
        repo = _authorized_repository(conn)
        svc = MandiPriceService(conn, client=client, repository=repo, actor=actor)

        stored = svc.fetch_and_store_prices(
            crop_id="tomato_firm_ripe",
            market_id="mkt_pune",
            agmarknet_market_name="Pune",
            fetch_timestamp_utc=self._NOW,
        )
        assert len(stored) >= 1
        assert stored[0].modal_price_inr_per_kg == pytest.approx(10.0)

    def test_fetch_and_store_derives_filters_from_verified_market(self) -> None:
        conn = _fresh_conn()
        _seed_market_and_crop(conn)
        actor = create_test_context(conn, username="market_operator", role=Role.OPERATOR)
        conn.execute("UPDATE market_locations SET is_verified=1 WHERE market_id='mkt_pune'")
        session = MagicMock()
        session.get.return_value = _mock_response(200, {"records": [_make_api_record()]})
        client = _make_client(session=session)
        svc = MandiPriceService(conn, client=client, actor=actor)

        stored = svc.fetch_and_store_prices(
            crop_id="tomato_firm_ripe", market_id="mkt_pune",
            fetch_timestamp_utc=self._NOW,
        )

        assert len(stored) == 1
        assert stored[0].market_id == "mkt_pune"
        assert session.get.call_args.kwargs["params"]["filters[state]"] == "Maharashtra"
        assert session.get.call_args.kwargs["params"]["filters[district]"] == "Pune"
        assert session.get.call_args.kwargs["params"]["filters[market]"] == "Pune"

    def test_fetch_and_store_skips_unrequested_commodity(self) -> None:
        conn = _fresh_conn()
        _seed_market_and_crop(conn)
        actor = create_test_context(conn, username="market_operator", role=Role.OPERATOR)
        conn.execute("UPDATE market_locations SET is_verified=1 WHERE market_id='mkt_pune'")
        session = MagicMock()
        session.get.return_value = _mock_response(200, {
            "records": [_make_api_record(commodity="Wheat")]
        })
        svc = MandiPriceService(conn, client=_make_client(session=session), actor=actor)

        stored = svc.fetch_and_store_prices(
            crop_id="tomato_firm_ripe", market_id="mkt_pune",
            fetch_timestamp_utc=self._NOW,
        )

        assert stored == []
        assert conn.execute("SELECT COUNT(*) FROM mandi_prices").fetchone()[0] == 0

    def test_fetch_and_store_skips_records_outside_verified_market(self) -> None:
        conn = _fresh_conn()
        _seed_market_and_crop(conn)
        actor = create_test_context(conn, username="market_operator", role=Role.OPERATOR)
        conn.execute("UPDATE market_locations SET is_verified=1 WHERE market_id='mkt_pune'")
        session = MagicMock()
        session.get.return_value = _mock_response(200, {
            "records": [
                _make_api_record(),
                _make_api_record(market="Mumbai", district="Mumbai", state="Maharashtra"),
            ]
        })
        svc = MandiPriceService(conn, client=_make_client(session=session), actor=actor)

        stored = svc.fetch_and_store_prices(
            crop_id="tomato_firm_ripe", market_id="mkt_pune",
            fetch_timestamp_utc=self._NOW,
        )

        assert len(stored) == 1
        assert stored[0].agmarknet_market_name == "Pune"
        count = conn.execute("SELECT COUNT(*) FROM mandi_prices").fetchone()[0]
        assert count == 1

    def test_fetch_and_store_rejects_unverified_market(self) -> None:
        conn = _fresh_conn()
        _seed_market_and_crop(conn)
        actor = create_test_context(conn, username="market_operator", role=Role.OPERATOR)
        session = MagicMock()
        svc = MandiPriceService(conn, client=_make_client(session=session), actor=actor)

        with pytest.raises(MarketPriceUnavailableError, match="not verified"):
            svc.fetch_and_store_prices(
                crop_id="tomato_firm_ripe", market_id="mkt_pune"
            )
        session.get.assert_not_called()

    def test_fetch_and_store_rejects_conflicting_market_filter(self) -> None:
        conn = _fresh_conn()
        _seed_market_and_crop(conn)
        actor = create_test_context(conn, username="market_operator", role=Role.OPERATOR)
        conn.execute("UPDATE market_locations SET is_verified=1 WHERE market_id='mkt_pune'")
        session = MagicMock()
        svc = MandiPriceService(conn, client=_make_client(session=session), actor=actor)

        with pytest.raises(MarketPriceUnavailableError, match="does not match"):
            svc.fetch_and_store_prices(
                crop_id="tomato_firm_ripe", market_id="mkt_pune",
                agmarknet_market_name="Mumbai",
            )
        session.get.assert_not_called()

    def test_fetch_and_store_unrecognised_crop_returns_empty(self) -> None:
        """fetch_and_store_prices returns [] for crop_ids with no commodity mapping."""
        conn = _fresh_conn()
        actor = create_test_context(conn, username="market_operator", role=Role.OPERATOR)
        client = _make_client()
        svc = MandiPriceService(conn, client=client, actor=actor)
        result = svc.fetch_and_store_prices(crop_id="unknown_crop_xyz")
        assert result == []


# ===========================================================================
# TEST CLASS 6: Schema regression — all M1–M5 tables present
# ===========================================================================


class TestSchemaRegression:
    def test_all_expected_tables_present_in_fresh_db(self) -> None:
        from harvestshield.db.schema import EXPECTED_TABLES
        conn = _fresh_conn()
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        for expected in EXPECTED_TABLES:
            assert expected in tables, f"Table {expected!r} missing from fresh DB"

    def test_mandi_prices_has_required_columns(self) -> None:
        conn = _fresh_conn()
        cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(mandi_prices)").fetchall()
        }
        required = {
            "price_id", "market_id", "crop_id", "variety", "grade",
            "arrival_date", "min_price_inr_per_kg", "modal_price_inr_per_kg",
            "max_price_inr_per_kg", "source_type", "fetched_at",
            "min_price_inr_per_quintal", "modal_price_inr_per_quintal",
            "max_price_inr_per_quintal", "price_unit_raw",
        }
        for col in required:
            assert col in cols, f"Column {col!r} missing from mandi_prices"

    def test_legacy_mandi_prices_migration_makes_optional_bounds_nullable(self) -> None:
        from harvestshield.db.schema import migrate_database

        conn = _fresh_conn()
        _seed_market_and_crop(conn)
        repo = _authorized_repository(conn)
        original_id = repo.upsert(TestRepository()._make_price())
        assert original_id is not None

        # Replace the current table with a representative legacy table whose
        # optional min/max columns still carry NOT NULL constraints.
        conn.execute("""
            CREATE TABLE mandi_prices_legacy (
                price_id INTEGER PRIMARY KEY AUTOINCREMENT,
                market_id TEXT NOT NULL,
                crop_id TEXT NOT NULL,
                variety TEXT NOT NULL,
                grade TEXT NOT NULL,
                arrival_date TEXT NOT NULL,
                min_price_inr_per_kg REAL NOT NULL,
                modal_price_inr_per_kg REAL NOT NULL,
                max_price_inr_per_kg REAL NOT NULL,
                source_type TEXT NOT NULL,
                fetched_at TEXT NOT NULL,
                min_price_inr_per_quintal REAL NULL,
                modal_price_inr_per_quintal REAL NULL,
                max_price_inr_per_quintal REAL NULL,
                price_unit_raw TEXT NULL,
                UNIQUE (market_id, crop_id, variety, grade, arrival_date, source_type)
            )
        """)
        conn.execute("""
            INSERT INTO mandi_prices_legacy
            SELECT price_id, market_id, crop_id, variety, grade, arrival_date,
                   min_price_inr_per_kg, modal_price_inr_per_kg, max_price_inr_per_kg,
                   source_type, fetched_at, min_price_inr_per_quintal,
                   modal_price_inr_per_quintal, max_price_inr_per_quintal, price_unit_raw
            FROM mandi_prices
        """)
        conn.execute("DROP TABLE mandi_prices")
        conn.execute("ALTER TABLE mandi_prices_legacy RENAME TO mandi_prices")

        applied = migrate_database(conn)
        assert "mandi_prices.optional_price_bounds_nullable" in applied
        columns = {
            row["name"]: row
            for row in conn.execute("PRAGMA table_info(mandi_prices)").fetchall()
        }
        assert columns["min_price_inr_per_kg"]["notnull"] == 0
        assert columns["max_price_inr_per_kg"]["notnull"] == 0
        row = conn.execute(
            "SELECT price_id, modal_price_inr_per_kg FROM mandi_prices"
        ).fetchone()
        assert row["price_id"] == original_id
        assert row["modal_price_inr_per_kg"] == pytest.approx(10.0)
        assert migrate_database(conn) == []

    def test_migrate_database_is_idempotent(self) -> None:
        """Running migrate_database twice must not raise or add duplicate columns."""
        from harvestshield.db.schema import migrate_database
        conn = _fresh_conn()
        # First migration already ran inside initialize_database
        applied_second = migrate_database(conn)
        # On a fresh DB all M2/M4 columns are already present → nothing applied
        assert applied_second == []


# ===========================================================================
# TEST CLASS 7: Commodity mapping completeness
# ===========================================================================


class TestCommodityMapping:
    def test_all_target_crops_have_mappings(self) -> None:
        """All four target crop_ids (Tomato × 2, Onion, Mango, Spinach) are mapped."""
        required_crops = {
            "tomato_firm_ripe",
            "tomato_mature_green",
            "onion_cured_dry",
            "mango_mature_green",
            "spinach_fresh_leafy",
        }
        mapped = set(CROP_TO_AGMARKNET_COMMODITIES.keys())
        for crop in required_crops:
            assert crop in mapped, f"{crop!r} has no AGMARKNET commodity mapping"

    def test_resolve_mapping_spinach_matched(self) -> None:
        crop_id, status = _resolve_commodity_mapping("Spinach")
        assert status == "matched"
        assert crop_id == "spinach_fresh_leafy"

    def test_resolve_mapping_tomato_ambiguous(self) -> None:
        crop_id, status = _resolve_commodity_mapping("Tomato")
        assert status == "ambiguous"
        assert crop_id is None

    def test_resolve_mapping_wheat_unmatched(self) -> None:
        crop_id, status = _resolve_commodity_mapping("Wheat")
        assert status == "unmatched"
        assert crop_id is None

    def test_onion_dry_matched(self) -> None:
        crop_id, status = _resolve_commodity_mapping("Onion(Dry)")
        assert status == "matched"
        assert crop_id == "onion_cured_dry"
