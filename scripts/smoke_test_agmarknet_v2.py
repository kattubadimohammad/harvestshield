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

    print("[agmarknet-v2] SUCCESS: public filter catalogue and requested master-data matches verified.")
    print("[agmarknet-v2] This probe does not verify live price records, dates, or price units.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
