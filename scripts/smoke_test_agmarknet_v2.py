#!/usr/bin/env python
"""Connectivity probe for the public AGMARKNET 2.0 filter catalogue.

This probe is separate from the production data.gov.in adapter. It calls only
the public filter catalogue; it does not attempt CAPTCHA, authentication,
scraping, or private endpoints.
"""
from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping
from urllib.parse import urljoin

import requests

BASE_URL = "https://api.agmarknet.gov.in/v1/"
HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://agmarknet.gov.in",
    "Referer": "https://agmarknet.gov.in/",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/135.0.0.0 Safari/537.36"
    ),
}


def _rows(payload: Mapping, key: str) -> list[dict]:
    value = payload.get(key, [])
    if isinstance(value, list):
        return [row for row in value if isinstance(row, dict)]
    return []


def _matches(rows: list[dict], name_field: str, wanted: str) -> list[dict]:
    needle = wanted.strip().casefold()
    return [
        row for row in rows
        if needle and needle in str(row.get(name_field, "")).strip().casefold()
    ]


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check public AGMARKNET 2.0 filter metadata."
    )
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--commodity", default="Tomato")
    parser.add_argument("--state", default="Karnataka")
    parser.add_argument("--market", default="APMC Hubballi", help="Market name substring for the live price test")
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout must be greater than zero")

    url = urljoin(BASE_URL, "daily-price-arrival/filters")
    print(f"[agmarknet-v2] Endpoint: {url}")
    print(f"[agmarknet-v2] Timeout: {args.timeout:g}s")
    try:
        response = requests.get(url, headers=HEADERS, timeout=args.timeout)
    except requests.Timeout:
        print("[agmarknet-v2] FAILED: request timed out.", file=sys.stderr)
        return 2
    except requests.RequestException as exc:
        print(
            f"[agmarknet-v2] FAILED: network error ({type(exc).__name__}).",
            file=sys.stderr,
        )
        return 2

    print(f"[agmarknet-v2] HTTP status: {response.status_code}")
    print(f"[agmarknet-v2] Content-Type: {response.headers.get('content-type', '(missing)')}")
    if not response.ok:
        print("[agmarknet-v2] FAILED: non-success HTTP response.")
        return 3
    try:
        payload = response.json()
    except ValueError:
        print("[agmarknet-v2] FAILED: response was not JSON.")
        return 4
    if not isinstance(payload, dict) or payload.get("status") is not True:
        print("[agmarknet-v2] FAILED: unexpected API response envelope/status.")
        return 4

    data = payload.get("data")
    if not isinstance(data, dict):
        print("[agmarknet-v2] FAILED: response data was not an object.")
        return 4

    commodities = _rows(data, "cmdt_data")
    states = _rows(data, "state_data")
    districts = _rows(data, "district_data")
    markets = _rows(data, "market_data")
    varieties = _rows(data, "variety_data")
    print(f"[agmarknet-v2] Message: {payload.get('message', '(none)')}")
    print("[agmarknet-v2] Filter catalogue received.")
    print(f"[agmarknet-v2] Commodities: {len(commodities)}")
    print(f"[agmarknet-v2] States: {len(states)}")
    print(f"[agmarknet-v2] Districts: {len(districts)}")
    print(f"[agmarknet-v2] Markets: {len(markets)}")
    print(f"[agmarknet-v2] Varieties: {len(varieties)}")

    commodity_matches = _matches(commodities, "cmdt_name", args.commodity)
    state_matches = _matches(states, "state_name", args.state)

    print(f"[agmarknet-v2] Commodity matches for {args.commodity!r}: {len(commodity_matches)}")
    for row in commodity_matches[:10]:
        print(
            f"  - {row.get('cmdt_name')} | cmdt_id={row.get('cmdt_id')} "
            f"| cmdt_group_id={row.get('cmdt_group_id')}"
        )

    print(f"[agmarknet-v2] State matches for {args.state!r}: {len(state_matches)}")
    for row in state_matches[:5]:
        print(f"  - {row.get('state_name')} | state_id={row.get('state_id')}")

    if not commodity_matches or not state_matches:
        print("[agmarknet-v2] FAILED: requested commodity/state not found in catalogue.")
        return 5

    state_ids = {row.get("state_id") for row in state_matches}
    state_markets = [
        row for row in markets
        if row.get("state_id") in state_ids
        and row.get("id") != 100002
        and row.get("mkt_name") != "All Markets"
    ]
    print(f"[agmarknet-v2] Markets associated with matched state: {len(state_markets)}")
    for row in state_markets[:10]:
        print(
            f"  - {row.get('mkt_name')} | market_id={row.get('id')} "
            f"| district_id={row.get('district_id')}"
        )

    # Use a named market from the returned state catalogue, not a guessed ID.
    market_matches = _matches(state_markets, "mkt_name", args.market)
    if not market_matches:
        print(f"[agmarknet-v2] FAILED: market {args.market!r} not found in matched state.")
        return 6
    selected_market = market_matches[0]
    commodity = commodity_matches[0]
    state = state_matches[0]
    print(
        f"[agmarknet-v2] Price test selection: {selected_market.get('mkt_name')} "
        f"(market_id={selected_market.get('id')}), {commodity.get('cmdt_name')} "
        f"(commodity_id={commodity.get('cmdt_id')}), {state.get('state_name')} "
        f"(state_id={state.get('state_id')})"
    )

    # One low-volume request to the documented public last-week endpoint.
    price_url = urljoin(BASE_URL, "prices-and-arrivals/market-price/lastweek")
    params = {
        "marketId": selected_market.get("id"),
        "stateId": state.get("state_id"),
        "commodityId": commodity.get("cmdt_id"),
        "includeExcel": "false",
    }
    try:
        price_response = requests.get(
            price_url, headers=HEADERS, params=params, timeout=args.timeout
        )
    except requests.Timeout:
        print("[agmarknet-v2] PRICE TEST FAILED: request timed out.", file=sys.stderr)
        return 7
    except requests.RequestException as exc:
        print(
            f"[agmarknet-v2] PRICE TEST FAILED: network error ({type(exc).__name__}).",
            file=sys.stderr,
        )
        return 7

    print(f"[agmarknet-v2] Price endpoint HTTP status: {price_response.status_code}")
    if not price_response.ok:
        print("[agmarknet-v2] PRICE TEST FAILED: non-success HTTP response.")
        return 8
    try:
        price_payload = price_response.json()
    except ValueError:
        print("[agmarknet-v2] PRICE TEST FAILED: response was not JSON.")
        return 9

    print(f"[agmarknet-v2] Price response type: {type(price_payload).__name__}")
    if isinstance(price_payload, dict):
        print(f"[agmarknet-v2] Price response keys: {list(price_payload.keys())}")
        price_data = price_payload.get("data", price_payload)
        if isinstance(price_data, dict):
            print(f"[agmarknet-v2] Price data keys: {list(price_data.keys())}")
            records = next(
                (value for value in price_data.values() if isinstance(value, list)),
                [],
            )
        elif isinstance(price_data, list):
            records = price_data
        else:
            records = []
        print(f"[agmarknet-v2] Price records: {len(records)}")
        if records and isinstance(records[0], dict):
            print(f"[agmarknet-v2] First record fields: {list(records[0].keys())}")
            print(f"[agmarknet-v2] First record sample: {records[0]}")
        elif not records:
            print(f"[agmarknet-v2] Price data preview: {str(price_data)[:1000]}")
    elif isinstance(price_payload, list):
        records = price_payload
        print(f"[agmarknet-v2] Price records: {len(records)}")
        if records and isinstance(records[0], dict):
            print(f"[agmarknet-v2] First record fields: {list(records[0].keys())}")
            print(f"[agmarknet-v2] First record sample: {records[0]}")
    else:
        records = []
        print(f"[agmarknet-v2] Price response preview: {str(price_payload)[:1000]}")

    if not records:
        print("[agmarknet-v2] PRICE TEST INCONCLUSIVE: endpoint responded, but no price rows were returned.")
        return 10

    # NR/null values are not prices. Require a numeric daily value and unit.
    import re

    usable_rows = []
    for row in records:
        if not isinstance(row, dict):
            continue
        unit = str(row.get("unitOfPrice", "")).strip()
        daily_values = [
            value for key, value in row.items()
            if key not in {"variety", "unitOfPrice"}
            and value is not None
            and re.fullmatch(r"-?\d+(?:\.\d+)?", str(value).strip())
        ]
        if daily_values and unit and unit.casefold() not in {"nr", "na", "n/a", "none", "null", "-"}:
            usable_rows.append((row, daily_values))

    if not usable_rows:
        print("[agmarknet-v2] NO USABLE PRICE: response rows contain no numeric daily prices with a populated unit.")
        print("[agmarknet-v2] Treat this market/commodity combination as unavailable for this date range.")
        print("[agmarknet-v2] Do not convert NR values or use them in dispatch recommendations.")
        return 10

    row, daily_values = usable_rows[0]
    print(f"[agmarknet-v2] Usable price rows: {len(usable_rows)}")
    print(f"[agmarknet-v2] Verified row variety: {row.get('variety')}")
    print(f"[agmarknet-v2] Reported unitOfPrice: {row.get('unitOfPrice')}")
    print(f"[agmarknet-v2] Numeric daily values found: {len(daily_values)}")
    print("[agmarknet-v2] SUCCESS: at least one numeric daily price and unit were returned.")
    print("[agmarknet-v2] Confirm the unit's official meaning before production conversion.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
