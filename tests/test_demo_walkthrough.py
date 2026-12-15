"""Targeted AppTest verification for the public Demo Walkthrough page."""

from __future__ import annotations

from pathlib import Path

from streamlit.testing.v1 import AppTest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_DEMO_PAGE = str(_REPO_ROOT / "pages" / "8_Demo_Walkthrough.py")


def test_demo_walkthrough_default_state_and_disclosures() -> None:
    app = AppTest.from_file(_DEMO_PAGE, default_timeout=60).run(timeout=60)
    assert not app.exception
    assert any("Demo Walkthrough" in t.value for t in app.title)
    assert any("SIMULATED SANDBOX" in w.value for w in app.warning)
    assert not app.code
    assert any("HarvestShield helps produce handlers" in info.value for info in app.info)
    assert any(
        "TOTAL_SPOILAGE_LOSS" in err.value and "Projected spoilage reaches 100%" in err.value
        for err in app.error
    )
    assert len(app.dataframe) == 1
    assert len(app.dataframe[0].value) == 2


def test_demo_walkthrough_simulator_and_all_safety_gates() -> None:
    app = AppTest.from_file(_DEMO_PAGE, default_timeout=60).run(timeout=60)
    assert not app.exception

    # Lower transit duration to 4.0h -> clears TOTAL_SPOILAGE_LOSS and unlocks Rank 3 cold-hub option
    app.slider(key="demo_transit").set_value(4.0).run(timeout=60)
    assert not app.exception
    assert not app.error
    assert len(app.dataframe[0].value) == 3

    # Uncheck Gate 2 -> triggers CAPACITY_UNCONFIRMED with plain-English explanation
    app.checkbox(key="demo_hub_confirmed").uncheck().run(timeout=60)
    assert not app.exception
    assert any(
        "CAPACITY_UNCONFIRMED" in err.value and "Gate 2 (Fresh Capacity)" in err.value
        for err in app.error
    )

    # Re-check Gate 2 and uncheck Gate 4 -> triggers MANUAL_REVIEW_REQUIRED_UNKNOWN_THRESHOLD
    app.checkbox(key="demo_hub_confirmed").check().run(timeout=60)
    app.checkbox(key="demo_threshold_auth").uncheck().run(timeout=60)
    assert not app.exception
    assert any(
        "MANUAL_REVIEW_REQUIRED_UNKNOWN_THRESHOLD" in err.value
        and "Gate 4 (Threshold Safety)" in err.value
        for err in app.error
    )
