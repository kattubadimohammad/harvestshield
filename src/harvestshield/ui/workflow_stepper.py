"""Compact workflow progress indicator for HarvestShield Streamlit pages."""

from __future__ import annotations

import streamlit as st

WORKFLOW_STEPS: tuple[tuple[str, str], ...] = (
    ("register", "1. Register Batch"),
    ("quality", "2. AI Vision"),
    ("review", "3. Human Review"),
    ("market", "4. Market & Weather"),
    ("optimizer", "5. Dispatch Optimizer"),
    ("history", "6. Reports & Audit"),
)


def render_workflow_stepper(current_step: str) -> None:
    """Render a clean 6-step progress indicator highlighting the active stage."""
    parts: list[str] = []
    reached_current = False
    for key, label in WORKFLOW_STEPS:
        if key == current_step:
            parts.append(f"**[{label}]**")
            reached_current = True
        elif not reached_current:
            parts.append(f"✓ {label}")
        else:
            parts.append(label)
    st.caption(" → ".join(parts))
