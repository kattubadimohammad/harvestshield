"""HarvestShield Streamlit entry point — M6 dashboard application shell."""

from __future__ import annotations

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

st.title("🌾 HarvestShield")
st.caption("Save More of Every Harvest. Make Smarter Market Decisions. Reduce Food Loss.")
st.info(
    "M6 dashboard implementation is in progress. Batch registration is available; "
    "quality assessment, market and weather intelligence, dispatch optimization, "
    "and reporting are still being built. Opening the app does not create batch "
    "records or trigger external API calls or AI assessments."
)

navigation = st.navigation(
    {
        "Workspace": [overview, register, quality, review],
        "Intelligence": [market, optimizer],
        "Records": [history],
    }
)
navigation.run()
