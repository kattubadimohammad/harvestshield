"""Runtime configuration and secret-safe settings loader for HarvestShield."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "harvestshield.db"
_PRODUCTION_ENVS: frozenset[str] = frozenset({"production", "prod"})
_TRUTHY_FLAGS: frozenset[str] = frozenset({"1", "true", "yes", "on"})


class ProductionConfigError(RuntimeError):
    """Raised when required production configuration is missing, malformed, or unreadable."""


def is_production_env(env: str | None) -> bool:
    """Return True when the normalized environment name represents production."""
    return (env or "").strip().lower() in _PRODUCTION_ENVS


def has_independent_production_signal() -> bool:
    """Return True when OS environment independently identifies a production deployment.

    Supports HARVESTSHIELD_ENV=production|prod, HARVESTSHIELD_PRODUCTION=true|1|yes|on,
    HARVESTSHIELD_REQUIRE_POSTGRES=true|1|yes|on, or Streamlit Community Cloud's
    STREAMLIT_SHARING_MODE runtime marker so production never silently downgrades
    to development/SQLite when Streamlit Secrets fail to load.

    STREAMLIT_SHARING_MODE (when set to any value other than 0/false/off/local) is
    intentionally treated as an authoritative hosted-production signal: a Streamlit
    Community Cloud deployment must fail closed rather than fall back to ephemeral
    local SQLite even if HARVESTSHIELD_ENV is omitted or misconfigured.
    """
    if is_production_env(os.environ.get("HARVESTSHIELD_ENV")):
        return True
    for flag_name in ("HARVESTSHIELD_PRODUCTION", "HARVESTSHIELD_REQUIRE_POSTGRES"):
        if os.environ.get(flag_name, "").strip().lower() in _TRUTHY_FLAGS:
            return True
    sharing_mode = os.environ.get("STREAMLIT_SHARING_MODE", "").strip().lower()
    if sharing_mode and sharing_mode not in {"0", "false", "off", "local"}:
        return True
    return False


def validate_database_url(database_url: str | None, *, env: str) -> str | None:
    """Validate database_url for the target environment without exposing secrets."""
    cleaned = (database_url or "").strip() or None
    if not is_production_env(env):
        return cleaned
    if cleaned is None:
        raise ProductionConfigError(
            "HARVESTSHIELD_DATABASE_URL is required when HARVESTSHIELD_ENV=production; "
            "SQLite fallback is disabled."
        )
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        raise ProductionConfigError(
            "HARVESTSHIELD_DATABASE_URL is malformed for production PostgreSQL."
        ) from None
    if parsed.scheme.lower() not in {"postgres", "postgresql"} or not parsed.hostname:
        raise ProductionConfigError(
            "HARVESTSHIELD_DATABASE_URL must be a valid PostgreSQL connection URI "
            "when HARVESTSHIELD_ENV=production."
        )
    return cleaned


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
        env_override: str | None = None,
    ) -> AppConfig:
        """Load configuration from environment variables without mutating global state."""
        raw_env = (
            env_override
            if env_override is not None
            else os.environ.get("HARVESTSHIELD_ENV", "")
        )
        resolved_env = raw_env.strip().lower()
        if has_independent_production_signal():
            if resolved_env and not is_production_env(resolved_env):
                raise ProductionConfigError(
                    "Conflicting non-production HARVESTSHIELD_ENV cannot downgrade an "
                    "independently identified production deployment."
                )
            resolved_env = "production"
        elif not resolved_env:
            resolved_env = "development"

        raw_db = db_path_override or os.environ.get("HARVESTSHIELD_DB_PATH")
        resolved_db = Path(raw_db) if raw_db else DEFAULT_DB_PATH
        if not resolved_db.is_absolute() and str(resolved_db) != ":memory:":
            resolved_db = PROJECT_ROOT / resolved_db

        raw_db_url = (
            database_url_override
            if database_url_override is not None
            else os.environ.get("HARVESTSHIELD_DATABASE_URL", "")
        )
        database_url = validate_database_url(raw_db_url, env=resolved_env)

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
            env=resolved_env,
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
