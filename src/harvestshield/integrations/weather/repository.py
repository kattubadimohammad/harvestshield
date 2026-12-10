"""SQLite persistence, freshness evaluation, and WeatherSegment mapping for Open-Meteo data."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from harvestshield.authz.models import AuthorizationContext, Permission
from harvestshield.authz.service import record_authorization_denial, require_permission
from harvestshield.db.connection import execute_backend_sql
from harvestshield.engine.models import WeatherSegment
from harvestshield.integrations.weather.exceptions import (
    IncompleteWeatherDataError,
    WeatherDataUnavailableError,
    WeatherError,
    WeatherValidationError,
)
from harvestshield.integrations.weather.models import (
    HourlyWeatherPoint,
    WeatherFetchResult,
    WeatherFreshnessStatus,
    WeatherTimelineBundle,
)
from harvestshield.integrations.weather.open_meteo import (
    OpenMeteoClient,
    compute_required_hour_buckets,
)


def _to_iso_z(dt: datetime) -> str:
    if dt.tzinfo is None:
        raise ValueError("Datetime must be timezone-aware")
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _from_iso_utc(raw: str) -> datetime:
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        raise WeatherValidationError(f"Stored weather timestamp lacks timezone: {raw!r}")
    return dt.astimezone(timezone.utc)


def _round_coord(val: float) -> float:
    return round(val, 4)


def _require_weather_actor(
    conn: Any, actor: AuthorizationContext | None
) -> AuthorizationContext:
    authorized = require_permission(
        actor, Permission.MARKET_WEATHER_FETCH, conn=conn
    )
    if (
        not authorized.organization_id
        or authorized.organization_status != "active"
    ):
        record_authorization_denial(conn, authorized)
        raise PermissionError(
            "Authorization denied: active organization context is required."
        )
    return authorized


def _batch_belongs_to_actor(
    conn: Any,
    actor: AuthorizationContext,
    batch_id: str,
    *,
    lock: bool = False,
) -> bool:
    if not actor.organization_id:
        return False
    suffix = (
        " FOR UPDATE"
        if lock and getattr(conn, "backend", None) == "postgresql"
        else ""
    )
    row = execute_backend_sql(
        conn,
        sqlite_sql="""
        SELECT 1 FROM harvest_batches
        WHERE organization_id = ? AND batch_id = ?
        """,
        postgres_sql=f"""
        SELECT 1 FROM harvest_batches
        WHERE organization_id = %s AND batch_id = %s{suffix}
        """,
        params=(actor.organization_id, batch_id),
    ).fetchone()
    return row is not None


def _deny_batch_access(conn: Any, actor: AuthorizationContext) -> None:
    record_authorization_denial(conn, actor)
    raise PermissionError(
        "Authorization denied: batch is unavailable in the active organization."
    )


def save_weather_observations(
    conn: Any,
    fetch_result: WeatherFetchResult,
    *,
    actor: AuthorizationContext | None = None,
    batch_id: str | None = None,
) -> int:
    """Persist shared observations and optional organization-owned batch links."""
    authorized = _require_weather_actor(conn, actor)
    if fetch_result.weather_source_mode == "user_override_assumption":
        raise ValueError("User weather assumptions are transient and cannot be persisted.")
    lat = _round_coord(fetch_result.origin_latitude)
    lon = _round_coord(fetch_result.origin_longitude)
    fetched_iso = _to_iso_z(fetch_result.fetched_at)
    associated_iso = _to_iso_z(datetime.now(timezone.utc))
    count = 0

    with conn:
        raw_connection = getattr(conn, "raw_connection", conn)
        if (
            getattr(conn, "backend", "sqlite") == "sqlite"
            and not raw_connection.in_transaction
        ):
            raw_connection.execute("BEGIN")
        denied_batch = (
            batch_id is not None
            and not _batch_belongs_to_actor(conn, authorized, batch_id, lock=True)
        )
        if not denied_batch:
            for obs in fetch_result.observations:
                hour_iso = _to_iso_z(obs.forecast_hour_utc)
                execute_backend_sql(
                    conn,
                    sqlite_sql="""
                    INSERT INTO weather_observations (
                        latitude, longitude, forecast_hour_utc,
                        temperature_2m_c, relative_humidity_pct, weather_source_mode, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(latitude, longitude, forecast_hour_utc, weather_source_mode)
                    DO UPDATE SET
                        temperature_2m_c = excluded.temperature_2m_c,
                        relative_humidity_pct = excluded.relative_humidity_pct,
                        fetched_at = excluded.fetched_at
                    """,
                    postgres_sql="""
                    INSERT INTO weather_observations (
                        latitude, longitude, forecast_hour_utc,
                        temperature_2m_c, relative_humidity_pct, weather_source_mode, fetched_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT(latitude, longitude, forecast_hour_utc, weather_source_mode)
                    DO UPDATE SET
                        temperature_2m_c = EXCLUDED.temperature_2m_c,
                        relative_humidity_pct = EXCLUDED.relative_humidity_pct,
                        fetched_at = EXCLUDED.fetched_at
                    """,
                    params=(
                        lat,
                        lon,
                        hour_iso,
                        obs.temperature_2m_c,
                        obs.relative_humidity_pct,
                        fetch_result.weather_source_mode,
                        fetched_iso,
                    ),
                )
                count += 1
                if batch_id is not None:
                    weather_row = execute_backend_sql(
                        conn,
                        sqlite_sql="""
                        SELECT weather_id FROM weather_observations
                        WHERE latitude = ? AND longitude = ?
                          AND forecast_hour_utc = ? AND weather_source_mode = ?
                        """,
                        postgres_sql="""
                        SELECT weather_id FROM weather_observations
                        WHERE latitude = %s AND longitude = %s
                          AND forecast_hour_utc = %s AND weather_source_mode = %s
                        """,
                        params=(lat, lon, hour_iso, fetch_result.weather_source_mode),
                    ).fetchone()
                    if weather_row is None:
                        raise RuntimeError("Persisted weather observation could not be reloaded.")
                    execute_backend_sql(
                        conn,
                        sqlite_sql="""
                        INSERT INTO batch_weather_associations (
                            organization_id, batch_id, weather_id, associated_at
                        ) VALUES (?, ?, ?, ?)
                        ON CONFLICT (organization_id, batch_id, weather_id) DO NOTHING
                        """,
                        postgres_sql="""
                        INSERT INTO batch_weather_associations (
                            organization_id, batch_id, weather_id, associated_at
                        ) VALUES (%s, %s, %s, %s)
                        ON CONFLICT (organization_id, batch_id, weather_id) DO NOTHING
                        """,
                        params=(
                            authorized.organization_id,
                            batch_id,
                            weather_row["weather_id"],
                            associated_iso,
                        ),
                    )

    if batch_id is not None and denied_batch:
        _deny_batch_access(conn, authorized)
    return count


def load_batch_weather_associations(
    conn: Any,
    *,
    actor: AuthorizationContext | None,
    batch_id: str,
) -> tuple[dict[str, Any], ...]:
    """Read only the active organization's private weather-to-batch associations."""
    authorized = _require_weather_actor(conn, actor)
    if not _batch_belongs_to_actor(conn, authorized, batch_id):
        _deny_batch_access(conn, authorized)
    rows = execute_backend_sql(
        conn,
        sqlite_sql="""
        SELECT a.batch_id, a.weather_id, a.associated_at
        FROM batch_weather_associations a
        WHERE a.organization_id = ? AND a.batch_id = ?
        ORDER BY a.associated_at, a.weather_id
        """,
        postgres_sql="""
        SELECT a.batch_id, a.weather_id, a.associated_at
        FROM batch_weather_associations a
        WHERE a.organization_id = %s AND a.batch_id = %s
        ORDER BY a.associated_at, a.weather_id
        """,
        params=(authorized.organization_id, batch_id),
    ).fetchall()
    return tuple(dict(row) for row in rows)


def load_cached_weather(
    conn: Any,
    *,
    latitude: float,
    longitude: float,
    now_utc: datetime,
    fresh_ttl_hours: int = 3,
    stale_ttl_hours: int = 12,
    required_start_utc: datetime | None = None,
    required_duration_hours: float | None = None,
) -> WeatherFetchResult | None:
    """Load non-expired cached weather observations covering any required transit window."""
    if now_utc.tzinfo is None:
        raise ValueError("now_utc must be timezone-aware")
    if (required_start_utc is None) != (required_duration_hours is None):
        raise ValueError("required_start_utc and required_duration_hours must be supplied together")
    now_utc = now_utc.astimezone(timezone.utc)

    lat = _round_coord(latitude)
    lon = _round_coord(longitude)

    rows = execute_backend_sql(
        conn,
        sqlite_sql="""
        SELECT forecast_hour_utc, temperature_2m_c, relative_humidity_pct,
               weather_source_mode, fetched_at
        FROM weather_observations
        WHERE latitude = ?
          AND longitude = ?
          AND weather_source_mode IN ('api_observed_forecast', 'cached_api_snapshot')
        ORDER BY forecast_hour_utc ASC, fetched_at DESC
        """,
        postgres_sql="""
        SELECT forecast_hour_utc, temperature_2m_c, relative_humidity_pct,
               weather_source_mode, fetched_at
        FROM weather_observations
        WHERE latitude = %s
          AND longitude = %s
          AND weather_source_mode IN ('api_observed_forecast', 'cached_api_snapshot')
        ORDER BY forecast_hour_utc ASC, fetched_at DESC
        """,
        params=(lat, lon),
    ).fetchall()

    if not rows:
        return None

    by_hour: dict[datetime, tuple[HourlyWeatherPoint, datetime]] = {}
    for row in rows:
        hour_dt = _from_iso_utc(row["forecast_hour_utc"])
        fetched_dt = _from_iso_utc(row["fetched_at"])
        existing = by_hour.get(hour_dt)
        if existing is None or fetched_dt > existing[1]:
            pt = HourlyWeatherPoint(
                forecast_hour_utc=hour_dt,
                temperature_2m_c=float(row["temperature_2m_c"]),
                relative_humidity_pct=float(row["relative_humidity_pct"]),
            )
            by_hour[hour_dt] = (pt, fetched_dt)

    if required_start_utc is not None and required_duration_hours is not None:
        required_hours = [
            bucket[0]
            for bucket in compute_required_hour_buckets(
                start_utc=required_start_utc,
                duration_hours=required_duration_hours,
            )
        ]
        missing = [h for h in required_hours if h not in by_hour]
        if missing:
            # Recently fetched cache that does not cover the required transit window is unusable.
            return None
        relevant_items = [by_hour[h] for h in required_hours]
    else:
        relevant_items = sorted(by_hour.values(), key=lambda item: item[0].forecast_hour_utc)

    oldest_fetch = min(item[1] for item in relevant_items)
    age_hours = (now_utc - oldest_fetch).total_seconds() / 3600.0
    if age_hours < 0.0:
        raise WeatherValidationError(
            f"Cached weather fetched_at ({oldest_fetch.isoformat()}) is in the future relative to {now_utc.isoformat()}"
        )
    if age_hours > float(stale_ttl_hours):
        return None

    freshness: WeatherFreshnessStatus = (
        "cached_fresh" if age_hours <= float(fresh_ttl_hours) else "cached_stale"
    )
    ordered_all = sorted(by_hour.values(), key=lambda item: item[0].forecast_hour_utc)
    return WeatherFetchResult(
        origin_latitude=latitude,
        origin_longitude=longitude,
        grid_latitude=None,
        grid_longitude=None,
        fetched_at=oldest_fetch,
        weather_source_mode="cached_api_snapshot",
        freshness_status=freshness,
        observations=tuple(item[0] for item in ordered_all),
    )


def get_weather_for_origin(
    *,
    conn: Any,
    client: OpenMeteoClient,
    actor: AuthorizationContext | None = None,
    latitude: float,
    longitude: float,
    now_utc: datetime,
    batch_id: str | None = None,
    fresh_ttl_hours: int = 3,
    stale_ttl_hours: int = 12,
    required_start_utc: datetime | None = None,
    required_duration_hours: float | None = None,
    allow_nulls_outside_window: bool = False,
) -> tuple[WeatherFetchResult, tuple[str, ...]]:
    """Fetch live Open-Meteo weather, persist to SQLite, or fall back to valid SQLite cache."""
    authorized = _require_weather_actor(conn, actor)
    if batch_id is not None and not _batch_belongs_to_actor(
        conn, authorized, batch_id
    ):
        _deny_batch_access(conn, authorized)
    if now_utc.tzinfo is None:
        raise ValueError("now_utc must be timezone-aware")

    try:
        live_res = client.fetch_hourly_forecast(
            latitude=latitude,
            longitude=longitude,
            required_start_utc=required_start_utc,
            required_duration_hours=required_duration_hours,
            allow_nulls_outside_window=allow_nulls_outside_window,
        )
        save_weather_observations(conn, live_res, actor=authorized, batch_id=batch_id)
        warnings: tuple[str, ...] = (
            ("WEATHER_OUTSIDE_WINDOW_NULLS_IGNORED",)
            if live_res.skipped_null_hours_utc
            else ()
        )
        return live_res, warnings
    except WeatherError as live_err:
        cached = load_cached_weather(
            conn,
            latitude=latitude,
            longitude=longitude,
            now_utc=now_utc,
            fresh_ttl_hours=fresh_ttl_hours,
            stale_ttl_hours=stale_ttl_hours,
            required_start_utc=required_start_utc,
            required_duration_hours=required_duration_hours,
        )
        if cached is None:
            raise WeatherDataUnavailableError(
                f"Live Open-Meteo request failed ({live_err}) and no non-expired cached "
                f"weather observations cover the required window within {stale_ttl_hours}h "
                f"for ({latitude}, {longitude})."
            ) from live_err

        fallback_warnings = ["WEATHER_FALLBACK_TO_CACHED_SNAPSHOT"]
        if cached.freshness_status == "cached_stale":
            fallback_warnings.append("WEATHER_DATA_STALE")
        return cached, tuple(fallback_warnings)


def build_transit_weather_segments(
    *,
    fetch_result: WeatherFetchResult,
    transit_start_utc: datetime,
    transit_hours: float,
    crate_heat_offset_c: float = 0.0,
    extra_warnings: tuple[str, ...] = (),
) -> WeatherTimelineBundle:
    """Slice hourly origin observations into contiguous non-overlapping WeatherSegments."""
    if transit_start_utc.tzinfo is None:
        raise ValueError("transit_start_utc must be timezone-aware")
    if transit_hours <= 0.0:
        raise ValueError(f"transit_hours must be > 0, got {transit_hours}")

    start_utc = transit_start_utc.astimezone(timezone.utc)
    end_utc = start_utc.replace() + (
        compute_required_hour_buckets(start_utc=start_utc, duration_hours=transit_hours)[-1][2]
        - compute_required_hour_buckets(start_utc=start_utc, duration_hours=transit_hours)[0][1]
    )
    obs_by_hour: dict[datetime, HourlyWeatherPoint] = {
        pt.forecast_hour_utc: pt for pt in fetch_result.observations
    }

    slices = compute_required_hour_buckets(start_utc=start_utc, duration_hours=transit_hours)
    segments: list[WeatherSegment] = []
    segment_intervals_utc: list[dict[str, object]] = []

    for hour_bucket, seg_start, seg_end, duration_h in slices:
        point = obs_by_hour.get(hour_bucket)
        if point is None:
            raise IncompleteWeatherDataError(
                f"Missing hourly weather observation for {_to_iso_z(hour_bucket)}; "
                "cannot evaluate transit window without complete weather coverage."
            )
        segments.append(
            WeatherSegment(
                duration_hours=duration_h,
                air_temp_c=point.temperature_2m_c,
                relative_humidity_pct=point.relative_humidity_pct,
                crate_heat_offset_c=crate_heat_offset_c,
                segment_kind="ambient_transit",
            )
        )
        segment_intervals_utc.append(
            {
                "forecast_hour_utc": _to_iso_z(hour_bucket),
                "segment_start_utc": _to_iso_z(seg_start),
                "segment_end_utc": _to_iso_z(seg_end),
                "duration_hours": duration_h,
                "air_temp_c": point.temperature_2m_c,
                "relative_humidity_pct": point.relative_humidity_pct,
                "crate_heat_offset_c": crate_heat_offset_c,
            }
        )

    warnings = list(extra_warnings)
    if fetch_result.freshness_status == "cached_stale" and "WEATHER_DATA_STALE" not in warnings:
        warnings.append("WEATHER_DATA_STALE")
    if fetch_result.skipped_null_hours_utc and "WEATHER_OUTSIDE_WINDOW_NULLS_IGNORED" not in warnings:
        warnings.append("WEATHER_OUTSIDE_WINDOW_NULLS_IGNORED")

    assumptions = (
        "Origin-Anchored Weather Proxy (origin_anchored_proxy_not_route_wide): hourly forecast at "
        "harvest origin coordinates (does not claim route-wide microclimate accuracy).",
        f"Crate Heat Offset Assumption: {crate_heat_offset_c:+.2f} C added to ambient air temp.",
    )
    audit_snapshot: dict[str, object] = {
        "exposure_scope": "origin_anchored_proxy_not_route_wide",
        "freshness_status": fetch_result.freshness_status,
        "weather_source_mode": fetch_result.weather_source_mode,
        "origin_latitude": fetch_result.origin_latitude,
        "origin_longitude": fetch_result.origin_longitude,
        "grid_latitude": fetch_result.grid_latitude,
        "grid_longitude": fetch_result.grid_longitude,
        "fetched_at": _to_iso_z(fetch_result.fetched_at),
        "transit_start_utc": _to_iso_z(start_utc),
        "transit_end_utc": _to_iso_z(end_utc),
        "transit_hours": transit_hours,
        "crate_heat_offset_c": crate_heat_offset_c,
        "segment_count": len(segments),
        "segment_intervals_utc": segment_intervals_utc,
        "skipped_null_hours_utc": [_to_iso_z(h) for h in fetch_result.skipped_null_hours_utc],
        "assumptions": list(assumptions),
        "warnings": warnings,
    }

    return WeatherTimelineBundle(
        segments=segments,
        freshness_status=fetch_result.freshness_status,
        weather_source_mode=fetch_result.weather_source_mode,
        crate_heat_offset_c=crate_heat_offset_c,
        assumptions=assumptions,
        warnings=tuple(warnings),
        audit_snapshot=audit_snapshot,
    )
