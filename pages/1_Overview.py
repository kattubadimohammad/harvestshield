"""HarvestShield overview page."""

import streamlit as st

st.title("Overview")
st.write("HarvestShield connects produce intake, visible-quality review, market intelligence, weather context and dispatch decision support.")
st.info("Start with Register Batch. Quality assessments require a configured Gemini API key and available provider quota. Human review is required before quality can influence dispatch.")
st.markdown("### Current deployment status")
col1, col2, col3 = st.columns(3)
col1.metric("Batch registration", "Available")
col2.metric("Gemini vision", "Quota-limited")
col3.metric("Dispatch workflow", "In progress")
st.markdown("Use **Demo Walkthrough** to understand the intended end-to-end workflow with clearly labelled illustrative examples. Demo values are not live observations or recommendations.")
