"""Read-only reports, recommendation history, and recorded outcomes."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from harvestshield.authz import Permission, require_organization_scope
from harvestshield.integrations.vision.repository import get_batch_vision_audit
from harvestshield.ui.auth_gate import (
    require_active_organization_context,
    require_authenticated_session,
    resolve_ui_authorization_context,
)
from harvestshield.ui.db_session import load_ui_config, ui_db_session
from harvestshield.ui.explainability import (
    build_explainable_quality_card,
    build_human_review_diff,
)
from harvestshield.ui.quality_card_view import (
    render_explainable_quality_card,
    render_human_review_diff,
)
from harvestshield.ui.reports import load_organization_reports
from harvestshield.ui.workflow_stepper import render_workflow_stepper

st.title("Reports & History")
config = load_ui_config()
session = require_authenticated_session(config)
require_active_organization_context(session, config)
try:
    with ui_db_session(config) as auth_conn:
        actor = resolve_ui_authorization_context(auth_conn, session)
        require_organization_scope(actor, Permission.OVERVIEW_REPORTS_READ, conn=auth_conn)
except PermissionError as exc:
    st.error(str(exc))
    st.stop()
render_workflow_stepper("history")
st.write("Review saved batches, recommendation snapshots, and recorded outcomes.")
st.caption(
    "This page reads persisted application records. CSV exports contain only the "
    "records shown in the selected view; no operational data is changed."
)

_BATCH_COLS = [
    "Batch ID", "Batch", "Crop", "Harvest timestamp", "Initial quantity (kg)",
    "Origin", "AI assessment ID", "AI confidence", "AI defect severity",
    "Human review status", "Reviewer ID", "Reviewed at (UTC)",
    "Effective quality factor", "Registered at (UTC)",
]
_REC_COLS = [
    "Run ID", "Batch", "Batch ID", "Target market", "Strategy", "Rank",
    "Feasible", "Rejection reason", "Estimated distance (km)",
    "Estimated transit (hours)", "Observed base price (INR/kg)", "Price basis",
    "Marketable quantity (kg)", "Estimated spoilage loss (kg)",
    "Estimated gross revenue (INR)", "Estimated net return (INR)",
    "Scientific safety status", "Calibration status", "Saved at (UTC)",
]
_OUTCOME_COLS = [
    "Outcome ID", "Batch", "Batch ID", "Actual market",
    "Actual sold quantity (kg)", "Actual spoilage (kg)",
    "Actual sale price (INR/kg)", "Actual total costs (INR)",
    "Actual net return (INR)", "Notes", "Recorded at (UTC)",
]

try:
    with ui_db_session(config) as conn:
        snapshot = load_organization_reports(
            conn,
            actor=resolve_ui_authorization_context(conn, session),
        )
        batches = pd.DataFrame(snapshot.batches, columns=_BATCH_COLS)
        recommendations = pd.DataFrame(snapshot.recommendations, columns=_REC_COLS)
        outcomes = pd.DataFrame(snapshot.outcomes, columns=_OUTCOME_COLS)
except PermissionError as exc:
    st.error(str(exc))
    st.stop()
except Exception as exc:
    st.error("Reports could not be loaded from the application database.")
    st.caption(f"Diagnostic: {type(exc).__name__}. No records were changed.")
    st.stop()

batch_count = len(batches)
recommendation_count = len(recommendations)
outcome_count = len(outcomes)
c1, c2, c3 = st.columns(3)
c1.metric("Registered batches", batch_count)
c2.metric("Saved recommendation records", recommendation_count)
c3.metric("Recorded outcomes", outcome_count)

if batches.empty:
    st.info("No registered batches are available yet.")
else:
    def _format_effective_q_eff(row: pd.Series) -> str:
        status = str(row["Human review status"] or "")
        if status in {"accepted_unmodified", "manually_overridden"}:
            val = row["Effective quality factor"]
            return f"{float(val):.2f}" if pd.notna(val) else "N/A"
        if status == "rejected_mismatch_or_invalid":
            return "Not approved (Rejected)"
        return "Pending review"

    batches["Effective quality factor"] = batches.apply(_format_effective_q_eff, axis=1)
    st.subheader("Batch history")
    status_values = ["All"] + sorted(
        str(value) for value in batches["Human review status"].dropna().unique()
    )
    selected_status = st.selectbox("Filter by human review status", status_values)
    batch_view = batches.copy()
    if selected_status != "All":
        batch_view = batch_view[
            batch_view["Human review status"] == selected_status
        ]
    st.dataframe(batch_view, width="stretch", hide_index=True)
    st.download_button(
        "Download batch history (CSV)",
        data=batch_view.to_csv(index=False).encode("utf-8"),
        file_name="harvestshield_batch_history.csv",
        mime="text/csv",
    )

    assessed_batches = batches[batches["AI assessment ID"].notna()]
    if not assessed_batches.empty:
        with st.expander("Inspect AI vs. Human Review Audit Trail"):
            audit_labels = {
                f"{row['Batch']} · {row['Crop']} · {str(row['Batch ID'])[:8]}": str(row["Batch ID"])
                for _, row in assessed_batches.iterrows()
            }
            selected_audit_label = st.selectbox(
                "Select assessed batch", list(audit_labels), key="history_audit_batch"
            )
            try:
                with ui_db_session(config) as audit_conn:
                    audit_record = get_batch_vision_audit(
                        audit_conn,
                        audit_labels[selected_audit_label],
                        actor=resolve_ui_authorization_context(audit_conn, session),
                    )
            except (KeyError, PermissionError) as exc:
                st.error(str(exc))
                audit_record = None
            if audit_record is not None:
                payload = audit_record.get("ai_assessment_payload", {})
                render_human_review_diff(
                    build_human_review_diff(audit_record, audit=audit_record)
                )
                render_explainable_quality_card(
                    build_explainable_quality_card(
                        payload if isinstance(payload, dict) else {},
                        batch_row=audit_record,
                        low_confidence_threshold=config.ai_low_confidence_threshold,
                    )
                )

st.divider()
st.subheader("Dispatch recommendation history")
if recommendations.empty:
    st.info("No dispatch recommendation snapshots have been saved.")
else:
    run_ids = ["All"] + sorted(
        recommendations["Run ID"].dropna().astype(str).unique().tolist(),
        reverse=True,
    )
    selected_run = st.selectbox("Filter by recommendation run", run_ids)
    recommendation_view = recommendations.copy()
    if selected_run != "All":
        recommendation_view = recommendation_view[
            recommendation_view["Run ID"].astype(str) == selected_run
        ]
    st.dataframe(recommendation_view, width="stretch", hide_index=True)
    st.download_button(
        "Download recommendation history (CSV)",
        data=recommendation_view.to_csv(index=False).encode("utf-8"),
        file_name="harvestshield_recommendation_history.csv",
        mime="text/csv",
    )

st.divider()
st.subheader("Recorded actual outcomes")
if outcomes.empty:
    st.info("No actual batch outcomes have been recorded.")
else:
    st.dataframe(outcomes, width="stretch", hide_index=True)
    st.download_button(
        "Download actual outcomes (CSV)",
        data=outcomes.to_csv(index=False).encode("utf-8"),
        file_name="harvestshield_actual_outcomes.csv",
        mime="text/csv",
    )

st.caption(
    "Historical recommendations are saved snapshots, not live quotes or current dispatch advice. "
    "AI observations and quality-factor proposals remain subject to the recorded human-review decision."
)
