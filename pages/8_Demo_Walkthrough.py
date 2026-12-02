"""Transparent, no-API walkthrough of the HarvestShield decision workflow."""

import streamlit as st

st.title("HarvestShield Demo Walkthrough")
st.caption(
    "Illustrative scenario · No Gemini, weather, market or facility API calls are made from this page."
)
st.warning(
    "This walkthrough uses fictional example values to explain the workflow. It is not a live "
    "assessment, verified mandi quote, weather forecast, facility offer, dispatch recommendation "
    "or food-safety decision."
)

st.subheader("What HarvestShield is")
st.write(
    "HarvestShield is a post-harvest decision-support prototype. It organizes batch records, "
    "AI-assisted visible-quality observations, human review, market/weather evidence and "
    "deterministic dispatch comparison in one auditable workflow."
)

st.subheader("1. Batch intake")
col1, col2, col3 = st.columns(3)
col1.metric("Example crop", "Tomato · Firm Ripe")
col2.metric("Example quantity", "500 kg")
col3.metric("Example origin", "Kolar, Karnataka")
st.caption(
    "Example batch reference: DEMO-TOMATO-001 · Synthetic walkthrough record only; "
    "not saved to the operational database."
)

st.subheader("2. Visible-quality assessment")
st.write(
    "In a live workflow, the operator uploads a produce image. Gemini describes visible surface "
    "characteristics, image limitations and uncertainty. It does not certify food safety, official "
    "grade, internal quality or exact remaining shelf life."
)
st.info(
    "Demo state: No AI assessment has been performed for this example. For a live test, use "
    "Quality Assessment after registering a batch and confirm Gemini access is available."
)

st.subheader("3. Mandatory human review")
st.write(
    "A configured reviewer inspects the saved AI observations and either accepts the proposal, "
    "records a reasoned manual override, or rejects the assessment. Unreviewed and rejected batches "
    "remain ineligible for dispatch."
)
st.success(
    "Safety gate: the optimizer checks the persisted human-review decision. The walkthrough "
    "does not bypass reviewer authentication or create a review record."
)

st.subheader("4. Market and weather evidence")
left, right = st.columns(2)
with left:
    st.markdown("**Mandi price evidence**")
    st.write(
        "A live workflow should show commodity, mandi, source arrival date, modal price, original "
        "unit and provenance. AGMARKNET values are daily observations, not guaranteed sale prices."
    )
    st.caption("Demo state: No sample price is presented as a real market observation.")
with right:
    st.markdown("**Origin weather context**")
    st.write(
        "A live workflow should show the origin location, forecast time, temperature, relative "
        "humidity, freshness and scope. Origin weather is not route-wide telemetry."
    )
    st.caption("Demo state: No weather request or forecast has been generated.")

st.subheader("5. Deterministic dispatch evaluation")
st.write(
    "When all prerequisites are present, the Python engine compares eligible direct-to-market "
    "options using observed prices, explicit costs, estimated distance/transit and weather context. "
    "It saves an auditable recommendation snapshot."
)
st.warning(
    "Dispatch requires an accepted human review, verified market, usable fresh price observation, "
    "weather evidence and explicit operating costs. If a prerequisite is missing, the optimizer "
    "must block the run rather than invent a value. Distance and origin-weather scope are estimates; "
    "crop parameters and price multipliers remain uncalibrated unless validated."
)

st.subheader("6. Reports and audit history")
st.write(
    "Reports & History displays registered batches, saved recommendation snapshots and actual "
    "outcomes when recorded. Historical recommendations are snapshots, not live quotes."
)
st.info(
    "Demo state: No recommendation or actual outcome is fabricated or saved by this walkthrough."
)

st.subheader("Suggested judge narration")
st.code(
    "HarvestShield helps produce handlers bring batch quality observations, human review, "
    "mandi prices and weather context into one transparent dispatch workflow. The AI does not "
    "make the final decision: a human reviewer is required, and the optimizer blocks incomplete "
    "or unverified inputs. This prototype is designed for evidence-led decisions; field impact "
    "and crop-specific calibration still need validation.",
    language="text",
)

st.markdown("---")
st.caption(
    "For a live demonstration, use Overview → Register Batch → Quality Assessment → Human Review "
    "→ Market & Weather → Dispatch Optimizer → Reports & History. These application pages are "
    "implemented; live results depend on configured credentials, source availability and eligible data."
)
