"""Harvest batch registration page."""

from __future__ import annotations

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import streamlit as st

from harvestshield.domain.crop_registry import CropRegistry
from harvestshield.ui.auth_gate import (
    require_active_organization_context,
    require_authenticated_session,
    resolve_ui_authorization_context,
)
from harvestshield.ui.batches import BatchRegistrationError, register_batch
from harvestshield.ui.db_session import load_ui_config, ui_db_session
from harvestshield.ui.workflow_stepper import render_workflow_stepper

st.title("Register Batch")
config = load_ui_config()
session = require_authenticated_session(config)
require_active_organization_context(session, config)
render_workflow_stepper("register")
st.write("Record harvested produce and its origin before quality assessment and dispatch planning.")

try:
    with ui_db_session(config) as conn:
        CropRegistry.seed_defaults(conn)
        crop_entries = CropRegistry.list_active_entries(conn)
except Exception:
    st.error("The batch registry is temporarily unavailable. Please try again.")
    crop_entries = []

if not crop_entries:
    st.warning("No active crop profiles are available. Batch registration is currently unavailable.")
    st.stop()

crop_options = {entry.profile.common_name: entry.profile.crop_id for entry in crop_entries}
with st.form("harvestshield_register_batch", clear_on_submit=True):
    batch_label = st.text_input("Batch name / reference", placeholder="e.g. Kolar Tomato Lot 01")
    selected_crop = st.selectbox("Crop and maturity profile", list(crop_options))
    col1, col2 = st.columns(2)
    with col1:
        harvest_date = st.date_input("Harvest date", value=date.today(), max_value=date.today())
        harvest_time = st.time_input("Harvest time", value=time(8, 0))
        quantity = st.number_input("Harvest quantity (kg)", min_value=0.1, value=100.0, step=1.0)
    with col2:
        origin_label = st.text_input("Origin / village / farm", placeholder="e.g. Kolar, Karnataka")
        latitude = st.number_input("Origin latitude", min_value=-90.0, max_value=90.0, value=13.1367, format="%.6f")
        longitude = st.number_input("Origin longitude", min_value=-180.0, max_value=180.0, value=78.1292, format="%.6f")
    submitted = st.form_submit_button("Register batch", type="primary", width="stretch")

if submitted:
    harvest_dt = datetime.combine(harvest_date, harvest_time).replace(tzinfo=ZoneInfo("Asia/Kolkata"))
    try:
        with ui_db_session(config) as write_conn:
            actor = resolve_ui_authorization_context(write_conn, session)
            batch_id = register_batch(
                write_conn,
                actor=actor,
                crop_id=crop_options[selected_crop],
                batch_label=batch_label,
                harvest_timestamp=harvest_dt.isoformat(),
                initial_weight_kg=float(quantity),
                origin_label=origin_label,
                origin_lat=float(latitude),
                origin_lon=float(longitude),
            )
        st.success("Batch registered successfully.")
        st.code(batch_id)
        st.info("Quality review is pending. The initial neutral quality factor is not an AI assessment and cannot establish dispatch eligibility.")
    except PermissionError as exc:
        st.error(str(exc))
    except BatchRegistrationError as exc:
        st.error(f"Please correct the batch details: {exc}")
    except Exception:
        st.error("The batch could not be saved. Please check the details and try again.")

st.caption("Crop deterioration parameters are illustrative and uncalibrated. Registration does not certify produce quality or food safety.")
