"""Unit tests for the separate public AGMARKNET 2.0 adapter."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest
import requests

from harvestshield.integrations.market_prices.agmarknet_v2_client import (
    AGMARKNET_V2_PRICE_UNIT,
    AgmarknetV2Client,
)
from harvestshield.integrations.market_prices.exceptions import (
    MarketPriceAuthError,
    MarketPriceRateLimitError,
    MarketPriceTimeoutError,
    MarketPriceValidationError,
)


def _catalogue() -> dict:
    return {
        "status": True,
        "message": "Filters fetched successfully",
        "data": {
            "cmdt_data": [{"cmdt_id": 65, "cmdt_name": "Tomato"}],
            "state_data": [{"state_id": 16, "state_name": "Karnataka"}],
            "district_data": [{"id": 27, "district_name": "Kolar"}],
            "market_data": [{
                "id": 112, "mkt_name": "Kolar APMC",
                "state_id": 16, "district_id": 27,
            }],
        },
    }


def _prices() -> dict:
    return {
        "success": True,
        "data": [{
            "variety": "Kolar APMC - Tomato",
            "2026-11-29": 1130.0,
            "2026-11-28": 1130.0,
            "2026-11-27": "NR",
            "2026-11-26": None,
            "2026-11-25": 1460.0,
            "unitOfPrice": AGMARKNET_V2_PRICE_UNIT,
        }],
    }


def _response(payload: dict, status: int = 200) -> MagicMock:
    response = MagicMock(spec=requests.Response)
    response.status_code = status
    response.json.return_value = payload
    return response


def _client(session: MagicMock, **kwargs) -> AgmarknetV2Client:
    return AgmarknetV2Client(
        session=session, timeout_seconds=2, backoff_seconds=0,
        sleep_fn=lambda _: None, **kwargs
    )


def test_fetch_last_week_resolves_catalogue_and_parses_daily_prices():
    session = MagicMock()
    session.get.side_effect = [_response(_catalogue()), _response(_prices())]
    client = _client(session)

    observations = client.fetch_last_week_prices(
        state_name="Karnataka",
        market_name="Kolar APMC",
        commodity_name="Tomato",
    )

    assert len(observations) == 3
    assert observations[0].market_id == 112
    assert observations[0].commodity_id == 65
    assert observations[0].modal_price_inr_per_quintal == 1130.0
    assert observations[0].modal_price_inr_per_kg == pytest.approx(11.3)
    assert observations[0].price_unit_raw == "Rs./Quintal"
    assert observations[0].variety == "Kolar APMC - Tomato"
    assert [x.arrival_date.isoformat() for x in observations] == [
        "2026-11-29", "2026-11-28", "2026-11-25"
    ]
    assert session.get.call_count == 2
    price_call = session.get.call_args_list[1]
    assert price_call.kwargs["params"] == {
        "marketId": 112, "stateId": 16, "commodityId": 65,
        "includeExcel": "false",
    }


def test_market_must_match_exactly_and_belong_to_selected_state():
    session = MagicMock()
    session.get.return_value = _response(_catalogue())
    client = _client(session)
    with pytest.raises(MarketPriceValidationError, match="exact catalogue match"):
        client.resolve_market(
            state_name="Karnataka",
            market_name="Kolar",
            commodity_name="Tomato",
        )


def test_unknown_market_does_not_call_price_endpoint():
    session = MagicMock()
    session.get.return_value = _response(_catalogue())
    client = _client(session)
    with pytest.raises(MarketPriceValidationError):
        client.fetch_last_week_prices(
            state_name="Karnataka",
            market_name="Bengaluru",
            commodity_name="Tomato",
        )
    assert session.get.call_count == 1


def test_wrong_price_unit_fails_closed():
    payload = _prices()
    payload["data"][0]["unitOfPrice"] = "Rs./Kg"
    session = MagicMock()
    session.get.side_effect = [_response(_catalogue()), _response(payload)]
    client = _client(session)
    with pytest.raises(MarketPriceValidationError, match="Unsupported"):
        client.fetch_last_week_prices(
            state_name="Karnataka",
            market_name="Kolar APMC",
            commodity_name="Tomato",
        )


def test_missing_success_flag_is_rejected():
    payload = _prices()
    payload.pop("success")
    session = MagicMock()
    session.get.side_effect = [_response(_catalogue()), _response(payload)]
    client = _client(session)
    with pytest.raises(MarketPriceValidationError, match="success=true"):
        client.fetch_last_week_prices(
            state_name="Karnataka",
            market_name="Kolar APMC",
            commodity_name="Tomato",
        )


def test_auth_error_is_not_retried():
    session = MagicMock()
    session.get.return_value = _response({}, status=403)
    client = _client(session)
    with pytest.raises(MarketPriceAuthError):
        client.fetch_filter_catalogue()
    assert session.get.call_count == 1


def test_rate_limit_retries_then_raises():
    session = MagicMock()
    session.get.return_value = _response({}, status=429)
    client = _client(session, max_retries=1)
    with pytest.raises(MarketPriceRateLimitError):
        client.fetch_filter_catalogue()
    assert session.get.call_count == 2


def test_timeout_retries_then_raises():
    session = MagicMock()
    session.get.side_effect = requests.Timeout("timeout")
    client = _client(session, max_retries=1)
    with pytest.raises(MarketPriceTimeoutError):
        client.fetch_filter_catalogue()
    assert session.get.call_count == 2


def test_malformed_filter_envelope_is_rejected():
    session = MagicMock()
    session.get.return_value = _response({"status": True, "data": []})
    client = _client(session)
    with pytest.raises(MarketPriceValidationError):
        client.fetch_filter_catalogue()


def test_hubballi_nr_unit_skips_safely_with_explanation():
    hubballi_catalogue = {
        "status": True,
        "data": {
            "cmdt_data": [{"cmdt_id": 65, "cmdt_name": "Tomato"}],
            "state_data": [{"state_id": 16, "state_name": "Karnataka"}],
            "district_data": [{"id": 252, "district_name": "Dharwad"}],
            "market_data": [{
                "id": 108, "mkt_name": "APMC Hubballi",
                "state_id": 16, "district_id": 252,
            }],
        },
    }
    hubballi_prices = {
        "success": True,
        "data": [{
            "variety": "Unknown",
            "2026-12-04": "NR",
            "2026-12-03": "NR",
            "unitOfPrice": "NR",
        }],
    }
    session = MagicMock()
    session.get.side_effect = [_response(hubballi_catalogue), _response(hubballi_prices)]
    client = _client(session)

    observations = client.fetch_last_week_prices(
        state_name="Karnataka",
        market_name="APMC Hubballi",
        commodity_name="Tomato",
    )

    assert observations == []
    assert len(client.last_fetch_notes) == 1
    assert "unitOfPrice='NR'" in client.last_fetch_notes[0]


def test_missing_or_nr_unit_with_numeric_value_never_assumes_quintal():
    payload = {
        "success": True,
        "data": [
            {
                "variety": "Local",
                "2026-12-04": 1200.0,
                # unitOfPrice omitted entirely
            },
            {
                "variety": "Hybrid",
                "2026-12-04": 1500.0,
                "unitOfPrice": "NR",
            },
        ],
    }
    session = MagicMock()
    session.get.side_effect = [_response(_catalogue()), _response(payload)]
    client = _client(session)

    observations = client.fetch_last_week_prices(
        state_name="Karnataka",
        market_name="Kolar APMC",
        commodity_name="Tomato",
    )

    assert observations == []
    assert len(client.last_fetch_notes) == 2
    assert all("refusing to assume Rs./Quintal" in note for note in client.last_fetch_notes)
