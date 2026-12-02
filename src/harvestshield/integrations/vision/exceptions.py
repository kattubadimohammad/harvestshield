"""Exceptions for image intake validation and Gemini Vision integration."""

from __future__ import annotations


class VisionError(Exception):
    """Base error for Milestone 4 vision intake and assessment."""


class EmptyImageError(VisionError):
    """Raised when uploaded image bytes are empty."""


class UnsupportedImageFormatError(VisionError):
    """Raised when uploaded file format is not an allowed produce image format."""


class ImageTooLargeError(VisionError):
    """Raised when uploaded image exceeds configured size or pixel bounds."""


class InvalidImageError(VisionError):
    """Raised when image bytes are corrupted, truncated, or unreadable."""


class VisionAuthenticationError(VisionError):
    """Raised when GEMINI_API_KEY is missing or rejected by the Gemini API."""


class VisionQuotaError(VisionError):
    """Raised when Gemini API quota or rate limits are exhausted."""


class VisionServiceUnavailableError(VisionError):
    """Raised when Gemini reports temporary service overload (HTTP 503)."""


class VisionTimeoutError(VisionError):
    """Raised when Gemini API requests time out after configured retries."""


class VisionApiError(VisionError):
    """Raised on general Gemini API transport or server failures."""


class VisionValidationError(VisionError):
    """Raised when Gemini returns invalid JSON or violates the assessment schema."""
