"""Streamlit UI database session helper keeping st.secrets outside core db modules."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager

import streamlit as st

from harvestshield.config import AppConfig
from harvestshield.db import DatabaseConnection, initialize_database_for_config


def resolve_ui_database_url() -> str | None:
    """Resolve HARVESTSHIELD_DATABASE_URL from env first, then st.secrets."""
    env_url = os.environ.get("HARVESTSHIELD_DATABASE_URL", "").strip()
    if env_url:
        return env_url
    try:
        secret_url = str(st.secrets.get("HARVESTSHIELD_DATABASE_URL", "")).strip()
        return secret_url or None
    except Exception:
        return None


def load_ui_config() -> AppConfig:
    """Load AppConfig for Streamlit pages without exposing secrets in core db/."""
    db_url = resolve_ui_database_url()
    if db_url is None:
        return AppConfig.from_env()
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
