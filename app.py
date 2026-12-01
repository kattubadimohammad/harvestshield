"""HarvestShield Streamlit entry point — M6 Task 1 application shell."""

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
market = st.Page("pages/4_Market_Weather.py", title="Market & Weather", icon=":material/cloud:")
optimizer = st.Page("pages/5_Dispatch_Optimizer.py", title="Dispatch Optimizer", icon=":material/route:")
history = st.Page("pages/6_Reports_History.py", title="Reports & History", icon=":material/assessment:")

st.title("🌾 HarvestShield")
st.caption("Save More of Every Harvest. Make Smarter Market Decisions. Reduce Food Loss.")
st.info(
    "M6 dashboard foundation is being built. These pages are navigation placeholders; "
    "no batch data, external API calls, AI assessments, or dispatch recommendations "
    "are created by opening the app."
)

navigation = st.navigation(
    {
        "Workspace": [overview, register, quality],
        "Intelligence": [market, optimizer],
        "Records": [history],
    }
)
navigation.run()
