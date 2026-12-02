"""HarvestShield overview page."""

import streamlit as st

st.title("Overview")
st.write(
    "HarvestShield connects produce intake, visible-quality review, market intelligence, "
    "weather context and dispatch decision support."
)
st.info(
    "Start with Register Batch. Quality assessments require configured Gemini access and "
    "available provider quota. A human review is required before quality can influence dispatch."
)
st.markdown("### Prototype status")
col1, col2, col3 = st.columns(3)
col1.metric("Batch registration", "Implemented")
col2.metric("Gemini vision", "Quota / key dependent")
col3.metric("Dispatch optimizer", "Prerequisite-gated")
st.caption(
    "The application pages are implemented, but a public page load does not verify every live "
    "integration. Market prices, weather, and dispatch results depend on current source availability "
    "and valid batch evidence."
)
st.markdown("### Recommended workflow")
st.markdown(
    "1. Register a batch.\n"
    "2. Assess visible quality when Gemini is available.\n"
    "3. Complete authenticated human review.\n"
    "4. Fetch market and origin-weather evidence.\n"
    "5. Run dispatch only when all eligibility checks pass.\n"
    "6. Review saved records in Reports & History."
)
st.info(
    "Use Demo Walkthrough for an illustrative explanation only. Its example is fictional and "
    "does not represent a live assessment, verified market quote, forecast, or recommendation."
)
