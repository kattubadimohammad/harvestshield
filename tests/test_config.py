"""Tests for runtime configuration and API-key protection."""

from __future__ import annotations

from pathlib import Path

import pytest

from harvestshield.config import AppConfig


def test_config_from_env_defaults_and_secret_masking(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "secret-gemini-value-123")
    monkeypatch.setenv("DATA_GOV_IN_API_KEY", "secret-datagov-value-456")
    db_file = tmp_path / "custom.db"

    cfg = AppConfig.from_env(db_path_override=db_file)

    assert cfg.db_path == db_file
    assert cfg.cold_hub_capacity_ttl_hours == 24
    assert cfg.default_road_tortuosity_factor == 1.30

    rendered_repr = repr(cfg)
    assert "secret-gemini-value-123" not in rendered_repr
    assert "secret-datagov-value-456" not in rendered_repr

    safe_summary = cfg.to_safe_summary()
    assert safe_summary["gemini_api_key_configured"] is True
    assert safe_summary["data_gov_in_api_key_configured"] is True
    assert "secret-gemini-value-123" not in str(safe_summary)
    assert "secret-datagov-value-456" not in str(safe_summary)


def test_config_rejects_invalid_numeric_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HARVESTSHIELD_AVG_SPEED_KMH", "0")
    with pytest.raises(ValueError, match="HARVESTSHIELD_AVG_SPEED_KMH"):
        AppConfig.from_env()


def test_config_gemini_model_and_fallbacks_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HARVESTSHIELD_GEMINI_MODEL", "gemini-3.6-flash")
    monkeypatch.setenv(
        "HARVESTSHIELD_GEMINI_FALLBACK_MODELS",
        "gemini-3.6-flash, gemini-3.5-flash-lite, gemini-3.8-flash, gemini-3.5-flash-lite",
    )

    cfg = AppConfig.from_env()

    assert cfg.gemini_model_name == "gemini-3.6-flash"
    assert cfg.gemini_fallback_models == ("gemini-3.5-flash-lite", "gemini-3.8-flash")
    summary = cfg.to_safe_summary()
    assert summary["gemini_model_name"] == "gemini-3.6-flash"
    assert summary["gemini_fallback_models"] == ("gemini-3.5-flash-lite", "gemini-3.8-flash")


def test_config_default_gemini_attributes_present(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HARVESTSHIELD_GEMINI_MODEL", raising=False)
    monkeypatch.delenv("HARVESTSHIELD_GEMINI_FALLBACK_MODELS", raising=False)

    cfg = AppConfig.from_env()

    assert cfg.gemini_model_name == "gemini-3.8-flash"
    assert cfg.gemini_fallback_models == ("gemini-3.6-flash", "gemini-3.5-flash-lite")
    assert cfg.to_safe_summary()["gemini_model_name"] == "gemini-3.8-flash"


def test_config_database_url_masking_and_backend_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    secret_url = "postgresql://postgres.proj:super-secret-pw@aws-0-ap-south-1.pooler.supabase.com:5432/postgres?sslmode=require"
    monkeypatch.setenv("HARVESTSHIELD_DATABASE_URL", secret_url)

    cfg = AppConfig.from_env()

    assert cfg.database_backend == "postgresql"
    assert cfg.database_url == secret_url
    assert "super-secret-pw" not in repr(cfg)
    summary = cfg.to_safe_summary()
    assert summary["database_backend"] == "postgresql"
    assert summary["database_url_configured"] is True
    assert "super-secret-pw" not in str(summary)
    assert "pooler.supabase.com" not in str(summary)


def test_production_env_requires_non_empty_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    from harvestshield.config import ProductionConfigError

    monkeypatch.setenv("HARVESTSHIELD_ENV", "production")
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)
    with pytest.raises(ProductionConfigError, match="HARVESTSHIELD_DATABASE_URL is required"):
        AppConfig.from_env()

    monkeypatch.setenv("HARVESTSHIELD_DATABASE_URL", "   ")
    with pytest.raises(ProductionConfigError, match="HARVESTSHIELD_DATABASE_URL is required"):
        AppConfig.from_env()


@pytest.mark.parametrize(
    "bad_url",
    [
        "sqlite:///local.db",
        "https://example.com/postgres",
        "not-a-connection-uri",
        "postgresql:///missing-host",
    ],
)
def test_production_env_rejects_malformed_database_url_without_leaking(
    monkeypatch: pytest.MonkeyPatch, bad_url: str
) -> None:
    from harvestshield.config import ProductionConfigError

    monkeypatch.setenv("HARVESTSHIELD_ENV", "production")
    monkeypatch.setenv("HARVESTSHIELD_DATABASE_URL", bad_url)
    with pytest.raises(ProductionConfigError) as exc_info:
        AppConfig.from_env()

    msg = str(exc_info.value)
    assert bad_url not in msg
    assert "missing-host" not in msg
    assert "example.com" not in msg


def test_ui_config_production_from_os_env_and_precedence_over_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harvestshield.ui import db_session

    os_url = "postgresql://postgres.os:os-secret-pw@os-host.supabase.com:5432/postgres?sslmode=require"
    secret_url = "postgresql://postgres.sec:sec-secret-pw@sec-host.supabase.com:5432/postgres"

    monkeypatch.setenv("HARVESTSHIELD_ENV", "production")
    monkeypatch.setenv("HARVESTSHIELD_DATABASE_URL", os_url)
    monkeypatch.setattr(
        db_session.st,
        "secrets",
        {
            "HARVESTSHIELD_ENV": "development",
            "HARVESTSHIELD_DATABASE_URL": secret_url,
        },
    )

    cfg = db_session.load_ui_config()
    assert cfg.env == "production"
    assert cfg.database_backend == "postgresql"
    assert cfg.database_url == os_url
    assert "os-secret-pw" not in repr(cfg)
    assert "os-secret-pw" not in str(cfg.to_safe_summary())
    assert "os-host.supabase.com" not in str(cfg.to_safe_summary())


def test_ui_config_production_reads_streamlit_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    from harvestshield.ui import db_session

    secret_url = "postgresql://postgres.sec:sec-secret-pw@sec-host.supabase.com:5432/postgres?sslmode=require"
    monkeypatch.delenv("HARVESTSHIELD_ENV", raising=False)
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)
    monkeypatch.setattr(
        db_session.st,
        "secrets",
        {
            "HARVESTSHIELD_ENV": "production",
            "HARVESTSHIELD_DATABASE_URL": secret_url,
        },
    )

    cfg = db_session.load_ui_config()
    assert cfg.env == "production"
    assert cfg.database_backend == "postgresql"
    assert cfg.database_url == secret_url
    assert "sec-secret-pw" not in repr(cfg)
    assert "sec-secret-pw" not in str(cfg.to_safe_summary())
    assert "sec-host.supabase.com" not in str(cfg.to_safe_summary())


def test_ui_config_production_fails_closed_when_secrets_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harvestshield.config import ProductionConfigError
    from harvestshield.ui import db_session

    class _BrokenSecrets:
        def get(self, key: str, default: object = None) -> object:
            raise RuntimeError("postgresql://leaked:secret-pw@secret-host/db")

    monkeypatch.setenv("HARVESTSHIELD_ENV", "production")
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)
    monkeypatch.setattr(db_session.st, "secrets", _BrokenSecrets())

    with pytest.raises(ProductionConfigError) as exc_info:
        db_session.load_ui_config()

    msg = str(exc_info.value)
    assert "RuntimeError" in msg
    assert "secret-pw" not in msg
    assert "secret-host" not in msg
    assert exc_info.value.__cause__ is None


@pytest.mark.parametrize("env_name", ["", "development", "demo", "test"])
def test_non_production_environments_retain_sqlite_fallback(
    monkeypatch: pytest.MonkeyPatch, env_name: str
) -> None:
    from harvestshield.ui import db_session

    class _MissingSecrets:
        def get(self, key: str, default: object = None) -> object:
            raise FileNotFoundError("No secrets file")

    if env_name:
        monkeypatch.setenv("HARVESTSHIELD_ENV", env_name)
    else:
        monkeypatch.delenv("HARVESTSHIELD_ENV", raising=False)
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)
    monkeypatch.setattr(db_session.st, "secrets", _MissingSecrets())

    cfg = db_session.load_ui_config()
    assert cfg.database_backend == "sqlite"
    assert cfg.database_url is None


@pytest.mark.parametrize(
    ("signal_var", "signal_val"),
    [
        ("HARVESTSHIELD_PRODUCTION", "true"),
        ("HARVESTSHIELD_REQUIRE_POSTGRES", "1"),
        ("STREAMLIT_SHARING_MODE", "streamlit"),
    ],
)
def test_independent_os_production_signal_fails_closed_when_secrets_unreadable(
    monkeypatch: pytest.MonkeyPatch, signal_var: str, signal_val: str
) -> None:
    from harvestshield.config import ProductionConfigError
    from harvestshield.ui import db_session

    class _BrokenSecrets:
        def get(self, key: str, default: object = None) -> object:
            raise RuntimeError("postgresql://leaked:secret-pw@secret-host/db")

    monkeypatch.delenv("HARVESTSHIELD_ENV", raising=False)
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)
    monkeypatch.setenv(signal_var, signal_val)
    monkeypatch.setattr(db_session.st, "secrets", _BrokenSecrets())

    with pytest.raises(ProductionConfigError) as exc_info:
        db_session.load_ui_config()

    msg = str(exc_info.value)
    assert "RuntimeError" in msg
    assert "secret-pw" not in msg
    assert "secret-host" not in msg
    assert exc_info.value.__cause__ is None


def test_unreadable_secrets_without_production_signal_preserves_sqlite_dev(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harvestshield.ui import db_session

    class _BrokenSecrets:
        def get(self, key: str, default: object = None) -> object:
            raise RuntimeError("No secrets backend in local dev")

    monkeypatch.delenv("HARVESTSHIELD_ENV", raising=False)
    monkeypatch.delenv("HARVESTSHIELD_PRODUCTION", raising=False)
    monkeypatch.delenv("HARVESTSHIELD_REQUIRE_POSTGRES", raising=False)
    monkeypatch.delenv("STREAMLIT_SHARING_MODE", raising=False)
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)
    monkeypatch.setattr(db_session.st, "secrets", _BrokenSecrets())

    cfg = db_session.load_ui_config()
    assert cfg.env == "development"
    assert cfg.database_backend == "sqlite"
    assert cfg.database_url is None


def test_conflicting_non_production_env_cannot_downgrade_production_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harvestshield.config import ProductionConfigError
    from harvestshield.ui import db_session

    monkeypatch.setenv("HARVESTSHIELD_PRODUCTION", "true")
    monkeypatch.setenv("HARVESTSHIELD_ENV", "development")
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)

    with pytest.raises(ProductionConfigError, match="cannot downgrade"):
        db_session.load_ui_config()
