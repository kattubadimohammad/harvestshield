"""Exceptions for AGMARKNET / data.gov.in market price integration."""

from __future__ import annotations


class MarketPriceError(Exception):
    """Base error for all market price integration failures."""


class MarketPriceApiError(MarketPriceError):
    """Raised on HTTP errors, connection failures, or non-JSON API responses."""


class MarketPriceAuthError(MarketPriceApiError):
    """Raised on 401 / 403 authentication or authorisation failures."""


class MarketPriceRateLimitError(MarketPriceApiError):
    """Raised when the API returns HTTP 429 Too Many Requests."""


class MarketPriceTimeoutError(MarketPriceApiError):
    """Raised when the API request times out after all configured retries."""


class MarketPriceValidationError(MarketPriceError):
    """Raised when an API payload violates expected schema or business rules."""


class MarketPriceStaleError(MarketPriceError):
    """Raised when the most recent stored observation is too old to be useful."""


class MarketPriceUnavailableError(MarketPriceError):
    """Raised when no usable observed price exists for a market/crop combination.

    This exception is intentionally distinct from stale prices: it covers
    *completely absent* observations. The caller must not fabricate or
    interpolate a replacement price — never fabricating missing prices is a
    core safety constraint of Architecture V2.1.4.
    """
