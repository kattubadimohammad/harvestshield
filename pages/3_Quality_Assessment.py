"""Produce quality assessment page shell."""

import streamlit as st

st.title("Quality Assessment")
st.write("Upload a produce image for AI-assisted visible quality observations.")
st.warning(
    "AI observations are not food-safety certification, an official grade, "
    "or an exact shelf-life prediction."
)
st.info("Image intake and Gemini Vision are not called from this placeholder.")
