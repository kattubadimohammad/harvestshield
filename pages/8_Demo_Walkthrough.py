"""Transparent, no-API walkthrough of the HarvestShield decision workflow."""

import streamlit as st

st.title("HarvestShield Demo Walkthrough")
st.caption("Illustrative scenario · No Gemini, weather, market or facility API calls are made from this page.")
st.warning(
    "This walkthrough uses fictional example values to explain the workflow. "
    "It is not a live assessment, verified mandi quote, weather forecast, facility offer, "
    "dispatch recommendation or food-safety decision."
)

st.subheader("1. Batch intake")
col1, col2, col3 = st.columns(3)
col1.metric("Example crop", "Tomato · Firm Ripe")
col2.metric("Example quantity", "500 kg")
col3.metric("Example origin", "Kolar, Karnataka")
st.caption("Example batch reference: DEMO-TOMATO-001 · Synthetic walkthrough record only; not saved to the operational database.")

st.subheader("2. Visible-quality assessment")
st.write(
    "In a live workflow, the operator uploads a produce image. Gemini describes only visible "
    "surface characteristics, image limitations and uncertainty. It does not certify food safety, "
    "official grade, internal quality or exact remaining shelf life."
)
st.info("Demo state: Simulated assessment preview intentionally omitted. No AI assessment has been performed for this example.")

st.subheader("3. Market and weather evidence")
left, right = st.columns(2)
with left:
    st.markdown("**Market evidence**")
    st.write("A live workflow should show commodity, mandi, observed date, modal price, units and source provenance.")
    st.caption("Demo state: No sample price is displayed as a real market observation.")
with right:
    st.markdown("**Weather context**")
    st.write("A live workflow should show origin-anchored weather observations or forecast, freshness and exposure scope.")
    st.caption("Demo state: No weather request or forecast has been generated.")

st.subheader("4. Deterministic dispatch evaluation")
st.write(
    "The Python engine compares explicitly supplied candidate routes, transit assumptions, "
    "weather exposure, crop parameters, price basis and itemized costs. It ranks feasible "
    "options only when required inputs and safety gates are satisfied."
)
st.warning("No net-return figure or winning route is fabricated in this walkthrough. Crop deterioration parameters and price multipliers remain uncalibrated illustrative assumptions unless supported by traceable evidence.")

st.subheader("5. Human decision and audit trail")
st.write(
    "A reviewer must authenticate and accept, manually override with a documented reason, "
    "or reject the saved AI assessment. Rejected or unreviewed batches remain ineligible "
    "for dispatch. Evidence, assumptions and decision provenance should remain visible."
)
st.success("Demo walkthrough complete · Illustrative only · No operational records changed")

st.markdown("---")
st.caption("For a real test, use Register Batch → Quality Assessment → Human Review. Market, weather, optimizer and reporting pages are still being implemented.")
