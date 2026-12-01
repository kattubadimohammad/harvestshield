"""Dispatch optimizer page shell."""

import streamlit as st

st.title("Dispatch Optimizer")
st.write("Compare eligible dispatch options using the deterministic HarvestShield engine.")
st.warning(
    "Dispatch estimates depend on validated inputs and illustrative crop parameters "
    "may be uncalibrated. They are not guaranteed returns."
)
st.info("The optimizer is not invoked from this placeholder.")
