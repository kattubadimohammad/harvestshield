"""Exceptions for Open-Meteo weather fetching, validation, and cache fallback."""

from __future__ import annotations


class WeatherError(Exception):
    """Base error for weather integration failures."""


class WeatherTimeoutError(WeatherError):
    """Raised when Open-Meteo requests time out after configured retries."""


class WeatherApiError(WeatherError):
    """Raised on HTTP errors, connection failures, or non-JSON responses."""


class WeatherValidationError(WeatherError):
    """Raised when an Open-Meteo payload violates expected schema or units."""


class IncompleteWeatherDataError(WeatherError):
    """Raised when required temperature or humidity observations are null or missing."""


class WeatherDataUnavailableError(WeatherError):
    """Raised when neither live nor non-expired cached weather covers the required window."""
