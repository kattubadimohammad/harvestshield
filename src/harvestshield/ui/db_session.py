"""Streamlit UI database session helper keeping st.secrets outside core db modules."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager

import streamlit as st

from harvestshield.config import (
    AppConfig,
    ProductionConfigError,
    has_independent_production_signal,
    is_production_env,
    validate_database_url,
)
from harvestshield.db import DatabaseConnection, initialize_database_for_config


def resolve_ui_env() -> str:
    """Resolve HARVESTSHIELD_ENV from OS environment signals first, then st.secrets.

    Required Streamlit Cloud production configuration:
    - Set HARVESTSHIELD_ENV="production" (or HARVESTSHIELD_PRODUCTION="true") in OS
      environment variables or Streamlit Secrets, and set HARVESTSHIELD_DATABASE_URL
      to the PostgreSQL connection URI.
    - When an independent OS-level production signal is present, unreadable
      st.secrets never silently downgrades the app to development or SQLite.
    """
    if has_independent_production_signal():
        env_name = os.environ.get("HARVESTSHIELD_ENV", "").strip().lower()
        if env_name and not is_production_env(env_name):
            raise ProductionConfigError(
                "Conflicting non-production HARVESTSHIELD_ENV cannot downgrade an "
                "independently identified production deployment."
            )
        return "production"

    env_name = os.environ.get("HARVESTSHIELD_ENV", "").strip()
    if env_name:
        return env_name.lower()
    try:
        secret_env = str(st.secrets.get("HARVESTSHIELD_ENV", "")).strip()
        if secret_env:
            return secret_env.lower()
    except Exception:
        if has_independent_production_signal():
            return "production"
    return "development"


def resolve_ui_database_url(*, env: str | None = None) -> str | None:
    """Resolve HARVESTSHIELD_DATABASE_URL from env first, then st.secrets.

    Production environments fail closed with ProductionConfigError rather than
    falling back to SQLite when the PostgreSQL URL is missing, empty, malformed,
    or unreadable.
    """
    resolved_env = env if env is not None else resolve_ui_env()
    env_url = os.environ.get("HARVESTSHIELD_DATABASE_URL", "").strip()
    if env_url:
        return validate_database_url(env_url, env=resolved_env)
    try:
        raw_secret = st.secrets.get("HARVESTSHIELD_DATABASE_URL", "")
    except Exception as exc:
        if is_production_env(resolved_env):
            raise ProductionConfigError(
                f"Unable to read HARVESTSHIELD_DATABASE_URL from Streamlit secrets ({type(exc).__name__})."
            ) from None
        return None
    secret_url = ("" if raw_secret is None else str(raw_secret)).strip()
    return validate_database_url(secret_url or None, env=resolved_env)


def load_ui_config() -> AppConfig:
    """Load AppConfig for Streamlit pages without exposing secrets in core db/."""
    resolved_env = resolve_ui_env()
    db_url = resolve_ui_database_url(env=resolved_env)
    if db_url is None:
        return AppConfig.from_env()
    if not os.environ.get("HARVESTSHIELD_ENV", "").strip() and resolved_env != "development":
        return AppConfig.from_env(
            env_override=resolved_env,
            database_url_override=db_url,
        )
    return AppConfig.from_env(database_url_override=db_url)


def open_ui_database(config: AppConfig | None = None) -> DatabaseConnection:
    """Open and initialize the configured SQLite or PostgreSQL database."""
    resolved = config or load_ui_config()
    return initialize_database_for_config(resolved)  # type: ignore[return-value]


@contextmanager
def ui_db_session(config: AppConfig | None = None) -> Iterator[DatabaseConnection]:
    """Context manager guaranteeing database connection closure, even on exceptions."""
    conn = open_ui_database(config)
    try:
        yield conn
    finally:
        conn.close()


def format_backend_label(config: AppConfig) -> str:
    """Return a non-secret display label for the active persistence backend."""
    backend = getattr(config, "database_backend", "sqlite")
    if backend == "postgresql":
        return "PostgreSQL (Persistent)"
    return "SQLite (Local)"
