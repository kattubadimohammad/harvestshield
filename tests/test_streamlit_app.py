"""Smoke tests for the M6 Streamlit navigation shell."""

from pathlib import Path

from streamlit.testing.v1 import AppTest


def test_app_shell_starts_without_credentials_or_backend_side_effects() -> None:
    app_path = Path(__file__).resolve().parents[1] / "app.py"
    app = AppTest.from_file(str(app_path)).run()

    assert not app.exception
    assert any("HarvestShield" in title.value for title in app.title)
    assert any("Register Batch" in item.label for item in app.button) or any(
        "Gemini API key" in item.value for item in app.info
    )
