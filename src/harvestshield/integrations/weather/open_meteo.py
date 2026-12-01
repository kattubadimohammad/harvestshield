"""Open-Meteo Forecast API client with strict unit/schema validation, timeouts, and retries."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import requests

from harvestshield.integrations.weather.exceptions import (
    IncompleteWeatherDataError,
    WeatherApiError,
    WeatherTimeoutError,
    WeatherValidationError,
)
from harvestshield.integrations.weather.models import HourlyWeatherPoint, WeatherFetchResult

DEFAULT_OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})


@dataclass(frozen=True, slots=True)
class OpenMeteoConfig:
    """Configurable Open-Meteo endpoint, timeout, and retry settings."""

    base_url: str = DEFAULT_OPEN_METEO_URL
    timeout_seconds: float = 5.0
    max_retries: int = 2
    backoff_seconds: float = 0.5
    forecast_days: int = 3

    def __post_init__(self) -> None:
        if self.timeout_seconds <= 0.0:
            raise ValueError("timeout_seconds must be > 0")
        if self.max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        if self.backoff_seconds < 0.0:
            raise ValueError("backoff_seconds must be >= 0")
        if not (1 <= self.forecast_days <= 16):
            raise ValueError("forecast_days must be in [1, 16]")


def compute_required_hour_buckets(
    *,
    start_utc: datetime,
    duration_hours: float,
) -> list[tuple[datetime, datetime, datetime, float]]:
    """Return exact non-overlapping (hour_bucket_utc, seg_start_utc, seg_end_utc, seg_hours) slices."""
    if start_utc.tzinfo is None:
        raise ValueError("start_utc must be timezone-aware")
    if duration_hours <= 0.0:
        raise ValueError(f"duration_hours must be > 0, got {duration_hours}")

    norm_start = start_utc.astimezone(timezone.utc)
    norm_end = norm_start + timedelta(hours=duration_hours)
    hour_cursor = norm_start.replace(minute=0, second=0, microsecond=0)

    slices: list[tuple[datetime, datetime, datetime, float]] = []
    while hour_cursor < norm_end:
        next_hour = hour_cursor + timedelta(hours=1)
        seg_start = max(norm_start, hour_cursor)
        seg_end = min(norm_end, next_hour)
        seg_hours = (seg_end - seg_start).total_seconds() / 3600.0
        if seg_hours > 0.0:
            slices.append((hour_cursor, seg_start, seg_end, seg_hours))
        hour_cursor = next_hour
    return slices


def _parse_open_meteo_timestamp(raw_ts: object, default_tz: timezone) -> datetime:
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        raise WeatherValidationError(f"Invalid hourly timestamp entry: {raw_ts!r}")
    cleaned = raw_ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise WeatherValidationError(f"Unparseable Open-Meteo timestamp: {raw_ts!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=default_tz)
    return dt.astimezone(timezone.utc)


def _is_missing_or_non_finite(raw: object) -> bool:
    if raw is None or isinstance(raw, bool):
        return True
    if isinstance(raw, (int, float)):
        return not math.isfinite(float(raw))
    return False


def _validate_numeric_value(raw: object, field_name: str, index: int, ts: str) -> float:
    if _is_missing_or_non_finite(raw):
        raise IncompleteWeatherDataError(
            f"Missing {field_name} at index {index} ({ts}); never substituting zero."
        )
    if not isinstance(raw, (int, float)):
        raise WeatherValidationError(
            f"Non-numeric {field_name} at index {index} ({ts}): {raw!r}"
        )
    return float(raw)


def parse_open_meteo_payload(
    *,
    payload: object,
    origin_latitude: float,
    origin_longitude: float,
    fetched_at: datetime,
    required_start_utc: datetime | None = None,
    required_duration_hours: float | None = None,
    allow_nulls_outside_window: bool = False,
) -> WeatherFetchResult:
    """Validate and normalize a raw Open-Meteo JSON response into UTC HourlyWeatherPoints."""
    if not isinstance(payload, dict):
        raise WeatherValidationError("Open-Meteo response JSON must be an object")

    if payload.get("error"):
        reason = payload.get("reason", "Unknown Open-Meteo API error")
        raise WeatherApiError(f"Open-Meteo returned error payload: {reason}")

    units = payload.get("hourly_units")
    if not isinstance(units, dict):
        raise WeatherValidationError("Missing or invalid 'hourly_units' object in Open-Meteo response")

    temp_unit = units.get("temperature_2m")
    if temp_unit not in {"°C", "C"}:
        raise WeatherValidationError(
            f"Expected Celsius unit ('°C') for temperature_2m, got {temp_unit!r}"
        )
    rh_unit = units.get("relative_humidity_2m")
    if rh_unit != "%":
        raise WeatherValidationError(
            f"Expected percentage unit ('%') for relative_humidity_2m, got {rh_unit!r}"
        )

    hourly = payload.get("hourly")
    if not isinstance(hourly, dict):
        raise WeatherValidationError("Missing or invalid 'hourly' object in Open-Meteo response")

    times = hourly.get("time")
    temps = hourly.get("temperature_2m")
    rhs = hourly.get("relative_humidity_2m")
    if not isinstance(times, list) or not isinstance(temps, list) or not isinstance(rhs, list):
        raise WeatherValidationError(
            "Open-Meteo 'hourly' must contain list fields: time, temperature_2m, relative_humidity_2m"
        )
    if not times:
        raise IncompleteWeatherDataError("Open-Meteo 'hourly.time' array is empty")
    if not (len(times) == len(temps) == len(rhs)):
        raise WeatherValidationError(
            f"Mismatched Open-Meteo hourly array lengths: time={len(times)}, "
            f"temperature_2m={len(temps)}, relative_humidity_2m={len(rhs)}"
        )

    if (required_start_utc is None) != (required_duration_hours is None):
        raise ValueError("required_start_utc and required_duration_hours must be supplied together")

    required_hours: set[datetime] | None = None
    if required_start_utc is not None and required_duration_hours is not None:
        required_hours = {
            bucket[0]
            for bucket in compute_required_hour_buckets(
                start_utc=required_start_utc,
                duration_hours=required_duration_hours,
            )
        }

    utc_offset = payload.get("utc_offset_seconds", 0)
    if not isinstance(utc_offset, int) or isinstance(utc_offset, bool):
        raise WeatherValidationError(f"Invalid utc_offset_seconds: {utc_offset!r}")
    default_tz = timezone(timedelta(seconds=utc_offset))

    points: list[HourlyWeatherPoint] = []
    skipped_null_hours: list[datetime] = []
    for idx, (raw_t, raw_temp, raw_rh) in enumerate(zip(times, temps, rhs)):
        dt_utc = _parse_open_meteo_timestamp(raw_t, default_tz)
        has_null = _is_missing_or_non_finite(raw_temp) or _is_missing_or_non_finite(raw_rh)
        if has_null:
            is_outside_window = (
                allow_nulls_outside_window
                and required_hours is not None
                and dt_utc not in required_hours
            )
            if is_outside_window:
                skipped_null_hours.append(dt_utc)
                continue

        temp_c = _validate_numeric_value(raw_temp, "temperature_2m", idx, str(raw_t))
        rh_pct = _validate_numeric_value(raw_rh, "relative_humidity_2m", idx, str(raw_t))
        try:
            point = HourlyWeatherPoint(
                forecast_hour_utc=dt_utc,
                temperature_2m_c=temp_c,
                relative_humidity_pct=rh_pct,
            )
        except ValueError as exc:
            raise WeatherValidationError(f"Invalid weather value at index {idx}: {exc}") from exc
        points.append(point)

    if not points:
        raise IncompleteWeatherDataError("No valid non-null weather observations remained in payload")

    if required_hours is not None:
        available_hours = {pt.forecast_hour_utc for pt in points}
        missing_hours = sorted(required_hours - available_hours)
        if missing_hours:
            raise IncompleteWeatherDataError(
                "Open-Meteo payload does not cover required transit window hours: "
                + ", ".join(h.isoformat() for h in missing_hours)
            )

    grid_lat = payload.get("latitude")
    grid_lon = payload.get("longitude")
    return WeatherFetchResult(
        origin_latitude=origin_latitude,
        origin_longitude=origin_longitude,
        grid_latitude=float(grid_lat) if isinstance(grid_lat, (int, float)) else None,
        grid_longitude=float(grid_lon) if isinstance(grid_lon, (int, float)) else None,
        fetched_at=fetched_at,
        weather_source_mode="api_observed_forecast",
        freshness_status="live",
        observations=tuple(points),
        skipped_null_hours_utc=tuple(skipped_null_hours),
    )


class OpenMeteoClient:
    """Testable HTTP client for Open-Meteo hourly temperature and relative humidity."""

    def __init__(
        self,
        config: OpenMeteoConfig | None = None,
        *,
        session: requests.Session | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.config = config or OpenMeteoConfig()
        self._session = session or requests.Session()
        self._sleep = sleep_fn
        self._clock = clock_fn

    def fetch_hourly_forecast(
        self,
        *,
        latitude: float,
        longitude: float,
        forecast_days: int | None = None,
        required_start_utc: datetime | None = None,
        required_duration_hours: float | None = None,
        allow_nulls_outside_window: bool = False,
    ) -> WeatherFetchResult:
        """Fetch and validate hourly temperature_2m (°C) and relative_humidity_2m (%)."""
        if not (-90.0 <= latitude <= 90.0):
            raise ValueError(f"latitude must be in [-90, 90], got {latitude}")
        if not (-180.0 <= longitude <= 180.0):
            raise ValueError(f"longitude must be in [-180, 180], got {longitude}")

        days = forecast_days if forecast_days is not None else self.config.forecast_days
        if not (1 <= days <= 16):
            raise ValueError(f"forecast_days must be in [1, 16], got {days}")

        params = {
            "latitude": latitude,
            "longitude": longitude,
            "hourly": "temperature_2m,relative_humidity_2m",
            "forecast_days": days,
            "timezone": "UTC",
            "temperature_unit": "celsius",
        }

        last_exc: Exception | None = None
        for attempt in range(self.config.max_retries + 1):
            try:
                response = self._session.get(
                    self.config.base_url,
                    params=params,
                    timeout=self.config.timeout_seconds,
                )
            except requests.Timeout as exc:
                last_exc = exc
                if attempt < self.config.max_retries:
                    self._sleep(self.config.backoff_seconds * (2**attempt))
                    continue
                raise WeatherTimeoutError(
                    f"Open-Meteo request timed out after {self.config.max_retries + 1} attempts"
                ) from exc
            except requests.RequestException as exc:
                last_exc = exc
                if attempt < self.config.max_retries:
                    self._sleep(self.config.backoff_seconds * (2**attempt))
                    continue
                raise WeatherApiError(f"Open-Meteo connection failed: {exc}") from exc

            if response.status_code in _RETRYABLE_STATUS_CODES:
                last_exc = WeatherApiError(
                    f"Open-Meteo transient HTTP {response.status_code}"
                )
                if attempt < self.config.max_retries:
                    self._sleep(self.config.backoff_seconds * (2**attempt))
                    continue
                raise WeatherApiError(
                    f"Open-Meteo HTTP {response.status_code} after {self.config.max_retries + 1} attempts"
                )

            if response.status_code >= 400:
                raise WeatherApiError(
                    f"Open-Meteo HTTP {response.status_code}: {response.text[:200]}"
                )

            try:
                payload = response.json()
            except ValueError as exc:
                raise WeatherValidationError(f"Open-Meteo returned invalid JSON: {exc}") from exc

            fetched_at = self._clock()
            if fetched_at.tzinfo is None:
                fetched_at = fetched_at.replace(tzinfo=timezone.utc)
            return parse_open_meteo_payload(
                payload=payload,
                origin_latitude=latitude,
                origin_longitude=longitude,
                fetched_at=fetched_at,
                required_start_utc=required_start_utc,
                required_duration_hours=required_duration_hours,
                allow_nulls_outside_window=allow_nulls_outside_window,
            )

        raise WeatherApiError(f"Open-Meteo request failed: {last_exc}")
