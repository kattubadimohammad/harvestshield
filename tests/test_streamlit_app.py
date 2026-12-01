"""Smoke tests for the M6 Streamlit navigation shell."""

from streamlit.testing.v1 import AppTest


def test_app_shell_starts_without_credentials_or_backend_side_effects() -> None:
    app = AppTest.from_file("app.py").run()

    assert not app.exception
    assert any("HarvestShield" in title.value for title in app.title)
    assert any("M6 dashboard foundation" in item.value for item in app.info)
