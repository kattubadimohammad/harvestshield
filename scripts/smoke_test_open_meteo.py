"""Manual live Open-Meteo connectivity & parsing smoke check (excluded from pytest)."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone

from harvestshield.integrations.weather import (
    OpenMeteoClient,
    OpenMeteoConfig,
    build_transit_weather_segments,
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Manual live smoke test for Open-Meteo Forecast API (not run in pytest)."
    )
    parser.add_argument("--lat", type=float, default=18.15, help="Origin latitude (default: 18.15)")
    parser.add_argument("--lon", type=float, default=74.58, help="Origin longitude (default: 74.58)")
    parser.add_argument("--hours", type=float, default=3.0, help="Sample transit hours (default: 3.0)")
    args = parser.parse_args()

    now_utc = datetime.now(timezone.utc)
    client = OpenMeteoClient(OpenMeteoConfig(timeout_seconds=8.0, max_retries=1, forecast_days=2))
    result = client.fetch_hourly_forecast(
        latitude=args.lat,
        longitude=args.lon,
        required_start_utc=now_utc,
        required_duration_hours=args.hours,
        allow_nulls_outside_window=True,
    )
    bundle = build_transit_weather_segments(
        fetch_result=result,
        transit_start_utc=now_utc,
        transit_hours=args.hours,
        crate_heat_offset_c=0.0,
    )

    print("Open-Meteo Live Smoke Test PASSED")
    print(f"Origin Coords : ({result.origin_latitude}, {result.origin_longitude})")
    print(f"Grid Coords   : ({result.grid_latitude}, {result.grid_longitude})")
    print(f"Fetched At UTC: {result.fetched_at.isoformat()}")
    print(f"Freshness     : {bundle.freshness_status}")
    print(f"Exposure Scope: {bundle.exposure_scope}")
    print(f"Observations  : {len(result.observations)} hourly points")
    print(f"Mapped Slices : {len(bundle.segments)} WeatherSegments totaling {sum(s.duration_hours for s in bundle.segments):.2f}h")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
