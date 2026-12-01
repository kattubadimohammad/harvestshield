"""Market and weather intelligence page shell."""

import streamlit as st

st.title("Market & Weather")
st.write("Review mandi observations and origin-anchored weather information.")
st.info("No external requests are made from this placeholder.")
st.caption(
    "Mandi prices are observations for reported dates, not guaranteed sale prices. "
    "Origin weather is not route-wide weather telemetry."
)
