"""Tests for Open-Meteo weather integration, caching, timezone handling, and Milestone 2 bridge."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from authz_test_utils import create_test_admin_context, create_test_context
from harvestshield.authz import AuthorizationContext, Role, assign_organization_role
import requests

from harvestshield.domain.crop_registry import CropRegistry
from harvestshield.engine import (
    BatchInput,
    CostConfigInput,
    DispatchCandidateInput,
    MarketQuoteInput,
    PriceAdjustmentConfig,
    run_dispatch_optimization,
    save_recommendation_run,
)
from harvestshield.integrations.weather import (
    IncompleteWeatherDataError,
    OpenMeteoClient,
    OpenMeteoConfig,
    WeatherApiError,
    WeatherDataUnavailableError,
    WeatherTimeoutError,
    WeatherValidationError,
    build_transit_weather_segments,
    get_weather_for_origin,
    load_batch_weather_associations,
    load_cached_weather,
    parse_open_meteo_payload,
    save_weather_observations,
)
from harvestshield.integrations.weather.models import (
    HourlyWeatherPoint,
    WeatherFetchResult,
    WeatherSourceMode,
)
from harvestshield.ui.batches import register_batch


class _StubResponse:
    def __init__(self, status_code: int, payload: Any, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text or (json.dumps(payload) if isinstance(payload, (dict, list)) else str(payload))

    def json(self) -> Any:
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _StubSession:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def get(self, url: str, *, params: dict[str, Any], timeout: float) -> _StubResponse:
        self.calls.append({"url": url, "params": params, "timeout": timeout})
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _sample_open_meteo_payload() -> dict[str, Any]:
    return {
        "latitude": 18.125,
        "longitude": 74.625,
        "utc_offset_seconds": 0,
        "timezone": "GMT",
        "hourly_units": {
            "time": "iso8601",
            "temperature_2m": "°C",
            "relative_humidity_2m": "%",
        },
        "hourly": {
            "time": [
                "2026-11-28T06:00",
                "2026-11-28T07:00",
                "2026-11-28T08:00",
                "2026-11-28T09:00",
            ],
            "temperature_2m": [28.0, 30.0, 32.0, 33.0],
            "relative_humidity_2m": [60, 55, 50, 48],
        },
    }


def test_open_meteo_fetch_success_and_query_params() -> None:
    fixed_now = datetime(2026, 11, 28, 5, 30, tzinfo=timezone.utc)
    session = _StubSession([_StubResponse(200, _sample_open_meteo_payload())])
    client = OpenMeteoClient(
        OpenMeteoConfig(timeout_seconds=4.0, max_retries=1, backoff_seconds=0.0, forecast_days=2),
        session=session,  # type: ignore[arg-type]
        sleep_fn=lambda _: None,
        clock_fn=lambda: fixed_now,
    )

    result = client.fetch_hourly_forecast(latitude=18.15, longitude=74.58)
    assert len(session.calls) == 1
    assert session.calls[0]["params"]["hourly"] == "temperature_2m,relative_humidity_2m"
    assert session.calls[0]["params"]["timezone"] == "UTC"
    assert session.calls[0]["timeout"] == 4.0

    assert result.freshness_status == "live"
    assert result.weather_source_mode == "api_observed_forecast"
    assert result.grid_latitude == 18.125
    assert result.grid_longitude == 74.625
    assert len(result.observations) == 4
    assert result.observations[0].forecast_hour_utc == datetime(2026, 11, 28, 6, 0, tzinfo=timezone.utc)
    assert result.observations[2].temperature_2m_c == 32.0
    assert result.observations[2].relative_humidity_pct == 50.0


def test_missing_temperature_or_humidity_never_defaults_to_zero() -> None:
    payload_missing_temp = _sample_open_meteo_payload()
    payload_missing_temp["hourly"]["temperature_2m"][1] = None
    with pytest.raises(IncompleteWeatherDataError, match="never substituting zero"):
        parse_open_meteo_payload(
            payload=payload_missing_temp,
            origin_latitude=18.15,
            origin_longitude=74.58,
            fetched_at=datetime(2026, 11, 28, 5, 30, tzinfo=timezone.utc),
        )

    payload_missing_rh = _sample_open_meteo_payload()
    payload_missing_rh["hourly"]["relative_humidity_2m"][2] = None
    with pytest.raises(IncompleteWeatherDataError, match="never substituting zero"):
        parse_open_meteo_payload(
            payload=payload_missing_rh,
            origin_latitude=18.15,
            origin_longitude=74.58,
            fetched_at=datetime(2026, 11, 28, 5, 30, tzinfo=timezone.utc),
        )


def test_invalid_response_structures_and_units_rejected() -> None:
    now = datetime(2026, 11, 28, 5, 30, tzinfo=timezone.utc)

    # Wrong temperature unit (°F instead of °C).
    bad_unit = _sample_open_meteo_payload()
    bad_unit["hourly_units"]["temperature_2m"] = "°F"
    with pytest.raises(WeatherValidationError, match="Celsius"):
        parse_open_meteo_payload(payload=bad_unit, origin_latitude=18.15, origin_longitude=74.58, fetched_at=now)

    # Mismatched array lengths.
    bad_len = _sample_open_meteo_payload()
    bad_len["hourly"]["temperature_2m"].pop()
    with pytest.raises(WeatherValidationError, match="Mismatched"):
        parse_open_meteo_payload(payload=bad_len, origin_latitude=18.15, origin_longitude=74.58, fetched_at=now)

    # Invalid JSON from HTTP layer.
    session = _StubSession([_StubResponse(200, ValueError("bad json"), text="<html>502</html>")])
    client = OpenMeteoClient(session=session, sleep_fn=lambda _: None)  # type: ignore[arg-type]
    with pytest.raises(WeatherValidationError, match="invalid JSON"):
        client.fetch_hourly_forecast(latitude=18.15, longitude=74.58)


def test_timeout_connection_and_retry_handling() -> None:
    # Transient timeout + 503 followed by 200 succeeds after retries.
    session_recover = _StubSession(
        [
            requests.Timeout("read timed out"),
            _StubResponse(503, {"error": True}, text="Service Unavailable"),
            _StubResponse(200, _sample_open_meteo_payload()),
        ]
    )
    sleeps: list[float] = []
    client = OpenMeteoClient(
        OpenMeteoConfig(max_retries=2, backoff_seconds=0.25),
        session=session_recover,  # type: ignore[arg-type]
        sleep_fn=sleeps.append,
    )
    res = client.fetch_hourly_forecast(latitude=18.15, longitude=74.58)
    assert len(res.observations) == 4
    assert sleeps == [0.25, 0.5]

    # Persistent timeout raises WeatherTimeoutError.
    session_timeout = _StubSession([requests.Timeout("t1"), requests.Timeout("t2")])
    client_timeout = OpenMeteoClient(
        OpenMeteoConfig(max_retries=1, backoff_seconds=0.0),
        session=session_timeout,  # type: ignore[arg-type]
        sleep_fn=lambda _: None,
    )
    with pytest.raises(WeatherTimeoutError, match="timed out"):
        client_timeout.fetch_hourly_forecast(latitude=18.15, longitude=74.58)

    # Connection failure raises WeatherApiError.
    session_conn = _StubSession([requests.ConnectionError("dns failure")])
    client_conn = OpenMeteoClient(
        OpenMeteoConfig(max_retries=0),
        session=session_conn,  # type: ignore[arg-type]
        sleep_fn=lambda _: None,
    )
    with pytest.raises(WeatherApiError, match="connection failed"):
        client_conn.fetch_hourly_forecast(latitude=18.15, longitude=74.58)

    # Non-retryable 400 fails immediately on 1st attempt.
    session_400 = _StubSession([_StubResponse(400, {"error": True}, text="Bad latitude")])
    client_400 = OpenMeteoClient(
        OpenMeteoConfig(max_retries=2),
        session=session_400,  # type: ignore[arg-type]
        sleep_fn=lambda _: None,
    )
    with pytest.raises(WeatherApiError, match="HTTP 400"):
        client_400.fetch_hourly_forecast(latitude=18.15, longitude=74.58)
    assert len(session_400.calls) == 1


def test_timezone_normalization_from_offset() -> None:
    payload = _sample_open_meteo_payload()
    payload["utc_offset_seconds"] = 19800  # +05:30 IST
    payload["hourly"]["time"] = ["2026-11-28T11:30", "2026-11-28T12:30"]
    payload["hourly"]["temperature_2m"] = [29.0, 30.0]
    payload["hourly"]["relative_humidity_2m"] = [55, 52]

    res = parse_open_meteo_payload(
        payload=payload,
        origin_latitude=18.15,
        origin_longitude=74.58,
        fetched_at=datetime(2026, 11, 28, 5, 0, tzinfo=timezone.utc),
    )
    assert res.observations[0].forecast_hour_utc == datetime(2026, 11, 28, 6, 0, tzinfo=timezone.utc)
    assert res.observations[1].forecast_hour_utc == datetime(2026, 11, 28, 7, 0, tzinfo=timezone.utc)


def test_sqlite_persistence_and_fresh_stale_unavailable_cache(
    seeded_conn: sqlite3.Connection,
) -> None:
    actor = create_test_context(seeded_conn, username="weather_operator", role=Role.OPERATOR)
    fetch_time = datetime(2026, 11, 28, 5, 0, tzinfo=timezone.utc)
    live_session = _StubSession([_StubResponse(200, _sample_open_meteo_payload())])
    client_live = OpenMeteoClient(
        session=live_session,  # type: ignore[arg-type]
        sleep_fn=lambda _: None,
        clock_fn=lambda: fetch_time,
    )

    seeded_conn.execute(
        """
        INSERT INTO harvest_batches (
            organization_id, batch_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
            origin_label, origin_lat, origin_lon, effective_quality_factor
        ) VALUES (
            ?, 'batch_wx_1', 'tomato_firm_ripe', 'Lot Wx', '2026-11-28T05:00:00Z', 1000.0,
            'Baramati', 18.15, 74.58, 0.90
        )
        """,
        (actor.organization_id,),
    )

    live_res, live_warnings = get_weather_for_origin(
        conn=seeded_conn,
        client=client_live,
        actor=actor,
        latitude=18.15,
        longitude=74.58,
        now_utc=fetch_time,
        batch_id="batch_wx_1",
    )
    assert live_res.freshness_status == "live"
    assert live_warnings == ()

    stored_count = seeded_conn.execute("SELECT COUNT(*) FROM weather_observations").fetchone()[0]
    assert stored_count == 4

    # Failing live client within 2 hours -> cached_fresh.
    failing_client = OpenMeteoClient(
        OpenMeteoConfig(max_retries=0),
        session=_StubSession([requests.Timeout("down"), requests.Timeout("down"), requests.Timeout("down")]),  # type: ignore[arg-type]
        sleep_fn=lambda _: None,
    )
    fresh_res, fresh_warnings = get_weather_for_origin(
        conn=seeded_conn,
        client=failing_client,
        actor=actor,
        latitude=18.15,
        longitude=74.58,
        now_utc=fetch_time + timedelta(hours=2),
        fresh_ttl_hours=3,
        stale_ttl_hours=12,
    )
    assert fresh_res.freshness_status == "cached_fresh"
    assert fresh_res.weather_source_mode == "cached_api_snapshot"
    assert "WEATHER_FALLBACK_TO_CACHED_SNAPSHOT" in fresh_warnings
    assert "WEATHER_DATA_STALE" not in fresh_warnings

    # Failing live client at 6 hours -> cached_stale with explicit warning.
    stale_res, stale_warnings = get_weather_for_origin(
        conn=seeded_conn,
        client=failing_client,
        actor=actor,
        latitude=18.15,
        longitude=74.58,
        now_utc=fetch_time + timedelta(hours=6),
        fresh_ttl_hours=3,
        stale_ttl_hours=12,
    )
    assert stale_res.freshness_status == "cached_stale"
    assert "WEATHER_DATA_STALE" in stale_warnings

    # Beyond 12h stale TTL -> unavailable (raises WeatherDataUnavailableError).
    assert (
        load_cached_weather(
            seeded_conn,
            latitude=18.15,
            longitude=74.58,
            now_utc=fetch_time + timedelta(hours=13),
            fresh_ttl_hours=3,
            stale_ttl_hours=12,
        )
        is None
    )
    with pytest.raises(WeatherDataUnavailableError):
        get_weather_for_origin(
            conn=seeded_conn,
            client=failing_client,
            actor=actor,
            latitude=18.15,
            longitude=74.58,
            now_utc=fetch_time + timedelta(hours=13),
            fresh_ttl_hours=3,
            stale_ttl_hours=12,
        )


def test_weather_segment_mapping_and_milestone2_engine_integration(
    seeded_conn: sqlite3.Connection,
) -> None:
    actor = create_test_context(seeded_conn, username="weather_operator", role=Role.OPERATOR)
    fetch_time = datetime(2026, 11, 28, 5, 0, tzinfo=timezone.utc)
    fetched = parse_open_meteo_payload(
        payload=_sample_open_meteo_payload(),
        origin_latitude=18.15,
        origin_longitude=74.58,
        fetched_at=fetch_time,
    )
    save_weather_observations(seeded_conn, fetched, actor=actor)

    # Simulate stale cache fallback at 6h -> slice 06:30Z for 2.5h (0.5h @06Z, 1.0h @07Z, 1.0h @08Z).
    cached_stale = load_cached_weather(
        seeded_conn,
        latitude=18.15,
        longitude=74.58,
        now_utc=fetch_time + timedelta(hours=6),
    )
    assert cached_stale is not None

    bundle = build_transit_weather_segments(
        fetch_result=cached_stale,
        transit_start_utc=datetime(2026, 11, 28, 6, 30, tzinfo=timezone.utc),
        transit_hours=2.5,
        crate_heat_offset_c=2.0,
    )
    assert bundle.exposure_scope == "origin_anchored_proxy_not_route_wide"
    assert bundle.freshness_status == "cached_stale"
    assert "WEATHER_DATA_STALE" in bundle.warnings
    assert [s.duration_hours for s in bundle.segments] == [0.5, 1.0, 1.0]
    assert [s.air_temp_c for s in bundle.segments] == [28.0, 30.0, 32.0]
    assert all(s.crate_heat_offset_c == 2.0 for s in bundle.segments)

    # Missing required hour in transit window raises IncompleteWeatherDataError.
    with pytest.raises(IncompleteWeatherDataError, match="Missing hourly weather observation"):
        build_transit_weather_segments(
            fetch_result=cached_stale,
            transit_start_utc=datetime(2026, 11, 28, 8, 0, tzinfo=timezone.utc),
            transit_hours=3.0,  # needs 10:00Z which is absent
        )

    # End-to-end integration with Milestone 2 optimizer & SQLite audit snapshot.
    tomato = CropRegistry.get_active_entry(seeded_conn, "tomato_firm_ripe")
    seeded_conn.execute(
        """
        INSERT INTO market_locations (
            market_id, market_name, agmarknet_market_name, district, state,
            latitude, longitude, default_commission_pct, default_cess_pct, is_verified
        ) VALUES ('mkt_pune', 'Pune APMC', 'Pune', 'Pune', 'Maharashtra', 18.52, 73.85, 4.0, 1.0, 1)
        """
    )
    seeded_conn.execute(
        """
        INSERT INTO harvest_batches (
            organization_id, batch_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
            origin_label, origin_lat, origin_lon, effective_quality_factor
        ) VALUES (
            ?, 'batch_m3_int', 'tomato_firm_ripe', 'M3 Integration Lot', '2026-11-28T06:00:00Z', 1000.0,
            'Baramati', 18.15, 74.58, 0.90
        )
        """,
        (actor.organization_id,),
    )

    run_res = run_dispatch_optimization(
        actor=actor,
        conn=seeded_conn,
        batch=BatchInput(
            batch_id="batch_m3_int",
            crop_id="tomato_firm_ripe",
            initial_weight_kg=1000.0,
            origin_lat=18.15,
            origin_lon=74.58,
            effective_quality_factor=0.90,
            defect_severity="low",
        ),
        profile=tomato.profile,
        params=tomato.parameters,
        crop_param_id=tomato.param_id,
        candidates=[
            DispatchCandidateInput(
                strategy_type="direct_dispatch",
                market=MarketQuoteInput(
                    market_id="mkt_pune",
                    market_name="Pune APMC",
                    latitude=18.52,
                    longitude=73.85,
                    modal_price_inr_per_kg=25.0,
                    min_price_inr_per_kg=15.0,
                    base_price_source="observed_agmarknet",
                    price_observed_at="2026-11-28",
                    commission_pct=4.0,
                    cess_pct=1.0,
                ),
                ambient_segments=bundle.segments,
                transit_time_source="user_override",
                explicit_transit_hours=2.5,
                weather_audit=bundle.audit_snapshot,
            )
        ],
        cost_config=CostConfigInput(
            pack_cost_per_kg=1.0,
            precool_cost_per_kg=1.2,
            loading_cost_per_kg=0.3,
            unloading_cost_per_kg=0.3,
            hub_transfer_cost_per_kg=0.3,
            transport_base_inr=500.0,
            transport_rate_per_km=18.0,
        ),
        price_adj=PriceAdjustmentConfig(tier2_multiplier=0.90, tier3_multiplier=0.70, is_calibrated=False),
        evaluation_time=fetch_time + timedelta(hours=6),
        run_id="run_m3_weather_01",
    )

    opt = run_res.ranked_feasible_options[0]
    assert "WEATHER_DATA_STALE" in opt.warnings
    assert opt.weather_exposure_scope == "origin_anchored_proxy_not_route_wide"
    assert "Origin-Anchored Weather Proxy (Not Route-Wide)" in opt.safety_badges
    assert "Weather: Cached Open-Meteo Snapshot (Stale)" in opt.safety_badges
    assert opt.weather_audit is not None
    assert opt.weather_audit["crate_heat_offset_c"] == 2.0

    save_recommendation_run(seeded_conn, run_res, actor=actor)
    row = seeded_conn.execute(
        "SELECT input_snapshot_json FROM dispatch_recommendations WHERE run_id = 'run_m3_weather_01'"
    ).fetchone()
    snapshot = json.loads(row["input_snapshot_json"])
    assert snapshot["candidate_weather_audits"][0]["exposure_scope"] == "origin_anchored_proxy_not_route_wide"
    assert snapshot["candidate_weather_audits"][0]["weather_audit"]["freshness_status"] == "cached_stale"


def test_fresh_cache_without_window_coverage_rejected(seeded_conn: sqlite3.Connection) -> None:
    actor = create_test_context(seeded_conn, username="weather_operator", role=Role.OPERATOR)
    fetch_time = datetime(2026, 11, 28, 5, 0, tzinfo=timezone.utc)
    fetched = parse_open_meteo_payload(
        payload=_sample_open_meteo_payload(),  # covers 06:00Z..09:00Z only
        origin_latitude=18.15,
        origin_longitude=74.58,
        fetched_at=fetch_time,
    )
    save_weather_observations(seeded_conn, fetched, actor=actor)

    # Cache is only 30 minutes old (within 3h TTL), but requested transit window is 12:00Z..14:00Z.
    check_time = fetch_time + timedelta(minutes=30)
    window_start = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
    cached = load_cached_weather(
        seeded_conn,
        latitude=18.15,
        longitude=74.58,
        now_utc=check_time,
        fresh_ttl_hours=3,
        stale_ttl_hours=12,
        required_start_utc=window_start,
        required_duration_hours=2.0,
    )
    assert cached is None

    failing_client = OpenMeteoClient(
        OpenMeteoConfig(max_retries=0),
        session=_StubSession([requests.Timeout("down")]),  # type: ignore[arg-type]
        sleep_fn=lambda _: None,
    )
    with pytest.raises(WeatherDataUnavailableError, match="cover the required window"):
        get_weather_for_origin(
            conn=seeded_conn,
            client=failing_client,
            actor=actor,
            latitude=18.15,
            longitude=74.58,
            now_utc=check_time,
            required_start_utc=window_start,
            required_duration_hours=2.0,
        )


def test_partial_null_handling_outside_vs_inside_window(seeded_conn: sqlite3.Connection) -> None:
    actor = create_test_context(seeded_conn, username="weather_operator", role=Role.OPERATOR)
    fetch_time = datetime(2026, 11, 28, 5, 30, tzinfo=timezone.utc)
    window_start = datetime(2026, 11, 28, 6, 0, tzinfo=timezone.utc)

    # Null at 09:00Z (index 3) is outside 2.0h window [06:00Z, 08:00Z) -> safely ignored.
    payload_outside_null = _sample_open_meteo_payload()
    payload_outside_null["hourly"]["temperature_2m"][3] = None

    client_outside = OpenMeteoClient(
        session=_StubSession([_StubResponse(200, payload_outside_null)]),  # type: ignore[arg-type]
        sleep_fn=lambda _: None,
        clock_fn=lambda: fetch_time,
    )
    res, warnings = get_weather_for_origin(
        conn=seeded_conn,
        client=client_outside,
        actor=actor,
        latitude=18.15,
        longitude=74.58,
        now_utc=fetch_time,
        required_start_utc=window_start,
        required_duration_hours=2.0,
        allow_nulls_outside_window=True,
    )
    assert len(res.observations) == 3
    assert res.skipped_null_hours_utc == (datetime(2026, 11, 28, 9, 0, tzinfo=timezone.utc),)
    assert "WEATHER_OUTSIDE_WINDOW_NULLS_IGNORED" in warnings

    stored_hours = [
        r["forecast_hour_utc"]
        for r in seeded_conn.execute(
            "SELECT forecast_hour_utc FROM weather_observations ORDER BY forecast_hour_utc"
        ).fetchall()
    ]
    assert "2026-11-28T09:00:00Z" not in stored_hours

    bundle = build_transit_weather_segments(
        fetch_result=res,
        transit_start_utc=window_start,
        transit_hours=2.0,
        extra_warnings=warnings,
    )
    assert len(bundle.segments) == 2
    assert "WEATHER_OUTSIDE_WINDOW_NULLS_IGNORED" in bundle.warnings

    # Null at 07:00Z (index 1) is INSIDE [06:00Z, 08:00Z) -> must still raise error.
    payload_inside_null = _sample_open_meteo_payload()
    payload_inside_null["hourly"]["relative_humidity_2m"][1] = None
    with pytest.raises(IncompleteWeatherDataError, match="never substituting zero"):
        parse_open_meteo_payload(
            payload=payload_inside_null,
            origin_latitude=18.15,
            origin_longitude=74.58,
            fetched_at=fetch_time,
            required_start_utc=window_start,
            required_duration_hours=2.0,
            allow_nulls_outside_window=True,
        )


def test_unauthorized_weather_fetch_never_calls_provider(seeded_conn: sqlite3.Connection) -> None:
    from unittest.mock import Mock

    viewer = create_test_context(seeded_conn, username="weather_viewer", role=Role.VIEWER)
    client = Mock()
    with pytest.raises(PermissionError, match="market_weather_fetch"):
        get_weather_for_origin(
            conn=seeded_conn,
            client=client,
            actor=viewer,
            latitude=18.15,
            longitude=74.58,
            now_utc=datetime.now(timezone.utc),
        )
    client.fetch_hourly_forecast.assert_not_called()
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM weather_observations"
    ).fetchone()[0] == 0


def _create_second_organization_operator(
    conn: sqlite3.Connection,
) -> AuthorizationContext:
    admin = create_test_admin_context(conn)
    actor = create_test_context(
        conn, username="weather_org_b_operator", role=Role.OPERATOR
    )
    conn.execute(
        "INSERT INTO organizations (org_id, slug, name) VALUES ('weather-org-b', 'weather-org-b', 'Weather Org B')"
    )
    assign_organization_role(
        conn,
        actor=admin,
        target_user_id=actor.user_id,
        organization_id="weather-org-b",
        role=Role.OPERATOR,
    )
    return replace(
        actor,
        organization_id="weather-org-b",
        organization_status="active",
        role=Role.OPERATOR,
    )


def _weather_fetch_result(
    *,
    fetched_at: datetime,
    temperature: float = 25.0,
    weather_source_mode: WeatherSourceMode = "api_observed_forecast",
) -> WeatherFetchResult:
    return WeatherFetchResult(
        origin_latitude=18.15,
        origin_longitude=74.58,
        fetched_at=fetched_at,
        freshness_status="live",
        weather_source_mode=weather_source_mode,
        observations=(
            HourlyWeatherPoint(
                forecast_hour_utc=datetime(2026, 11, 28, 6, 0, tzinfo=timezone.utc),
                temperature_2m_c=temperature,
                relative_humidity_pct=70,
            ),
        ),
    )


def test_weather_associations_are_private_while_cache_is_shared(
    seeded_conn: sqlite3.Connection,
) -> None:
    from unittest.mock import Mock

    from harvestshield.authz import DEFAULT_PILOT_ORG_ID

    actor_a = create_test_context(
        seeded_conn, username="weather_org_a_operator", role=Role.OPERATOR
    )
    actor_b = _create_second_organization_operator(seeded_conn)
    assert actor_a.organization_id == DEFAULT_PILOT_ORG_ID

    batch_a = register_batch(
        seeded_conn,
        actor=actor_a,
        crop_id="tomato_firm_ripe",
        batch_label="Org A weather batch",
        harvest_timestamp="2026-11-28T05:00:00Z",
        initial_weight_kg=100,
        origin_label="Baramati",
        origin_lat=18.15,
        origin_lon=74.58,
    )
    batch_a_second = register_batch(
        seeded_conn,
        actor=actor_a,
        crop_id="tomato_firm_ripe",
        batch_label="Org A second weather batch",
        harvest_timestamp="2026-11-28T05:01:00Z",
        initial_weight_kg=100,
        origin_label="Baramati",
        origin_lat=18.15,
        origin_lon=74.58,
    )
    batch_b = register_batch(
        seeded_conn,
        actor=actor_b,
        crop_id="tomato_firm_ripe",
        batch_label="Org B weather batch",
        harvest_timestamp="2026-11-28T05:02:00Z",
        initial_weight_kg=100,
        origin_label="Baramati",
        origin_lat=18.15,
        origin_lon=74.58,
    )

    fetched_at = datetime(2026, 11, 28, 5, 0, tzinfo=timezone.utc)
    first = _weather_fetch_result(fetched_at=fetched_at)
    association_start = datetime.now(timezone.utc)
    assert save_weather_observations(
        seeded_conn, first, actor=actor_a, batch_id=batch_a
    ) == 1
    association_end = datetime.now(timezone.utc)
    shared_row = seeded_conn.execute(
        "SELECT weather_id, batch_id FROM weather_observations"
    ).fetchone()
    assert shared_row["batch_id"] is None
    first_associations = load_batch_weather_associations(
        seeded_conn, actor=actor_a, batch_id=batch_a
    )
    assert len(first_associations) == 1
    associated_at = datetime.fromisoformat(
        first_associations[0]["associated_at"].replace("Z", "+00:00")
    )
    assert association_start <= associated_at <= association_end
    shared_weather_id = first_associations[0]["weather_id"]

    denied_client = Mock()
    before_denied = (
        seeded_conn.execute("SELECT COUNT(*) FROM weather_observations").fetchone()[0],
        seeded_conn.execute("SELECT COUNT(*) FROM batch_weather_associations").fetchone()[0],
        seeded_conn.execute(
            "SELECT fetched_at FROM weather_observations WHERE weather_id = ?",
            (shared_weather_id,),
        ).fetchone()["fetched_at"],
    )
    with pytest.raises(PermissionError, match="batch is unavailable"):
        get_weather_for_origin(
            conn=seeded_conn,
            client=denied_client,
            actor=actor_b,
            latitude=18.15,
            longitude=74.58,
            now_utc=fetched_at,
            batch_id=batch_a,
        )
    denied_client.fetch_hourly_forecast.assert_not_called()
    with pytest.raises(PermissionError, match="batch is unavailable"):
        save_weather_observations(
            seeded_conn,
            _weather_fetch_result(
                fetched_at=fetched_at + timedelta(minutes=5), temperature=29
            ),
            actor=actor_b,
            batch_id=batch_a,
        )
    after_denied = (
        seeded_conn.execute("SELECT COUNT(*) FROM weather_observations").fetchone()[0],
        seeded_conn.execute("SELECT COUNT(*) FROM batch_weather_associations").fetchone()[0],
        seeded_conn.execute(
            "SELECT fetched_at FROM weather_observations WHERE weather_id = ?",
            (shared_weather_id,),
        ).fetchone()["fetched_at"],
    )
    assert after_denied == before_denied

    # A cache conflict updates only public observation values; prior links remain intact.
    second = _weather_fetch_result(
        fetched_at=fetched_at + timedelta(minutes=10), temperature=27
    )
    save_weather_observations(
        seeded_conn, second, actor=actor_a, batch_id=batch_a_second
    )
    save_weather_observations(
        seeded_conn, second, actor=actor_b, batch_id=batch_b
    )
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM weather_observations"
    ).fetchone()[0] == 1
    assert seeded_conn.execute(
        "SELECT temperature_2m_c FROM weather_observations WHERE weather_id = ?",
        (shared_weather_id,),
    ).fetchone()["temperature_2m_c"] == 27
    assert len(load_batch_weather_associations(
        seeded_conn, actor=actor_a, batch_id=batch_a
    )) == 1
    assert len(load_batch_weather_associations(
        seeded_conn, actor=actor_a, batch_id=batch_a_second
    )) == 1
    assert len(load_batch_weather_associations(
        seeded_conn, actor=actor_b, batch_id=batch_b
    )) == 1

    with pytest.raises(PermissionError):
        load_batch_weather_associations(
            seeded_conn, actor=actor_a, batch_id=batch_b
        )
    with pytest.raises(PermissionError):
        load_batch_weather_associations(
            seeded_conn, actor=actor_b, batch_id=batch_a
        )
    cache = load_cached_weather(
        seeded_conn,
        latitude=18.15,
        longitude=74.58,
        now_utc=fetched_at + timedelta(minutes=15),
    )
    assert cache is not None
    cache_data = cache.model_dump()
    assert "weather_id" not in cache_data and "batch_id" not in cache_data

    with pytest.raises(ValueError, match="transient"):
        save_weather_observations(
            seeded_conn,
            _weather_fetch_result(
                fetched_at=fetched_at,
                weather_source_mode="user_override_assumption",
            ),
            actor=actor_a,
        )
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM weather_observations"
    ).fetchone()[0] == 1


def test_weather_request_preflight_does_not_lock_batch_during_external_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import Mock

    import harvestshield.integrations.weather.repository as weather_repository

    class _Result:
        def fetchone(self) -> dict[str, int]:
            return {"exists": 1}

    class _PostgresConnection:
        backend = "postgresql"

        def execute(self, sql: str, params: tuple[object, ...] = ()) -> _Result:
            assert "FOR UPDATE" not in sql
            return _Result()

    class _Actor:
        organization_id = "org-a"

    actor = _Actor()
    result = _weather_fetch_result(fetched_at=datetime.now(timezone.utc))
    client = Mock()
    client.fetch_hourly_forecast.return_value = result
    monkeypatch.setattr(weather_repository, "_require_weather_actor", lambda *_args: actor)
    monkeypatch.setattr(weather_repository, "save_weather_observations", Mock())

    actual, _ = get_weather_for_origin(
        conn=_PostgresConnection(),
        client=client,
        actor=actor,
        latitude=18.15,
        longitude=74.58,
        now_utc=datetime.now(timezone.utc),
        batch_id="batch-a",
    )

    assert actual is result
    client.fetch_hourly_forecast.assert_called_once()


def test_invalid_weather_contexts_are_denied_before_api_or_weather_writes(
    seeded_conn: sqlite3.Connection,
) -> None:
    from unittest.mock import Mock

    viewer = create_test_context(
        seeded_conn, username="weather_denied_viewer", role=Role.VIEWER
    )
    revoked = create_test_context(
        seeded_conn, username="weather_revoked_operator", role=Role.OPERATOR
    )
    platform_admin = create_test_admin_context(seeded_conn)
    seeded_conn.execute(
        "UPDATE organization_memberships SET status = 'revoked' WHERE user_id = ?",
        (revoked.user_id,),
    )

    denied_contexts = [None, viewer, platform_admin, revoked]
    request_time = datetime.now(timezone.utc)
    for context in denied_contexts:
        client = Mock()
        with pytest.raises(PermissionError):
            get_weather_for_origin(
                conn=seeded_conn,
                client=client,
                actor=context,
                latitude=18.15,
                longitude=74.58,
                now_utc=request_time,
            )
        client.fetch_hourly_forecast.assert_not_called()
        assert seeded_conn.execute(
            "SELECT COUNT(*) FROM weather_observations"
        ).fetchone()[0] == 0
        assert seeded_conn.execute(
            "SELECT COUNT(*) FROM batch_weather_associations"
        ).fetchone()[0] == 0

    suspended = create_test_context(
        seeded_conn, username="weather_suspended_operator", role=Role.OPERATOR
    )
    seeded_conn.execute(
        "UPDATE organizations SET status = 'suspended' WHERE org_id = ?",
        (suspended.organization_id,),
    )
    client = Mock()
    with pytest.raises(PermissionError):
        get_weather_for_origin(
            conn=seeded_conn,
            client=client,
            actor=suspended,
            latitude=18.15,
            longitude=74.58,
            now_utc=request_time,
        )
    client.fetch_hourly_forecast.assert_not_called()
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM weather_observations"
    ).fetchone()[0] == 0
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM auth_events WHERE event_type = 'authorization_denied'"
    ).fetchone()[0] >= 5


def test_timestamp_alignment_utc_rollover_no_gaps_or_overlaps() -> None:
    payload = {
        "latitude": 18.125,
        "longitude": 74.625,
        "utc_offset_seconds": 0,
        "hourly_units": {"time": "iso8601", "temperature_2m": "°C", "relative_humidity_2m": "%"},
        "hourly": {
            "time": [
                "2026-11-28T23:00",
                "2026-11-29T00:00",
                "2026-11-29T01:00",
                "2026-11-29T02:00",
            ],
            "temperature_2m": [24.0, 23.0, 22.0, 22.5],
            "relative_humidity_2m": [70, 74, 78, 76],
        },
    }
    res = parse_open_meteo_payload(
        payload=payload,
        origin_latitude=18.15,
        origin_longitude=74.58,
        fetched_at=datetime(2026, 11, 28, 22, 0, tzinfo=timezone.utc),
    )

    # IST (+05:30): 2026-11-29T05:15+05:30 == 2026-11-28T23:45:00Z; 2.5h ends 2026-11-29T02:15:00Z.
    ist = timezone(timedelta(hours=5, minutes=30))
    start_ist = datetime(2026, 11, 29, 5, 15, tzinfo=ist)
    bundle = build_transit_weather_segments(
        fetch_result=res,
        transit_start_utc=start_ist,
        transit_hours=2.5,
        crate_heat_offset_c=1.5,
    )

    assert [s.duration_hours for s in bundle.segments] == [0.25, 1.0, 1.0, 0.25]
    assert sum(s.duration_hours for s in bundle.segments) == pytest.approx(2.5, abs=1e-12)

    intervals = bundle.audit_snapshot["segment_intervals_utc"]
    assert isinstance(intervals, list)
    assert intervals[0]["segment_start_utc"] == "2026-11-28T23:45:00Z"
    assert intervals[-1]["segment_end_utc"] == "2026-11-29T02:15:00Z"
    for prev, curr in zip(intervals, intervals[1:]):
        assert prev["segment_end_utc"] == curr["segment_start_utc"]

