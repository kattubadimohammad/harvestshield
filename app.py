"""HarvestShield Streamlit entry point — M6 dashboard application shell."""

from __future__ import annotations

import sys
from pathlib import Path

_SRC_DIR = str(Path(__file__).resolve().parent / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

import streamlit as st

st.set_page_config(
    page_title="HarvestShield",
    page_icon="🌾",
    layout="wide",
    initial_sidebar_state="expanded",
)

overview = st.Page("pages/1_Overview.py", title="Overview", icon=":material/dashboard:", default=True)
register = st.Page("pages/2_Register_Batch.py", title="Register Batch", icon=":material/add_box:")
quality = st.Page("pages/3_Quality_Assessment.py", title="Quality Assessment", icon=":material/health_and_safety:")
review = st.Page("pages/7_Human_Review.py", title="Human Review", icon=":material/fact_check:")
market = st.Page("pages/4_Market_Weather.py", title="Market & Weather", icon=":material/cloud:")
optimizer = st.Page("pages/5_Dispatch_Optimizer.py", title="Dispatch Optimizer", icon=":material/route:")
history = st.Page("pages/6_Reports_History.py", title="Reports & History", icon=":material/assessment:")
demo = st.Page("pages/8_Demo_Walkthrough.py", title="Demo Walkthrough", icon=":material/slideshow:")

st.title("🌾 HarvestShield")
st.caption("Save More of Every Harvest. Make Smarter Market Decisions. Reduce Food Loss.")

navigation = st.navigation(
    {
        "Workspace": [overview, register, quality, review],
        "Intelligence": [market, optimizer],
        "Records": [history],
        "Demo": [demo],
    }
)
navigation.run()
