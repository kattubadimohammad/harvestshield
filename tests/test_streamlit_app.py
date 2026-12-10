"""Smoke and UI regression tests for the HarvestShield Streamlit application."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from harvestshield.authz import DEFAULT_PILOT_ORG_ID, Role
from harvestshield.db.schema import initialize_database
from harvestshield.domain.crop_registry import CropRegistry


def test_app_shell_starts_without_credentials_or_backend_side_effects(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path = tmp_path / "app_shell.db"
    initialize_database(db_path).close()
    monkeypatch.setenv("HARVESTSHIELD_DB_PATH", str(db_path))
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)
    monkeypatch.delenv("HARVESTSHIELD_PUBLIC_DEMO", raising=False)

    app_path = Path(__file__).resolve().parents[1] / "app.py"
    app = AppTest.from_file(str(app_path)).run(timeout=15)

    assert not app.exception
    assert any("HarvestShield" in title.value for title in app.title)
    assert any("Sign in to HarvestShield" in sh.value for sh in app.subheader)


def test_human_review_page_updates_form_fields_on_decision_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, auth_token_factory
) -> None:
    db_path = tmp_path / "review_ui.db"
    conn = initialize_database(db_path)
    try:
        CropRegistry.seed_defaults(conn)
        payload = {
            "assessment": {
                "human_review_required": False,
                "crop_match_status": "matched",
                "raw_assessment": {"defect_severity": "low"},
            },
            "q_eff_proposal": {"auto_apply_blocked": False, "proposed_q_eff": 0.90},
        }
        conn.execute(
            """
            INSERT INTO harvest_batches (
                batch_id, organization_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
                origin_label, origin_lat, origin_lon, ai_assessment_id,
                ai_quality_factor, ai_confidence, ai_defect_severity, ai_assessment_json,
                human_review_status, effective_quality_factor
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_review', ?)
            """,
            (
                "batch-ui-review-001",
                DEFAULT_PILOT_ORG_ID,
                "tomato_firm_ripe",
                "UI Review Lot",
                "2026-12-01T08:00:00+05:30",
                50.0,
                "Kolar, Karnataka",
                13.1367,
                78.1292,
                "assess-ui-001",
                0.90,
                0.88,
                "low",
                json.dumps(payload),
                1.0,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setenv("HARVESTSHIELD_DB_PATH", str(db_path))
    page_path = Path(__file__).resolve().parents[1] / "pages" / "7_Human_Review.py"
    app = AppTest.from_file(str(page_path), default_timeout=30)
    app.session_state["auth_session_token"] = auth_token_factory(
        db_path, username="ui_reviewer", role=Role.HUMAN_REVIEWER
    )
    app.run(timeout=30)

    assert not app.exception
    # Initially "Accept AI proposal unchanged" is selected -> no override Q-factor number_input.
    assert not any(
        "Approved effective quality factor" in widget.label for widget in app.number_input
    )

    decision_box = next(
        box for box in app.selectbox if box.label == "Review decision"
    )
    decision_box.select("Manual override").run(timeout=30)

    assert not app.exception
    assert any(
        "Approved effective quality factor" in widget.label for widget in app.number_input
    )
    assert any(
        "Override reason (required)" in widget.label for widget in app.text_area
    )


def test_overview_page_survives_config_without_gemini_model_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, auth_token_factory
) -> None:
    from types import SimpleNamespace
    import harvestshield.config as config_mod

    db_path = tmp_path / "overview_resilience.db"
    token = auth_token_factory(db_path, role=Role.VIEWER)
    legacy_cfg = SimpleNamespace(db_path=db_path)
    monkeypatch.setattr(config_mod.AppConfig, "from_env", classmethod(lambda cls: legacy_cfg))
    monkeypatch.delenv("HARVESTSHIELD_GEMINI_MODEL", raising=False)

    page_path = Path(__file__).resolve().parents[1] / "pages" / "1_Overview.py"
    app = AppTest.from_file(str(page_path), default_timeout=30)
    app.session_state["auth_session_token"] = token
    app.run(timeout=30)

    assert not app.exception
    assert any("Overview" in title.value for title in app.title)
    assert any("default / unavailable" in cap.value for cap in app.caption)
