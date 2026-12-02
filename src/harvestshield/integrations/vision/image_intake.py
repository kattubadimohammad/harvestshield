"""Secure image intake validation, dimension checks, and EXIF/PII stripping."""

from __future__ import annotations

import hashlib
import io
import posixpath
import re
from dataclasses import dataclass, field

try:
    import pillow_avif  # noqa: F401 — registers AVIF decoding with Pillow.
    _AVIF_SUPPORTED = True
except ImportError:  # Keep the app available if an environment has not installed the optional decoder.
    _AVIF_SUPPORTED = False

from PIL import Image, ImageOps, UnidentifiedImageError

from harvestshield.integrations.vision.exceptions import (
    EmptyImageError,
    ImageTooLargeError,
    InvalidImageError,
    UnsupportedImageFormatError,
)


@dataclass(frozen=True, slots=True)
class ImageIntakeConfig:
    """Bounds and sanitization configuration for uploaded produce photographs."""

    max_file_bytes: int = 5 * 1024 * 1024
    min_dimension_px: int = 64
    max_dimension_px: int = 8192
    max_pixels: int = 40_000_000
    resize_max_edge_px: int = 1024
    jpeg_quality: int = 88
    allowed_formats: tuple[str, ...] = ("JPEG", "PNG", "WEBP", "AVIF") if _AVIF_SUPPORTED else ("JPEG", "PNG", "WEBP")


@dataclass(frozen=True, slots=True)
class ImageIntakeResult:
    """Validated, EXIF-stripped image bytes and safe non-PII storage reference."""

    sanitized_jpeg_bytes: bytes = field(repr=False)
    image_sha256: str
    image_reference: str
    original_format: str
    original_width: int
    original_height: int
    processed_width: int
    processed_height: int
    exif_stripped: bool
    raw_image_stored: bool
    original_size_bytes: int
    processed_size_bytes: int


def _sanitize_reference_name(source_name: str | None, sha256_hex: str) -> str:
    prefix = sha256_hex[:16]
    if not source_name:
        return f"ephemeral-ref:{prefix}"
    normalized = source_name.replace("\\", "/")
    base = posixpath.basename(normalized)
    if not base:
        return f"ephemeral-ref:{prefix}"
    safe_base = re.sub(r"[^A-Za-z0-9._-]", "_", base)[:48]
    return f"ephemeral-ref:{prefix}:{safe_base}"


def validate_and_sanitize_image(
    raw_bytes: bytes,
    *,
    source_name: str | None = None,
    config: ImageIntakeConfig | None = None,
) -> ImageIntakeResult:
    """Validate format, integrity, size, and dimensions; strip all EXIF/metadata."""
    cfg = config or ImageIntakeConfig()
    if not raw_bytes:
        raise EmptyImageError("Uploaded image is empty (0 bytes).")
    if len(raw_bytes) > cfg.max_file_bytes:
        raise ImageTooLargeError(
            f"Image size ({len(raw_bytes)} bytes) exceeds max allowed {cfg.max_file_bytes} bytes."
        )

    prev_max_pixels = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = cfg.max_pixels
    try:
        try:
            with Image.open(io.BytesIO(raw_bytes)) as probe:
                detected_format = (probe.format or "").upper()
                if detected_format not in cfg.allowed_formats:
                    raise UnsupportedImageFormatError(
                        f"Unsupported image format {detected_format or 'unknown'!r}; "
                        f"allowed: {', '.join(cfg.allowed_formats)}."
                    )
                probe.verify()
        except (UnsupportedImageFormatError, ImageTooLargeError):
            raise
        except Image.DecompressionBombError as exc:
            raise ImageTooLargeError(f"Image exceeds safe pixel limit: {exc}") from exc
        except UnidentifiedImageError as exc:
            raise UnsupportedImageFormatError(
                f"File is not a recognized image ({', '.join(cfg.allowed_formats)})."
            ) from exc
        except Exception as exc:
            raise InvalidImageError(f"Image failed integrity verification: {exc}") from exc

        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                img.load()
                oriented = ImageOps.exif_transpose(img)
                orig_w, orig_h = oriented.size
                if min(orig_w, orig_h) < cfg.min_dimension_px:
                    raise InvalidImageError(
                        f"Image dimensions ({orig_w}x{orig_h}) are below minimum {cfg.min_dimension_px}px."
                    )
                if max(orig_w, orig_h) > cfg.max_dimension_px:
                    raise ImageTooLargeError(
                        f"Image dimensions ({orig_w}x{orig_h}) exceed maximum {cfg.max_dimension_px}px."
                    )

                # Convert to fresh RGB pixel buffer so EXIF/IPTC/XMP/comment metadata is dropped.
                rgb = oriented.convert("RGB")
                clean_img = Image.frombytes("RGB", rgb.size, rgb.tobytes())
                if max(clean_img.size) > cfg.resize_max_edge_px:
                    clean_img.thumbnail(
                        (cfg.resize_max_edge_px, cfg.resize_max_edge_px),
                        Image.Resampling.LANCZOS,
                    )
                proc_w, proc_h = clean_img.size

                out_buf = io.BytesIO()
                clean_img.save(out_buf, format="JPEG", quality=cfg.jpeg_quality, optimize=True)
                sanitized_bytes = out_buf.getvalue()
        except (UnsupportedImageFormatError, ImageTooLargeError, InvalidImageError):
            raise
        except Image.DecompressionBombError as exc:
            raise ImageTooLargeError(f"Image exceeds safe pixel limit: {exc}") from exc
        except Exception as exc:
            raise InvalidImageError(f"Corrupted or unreadable image data: {exc}") from exc
    finally:
        Image.MAX_IMAGE_PIXELS = prev_max_pixels

    sha256_hex = hashlib.sha256(sanitized_bytes).hexdigest()
    return ImageIntakeResult(
        sanitized_jpeg_bytes=sanitized_bytes,
        image_sha256=sha256_hex,
        image_reference=_sanitize_reference_name(source_name, sha256_hex),
        original_format=detected_format,
        original_width=orig_w,
        original_height=orig_h,
        processed_width=proc_w,
        processed_height=proc_h,
        exif_stripped=True,
        raw_image_stored=False,
        original_size_bytes=len(raw_bytes),
        processed_size_bytes=len(sanitized_bytes),
    )
