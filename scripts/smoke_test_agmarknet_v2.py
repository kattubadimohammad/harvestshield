#!/usr/bin/env python
"""Connectivity probe for the public AGMARKNET 2.0 API.

This is deliberately separate from the production data.gov.in adapter.
It calls only the public filter catalogue and never attempts CAPTCHA,
authentication, scraping, or private endpoints.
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


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check public AGMARKNET 2.0 API connectivity and filter metadata."
    )
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--commodity", default="Tomato")
    parser.add_argument("--state", default="Karnataka")
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout must be greater than zero")

    url = urljoin(BASE_URL, "daily-price-arrival/filters")
    print("[agmarknet-v2] Endpoint: https://api.agmarknet.gov.in/v1/daily-price-arrival/filters")
    print(f"[agmarknet-v2] Timeout: {args.timeout:g}s")
    try:
        response = requests.get(url, headers=HEADERS, timeout=args.timeout)
    except requests.Timeout:
        print("[agmarknet-v2] FAILED: request timed out.", file=sys.stderr)
        return 2
    except requests.RequestException as exc:
        print(f"[agmarknet-v2] FAILED: network error ({type(exc).__name__}).", file=sys.stderr)
        return 2

    print(f"[agmarknet-v2] HTTP status: {response.status_code}")
    print(f"[agmarknet-v2] Content-Type: {response.headers.get('content-type', '(missing)')}")
    if not response.ok:
        print("[agmarknet-v2] FAILED: endpoint did not return a successful HTTP response.")
        return 3
    try:
        payload = response.json()
    except ValueError:
        print("[agmarknet-v2] FAILED: response was not JSON.")
        return 4
    if not isinstance(payload, dict):
        print("[agmarknet-v2] FAILED: unexpected JSON top-level type.")
        return 4

    data = payload.get("data", payload)
    if not isinstance(data, dict):
        print("[agmarknet-v2] FAILED: missing filter data object.")
        return 4

    commodities = _rows(data, "cmdt_data")
    states = _rows(data, "state_data")
    districts = _rows(data, "district_data")
    markets = _rows(data, "market_data")
    print("[agmarknet-v2] Filter catalogue received.")
    print(f"[agmarknet-v2] Commodities: {len(commodities)}")
    print(f"[agmarknet-v2] States: {len(states)}")
    print(f"[agmarknet-v2] Districts: {len(districts)}")
    print(f"[agmarknet-v2] Markets: {len(markets)}")

    def show_matches(label: str, rows: list[dict], wanted: str) -> None:
        matches = [
            row for row in rows
            if wanted.casefold() in str(row.get("name", row.get("commodity_name", ""))).casefold()
        ]
        print(f"[agmarknet-v2] {label} matches for {wanted!r}: {len(matches)}")
        for row in matches[:5]:
            # IDs and public master names only; do not print personal/contact fields.
            name = row.get("name", row.get("commodity_name", "(name unavailable)"))
            identifier = row.get("id", row.get("state_id", row.get("commodity_id", "(id unavailable)")))
            print(f"  - {name} | id={identifier}")

    show_matches("Commodity", commodities, args.commodity)
    show_matches("State", states, args.state)
    if not commodities or not states:
        print("[agmarknet-v2] WARNING: expected filter arrays were absent or empty.")
        print(f"[agmarknet-v2] Top-level keys: {', '.join(sorted(data.keys()))}")
        return 5

    print("[agmarknet-v2] SUCCESS: public API connectivity and filter response verified.")
    print("[agmarknet-v2] This probe does not yet verify live price records or their units.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
