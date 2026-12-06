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
