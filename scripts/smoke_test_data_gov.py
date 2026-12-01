#!/usr/bin/env python
"""Smoke-test script for the data.gov.in AGMARKNET mandi price API.

Usage
-----
Set the DATA_GOV_IN_API_KEY environment variable, then run:

    python scripts/smoke_test_data_gov.py --commodity Tomato --limit 5
    python scripts/smoke_test_data_gov.py --commodity Onion --state Maharashtra --limit 10

Options
-------
  --commodity  AGMARKNET commodity name (e.g. Tomato, Onion, Mango, Spinach)
  --state      Optional state filter
  --district   Optional district filter
  --market     Optional market name filter
  --limit      Maximum records to fetch (default: 5)
  --timeout    Per-request timeout in seconds (default: 60)
  --base-url   Optional full resource endpoint override (or set DATA_GOV_IN_API_BASE_URL)

The API key is NEVER printed or logged.  Any error is reported to stderr.

This script is NOT a pytest test — it requires a live API key and network
access.  Run it manually to verify connectivity and response parsing.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone

# Ensure the src tree is importable when run from the project root
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1] / "src"))

from harvestshield.integrations.market_prices.data_gov_client import (
    DataGovClientConfig,
    DataGovMandiClient,
)
from harvestshield.integrations.market_prices.exceptions import (
    MarketPriceAuthError,
    MarketPriceError,
)
from harvestshield.integrations.market_prices.normalizer import normalise_record


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Live smoke-test for the data.gov.in AGMARKNET API."
    )
    parser.add_argument("--commodity", default="Tomato", help="AGMARKNET commodity name")
    parser.add_argument("--state", default=None, help="State filter (optional)")
    parser.add_argument("--district", default=None, help="District filter (optional)")
    parser.add_argument("--market", default=None, help="Market name filter (optional)")
    parser.add_argument("--limit", type=int, default=5, help="Max records to fetch")
    parser.add_argument("--timeout", type=float, default=60.0, help="Per-request timeout in seconds")
    parser.add_argument("--base-url", default=os.environ.get("DATA_GOV_IN_API_BASE_URL"), help="Optional resource endpoint override")
    args = parser.parse_args()

    api_key = os.environ.get("DATA_GOV_IN_API_KEY", "").strip()
    if not api_key:
        print(
            "ERROR: DATA_GOV_IN_API_KEY environment variable is not set.\n"
            "       Export it before running this script:\n"
            "         $env:DATA_GOV_IN_API_KEY = '<your-key>'   # PowerShell\n"
            "         export DATA_GOV_IN_API_KEY='<your-key>'  # bash",
            file=sys.stderr,
        )
        return 1

    print(f"[smoke-test] data.gov.in AGMARKNET API — {datetime.now(tz=timezone.utc).isoformat()}")
    print(f"[smoke-test] Commodity : {args.commodity}")
    print(f"[smoke-test] State     : {args.state or '(all)'}")
    print(f"[smoke-test] District  : {args.district or '(all)'}")
    print(f"[smoke-test] Market    : {args.market or '(all)'}")
    print(f"[smoke-test] Limit     : {args.limit}")
    print(f"[smoke-test] API key   : ***REDACTED***")
    print()

    if args.timeout <= 0:
        parser.error("--timeout must be greater than 0")

    cfg = DataGovClientConfig(
        api_key=api_key,
        base_url=args.base_url or DataGovClientConfig.__dataclass_fields__["base_url"].default,
        timeout_seconds=args.timeout,
        max_retries=2,
        backoff_seconds=1.0,
        page_limit=min(args.limit, 100),
        max_records=args.limit,
    )
    client = DataGovMandiClient(cfg)

    try:
        raw_records = client.fetch_prices(
            commodity=args.commodity,
            state=args.state,
            district=args.district,
            market=args.market,
        )
    except MarketPriceAuthError as exc:
        print(f"ERROR: Authentication failed — {exc}", file=sys.stderr)
        return 1
    except MarketPriceError as exc:
        print(f"ERROR: API error — {exc}", file=sys.stderr)
        return 1

    if not raw_records:
        print("[smoke-test] FAILED: no records returned — check commodity name or filters.")
        return 2

    print(f"[smoke-test] Fetched {len(raw_records)} raw record(s).\n")
    now = datetime.now(tz=timezone.utc)

    valid_count = 0
    invalid_count = 0
    for i, raw in enumerate(raw_records):
        price = normalise_record(raw, fetch_timestamp_utc=now)
        print(f"  Record {i + 1}:")
        print(f"    State/District/Market : {raw.state} / {raw.district} / {raw.market}")
        print(f"    Commodity / Variety   : {raw.commodity} / {raw.variety}")
        print(f"    Grade                 : {raw.grade}")
        print(f"    Arrival date (raw)    : {raw.arrival_date}")

        if price is not None:
            valid_count += 1
            print(f"    Arrival date (ISO)    : {price.arrival_date_iso}")
            print(f"    Modal price (quintal) : INR {raw.modal_price:.2f} / quintal")
            print(f"    Modal price (kg)      : INR {price.modal_price_inr_per_kg:.4f} / kg")
            print(f"    Min price (kg)        : INR {price.min_price_inr_per_kg:.4f} / kg"
                  if price.min_price_inr_per_kg is not None else "    Min price (kg)        : (not reported)")
            print(f"    Max price (kg)        : INR {price.max_price_inr_per_kg:.4f} / kg"
                  if price.max_price_inr_per_kg is not None else "    Max price (kg)        : (not reported)")
            print(f"    Conversion formula    : {price.price_unit_raw} / 100 = {price.price_unit_normalised}")
            print(f"    Commodity mapping     : {price.commodity_mapping_status}"
                  + (f" → crop_id={price.crop_id}" if price.crop_id else ""))
            print(f"    Validation status     : {price.validation_status}")
        else:
            invalid_count += 1
            print("    [!] Validation FAILED — record not suitable for optimizer use.")
        print()

    print(f"[smoke-test] Valid records: {valid_count}; rejected records: {invalid_count}.")
    if valid_count == 0:
        print("[smoke-test] FAILED: API responded, but no record passed normalization.")
        return 2
    print("[smoke-test] API connectivity and at least one record's parsing/normalization verified.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
