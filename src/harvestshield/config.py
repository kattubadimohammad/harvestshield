"""Runtime configuration and secret-safe settings loader for HarvestShield."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "harvestshield.db"


def _parse_float_env(name: str, default: float, *, min_value: float | None = None) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    value = float(raw)
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    return value


def _parse_int_env(name: str, default: int, *, min_value: int | None = None) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    value = int(raw)
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    return value


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Immutable application settings loaded from environment variables."""

    env: str = "development"
    db_path: Path = DEFAULT_DB_PATH
    cold_hub_capacity_ttl_hours: int = 24
    weather_fresh_ttl_hours: int = 3
    weather_stale_ttl_hours: int = 12
    price_fresh_ttl_days: int = 2
    price_stale_ttl_days: int = 7
    default_road_tortuosity_factor: float = 1.30
    default_avg_speed_kmh: float = 35.0
    default_transit_buffer_hours: float = 0.5
    ai_low_confidence_threshold: float = 0.65
    uncalibrated_tier2_multiplier: float = 0.90
    uncalibrated_tier3_multiplier: float = 0.70
    gemini_model_name: str = "gemini-3.8-flash"
    gemini_fallback_models: tuple[str, ...] = ("gemini-3.6-flash", "gemini-3.5-flash-lite")
    gemini_api_key: str | None = field(default=None, repr=False)
    data_gov_in_api_key: str | None = field(default=None, repr=False)
    database_url: str | None = field(default=None, repr=False)

    @property
    def database_backend(self) -> str:
        """Return active persistence backend ('postgresql' or 'sqlite')."""
        return "postgresql" if self.database_url else "sqlite"

    @classmethod
    def from_env(
        cls,
        *,
        db_path_override: Path | str | None = None,
        database_url_override: str | None = None,
    ) -> AppConfig:
        """Load configuration from environment variables without mutating global state."""
        raw_db = db_path_override or os.environ.get("HARVESTSHIELD_DB_PATH")
        resolved_db = Path(raw_db) if raw_db else DEFAULT_DB_PATH
        if not resolved_db.is_absolute() and str(resolved_db) != ":memory:":
            resolved_db = PROJECT_ROOT / resolved_db

        raw_db_url = (
            database_url_override
            if database_url_override is not None
            else os.environ.get("HARVESTSHIELD_DATABASE_URL", "")
        )
        database_url = raw_db_url.strip() or None

        gemini_key = os.environ.get("GEMINI_API_KEY", "").strip() or None
        data_gov_key = os.environ.get("DATA_GOV_IN_API_KEY", "").strip() or None
        gemini_model = os.environ.get("HARVESTSHIELD_GEMINI_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash"
        raw_fallbacks = os.environ.get("HARVESTSHIELD_GEMINI_FALLBACK_MODELS")
        if raw_fallbacks is None:
            gemini_fallbacks: tuple[str, ...] = ("gemini-3.6-flash", "gemini-3.5-flash-lite")
        else:
            gemini_fallbacks = tuple(
                dict.fromkeys(
                    item.strip()
                    for item in raw_fallbacks.split(",")
                    if item.strip() and item.strip() != gemini_model
                )
            )

        return cls(
            env=os.environ.get("HARVESTSHIELD_ENV", "development").strip() or "development",
            db_path=resolved_db,
            cold_hub_capacity_ttl_hours=_parse_int_env(
                "HARVESTSHIELD_COLD_HUB_CAPACITY_TTL_HOURS", 24, min_value=1
            ),
            weather_fresh_ttl_hours=_parse_int_env(
                "HARVESTSHIELD_WEATHER_FRESH_TTL_HOURS", 3, min_value=1
            ),
            weather_stale_ttl_hours=_parse_int_env(
                "HARVESTSHIELD_WEATHER_STALE_TTL_HOURS", 12, min_value=1
            ),
            price_fresh_ttl_days=_parse_int_env(
                "HARVESTSHIELD_PRICE_FRESH_TTL_DAYS", 2, min_value=1
            ),
            price_stale_ttl_days=_parse_int_env(
                "HARVESTSHIELD_PRICE_STALE_TTL_DAYS", 7, min_value=1
            ),
            default_road_tortuosity_factor=_parse_float_env(
                "HARVESTSHIELD_ROAD_TORTUOSITY_FACTOR", 1.30, min_value=1.0
            ),
            default_avg_speed_kmh=_parse_float_env(
                "HARVESTSHIELD_AVG_SPEED_KMH", 35.0, min_value=1.0
            ),
            default_transit_buffer_hours=_parse_float_env(
                "HARVESTSHIELD_TRANSIT_BUFFER_HOURS", 0.5, min_value=0.0
            ),
            ai_low_confidence_threshold=_parse_float_env(
                "HARVESTSHIELD_AI_LOW_CONFIDENCE_THRESHOLD", 0.65, min_value=0.0
            ),
            gemini_model_name=gemini_model,
            gemini_fallback_models=gemini_fallbacks,
            gemini_api_key=gemini_key,
            data_gov_in_api_key=data_gov_key,
            database_url=database_url,
        )

    def to_safe_summary(self) -> dict[str, object]:
        """Return non-secret diagnostic configuration metadata for UI display."""
        return {
            "env": self.env,
            "database_backend": self.database_backend,
            "database_url_configured": self.database_url is not None,
            "db_path": str(self.db_path),
            "cold_hub_capacity_ttl_hours": self.cold_hub_capacity_ttl_hours,
            "default_road_tortuosity_factor": self.default_road_tortuosity_factor,
            "default_avg_speed_kmh": self.default_avg_speed_kmh,
            "ai_low_confidence_threshold": self.ai_low_confidence_threshold,
            "gemini_model_name": self.gemini_model_name,
            "gemini_fallback_models": self.gemini_fallback_models,
            "gemini_api_key_configured": self.gemini_api_key is not None,
            "data_gov_in_api_key_configured": self.data_gov_in_api_key is not None,
        }
