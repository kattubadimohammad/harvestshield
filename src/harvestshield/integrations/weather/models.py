"""Typed models for Open-Meteo hourly observations, freshness status, and audit bundles."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from harvestshield.engine.models import WeatherSegment

WeatherFreshnessStatus = Literal[
    "live",
    "cached_fresh",
    "cached_stale",
    "user_override",
    "unavailable",
]
WeatherSourceMode = Literal[
    "api_observed_forecast",
    "cached_api_snapshot",
    "user_override_assumption",
]


def _ensure_utc_dt(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("Timestamp must be timezone-aware")
    return dt.astimezone(timezone.utc)


class HourlyWeatherPoint(BaseModel):
    """Validated hourly temperature and relative humidity point in UTC."""

    forecast_hour_utc: datetime
    temperature_2m_c: float = Field(gt=-60.0, lt=70.0, allow_inf_nan=False)
    relative_humidity_pct: float = Field(ge=0.0, le=100.0, allow_inf_nan=False)

    @field_validator("forecast_hour_utc")
    @classmethod
    def require_tz_aware_utc(cls, value: datetime) -> datetime:
        return _ensure_utc_dt(value)


class WeatherFetchResult(BaseModel):
    """Normalized hourly weather observations with origin, grid, and retrieval provenance."""

    origin_latitude: float = Field(ge=-90.0, le=90.0)
    origin_longitude: float = Field(ge=-180.0, le=180.0)
    grid_latitude: float | None = Field(default=None, ge=-90.0, le=90.0)
    grid_longitude: float | None = Field(default=None, ge=-180.0, le=180.0)
    fetched_at: datetime
    weather_source_mode: WeatherSourceMode
    freshness_status: WeatherFreshnessStatus
    observations: tuple[HourlyWeatherPoint, ...] = Field(min_length=1)
    skipped_null_hours_utc: tuple[datetime, ...] = ()

    @field_validator("fetched_at")
    @classmethod
    def require_fetched_at_utc(cls, value: datetime) -> datetime:
        return _ensure_utc_dt(value)


class WeatherTimelineBundle(BaseModel):
    """Mapped WeatherSegments plus origin-proxy assumptions and full audit metadata."""

    segments: list[WeatherSegment] = Field(min_length=1)
    freshness_status: WeatherFreshnessStatus
    weather_source_mode: WeatherSourceMode
    crate_heat_offset_c: float
    exposure_scope: Literal["origin_anchored_proxy_not_route_wide"] = (
        "origin_anchored_proxy_not_route_wide"
    )
    assumptions: tuple[str, ...]
    warnings: tuple[str, ...]
    audit_snapshot: dict[str, object]
