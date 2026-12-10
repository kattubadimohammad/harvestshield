"""Open-Meteo weather integration package."""

from harvestshield.integrations.weather.exceptions import (
    IncompleteWeatherDataError,
    WeatherApiError,
    WeatherDataUnavailableError,
    WeatherError,
    WeatherTimeoutError,
    WeatherValidationError,
)
from harvestshield.integrations.weather.models import (
    HourlyWeatherPoint,
    WeatherFetchResult,
    WeatherFreshnessStatus,
    WeatherSourceMode,
    WeatherTimelineBundle,
)
from harvestshield.integrations.weather.open_meteo import (
    DEFAULT_OPEN_METEO_URL,
    OpenMeteoClient,
    OpenMeteoConfig,
    compute_required_hour_buckets,
    parse_open_meteo_payload,
)
from harvestshield.integrations.weather.repository import (
    build_transit_weather_segments,
    get_weather_for_origin,
    load_batch_weather_associations,
    load_cached_weather,
    save_weather_observations,
)

__all__ = [
    "DEFAULT_OPEN_METEO_URL",
    "HourlyWeatherPoint",
    "IncompleteWeatherDataError",
    "OpenMeteoClient",
    "OpenMeteoConfig",
    "WeatherApiError",
    "WeatherDataUnavailableError",
    "WeatherError",
    "WeatherFetchResult",
    "WeatherFreshnessStatus",
    "WeatherSourceMode",
    "WeatherTimelineBundle",
    "WeatherTimeoutError",
    "WeatherValidationError",
    "build_transit_weather_segments",
    "compute_required_hour_buckets",
    "get_weather_for_origin",
    "load_batch_weather_associations",
    "load_cached_weather",
    "parse_open_meteo_payload",
    "save_weather_observations",
]
