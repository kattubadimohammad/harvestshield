"""Read-only reports, recommendation history, and recorded outcomes."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from harvestshield.authz import Permission, require_permission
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
from harvestshield.ui.workflow_stepper import render_workflow_stepper

st.title("Reports & History")
config = load_ui_config()
session = require_authenticated_session(config)
require_active_organization_context(session, config)
with ui_db_session(config) as auth_conn:
    actor = resolve_ui_authorization_context(auth_conn, session)
    require_permission(actor, Permission.OVERVIEW_REPORTS_READ, conn=auth_conn)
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
        batch_rows = conn.execute(
            """
            SELECT
                batch_id AS "Batch ID",
                batch_label AS "Batch",
                crop_id AS "Crop",
                harvest_timestamp AS "Harvest timestamp",
                initial_weight_kg AS "Initial quantity (kg)",
                origin_label AS "Origin",
                ai_assessment_id AS "AI assessment ID",
                ai_confidence AS "AI confidence",
                ai_defect_severity AS "AI defect severity",
                human_review_status AS "Human review status",
                human_reviewer_id AS "Reviewer ID",
                human_reviewed_at AS "Reviewed at (UTC)",
                effective_quality_factor AS "Effective quality factor",
                created_at AS "Registered at (UTC)"
            FROM harvest_batches
            WHERE organization_id IS NOT NULL
            ORDER BY created_at DESC, batch_label ASC
            """
        ).fetchall()
        batches = pd.DataFrame([dict(r) for r in batch_rows], columns=_BATCH_COLS)

        rec_rows = conn.execute(
            """
            SELECT
                r.run_id AS "Run ID",
                b.batch_label AS "Batch",
                b.batch_id AS "Batch ID",
                m.market_name AS "Target market",
                r.strategy_type AS "Strategy",
                r.rank_order AS "Rank",
                r.is_feasible AS "Feasible",
                r.rejection_reason AS "Rejection reason",
                r.est_road_distance_km AS "Estimated distance (km)",
                r.est_transit_hours AS "Estimated transit (hours)",
                r.observed_base_price_inr_per_kg AS "Observed base price (INR/kg)",
                r.price_basis_type AS "Price basis",
                r.est_marketable_qty_kg AS "Marketable quantity (kg)",
                r.est_spoilage_loss_kg AS "Estimated spoilage loss (kg)",
                r.gross_revenue_inr AS "Estimated gross revenue (INR)",
                r.net_return_inr AS "Estimated net return (INR)",
                r.scientific_safety_status AS "Scientific safety status",
                r.calibration_status AS "Calibration status",
                r.created_at AS "Saved at (UTC)"
            FROM dispatch_recommendations r
            JOIN harvest_batches b ON b.batch_id = r.batch_id
            JOIN market_locations m ON m.market_id = r.target_market_id
            WHERE r.organization_id IS NOT NULL AND b.organization_id IS NOT NULL
            ORDER BY r.created_at DESC, r.run_id, r.rank_order
            """
        ).fetchall()
        recommendations = pd.DataFrame([dict(r) for r in rec_rows], columns=_REC_COLS)

        outcome_rows = conn.execute(
            """
            SELECT
                o.outcome_id AS "Outcome ID",
                b.batch_label AS "Batch",
                b.batch_id AS "Batch ID",
                m.market_name AS "Actual market",
                o.actual_sold_weight_kg AS "Actual sold quantity (kg)",
                o.actual_spoilage_kg AS "Actual spoilage (kg)",
                o.actual_sale_price_inr_per_kg AS "Actual sale price (INR/kg)",
                o.actual_total_costs_inr AS "Actual total costs (INR)",
                o.actual_net_return_inr AS "Actual net return (INR)",
                o.farmer_notes AS "Notes",
                o.recorded_at AS "Recorded at (UTC)"
            FROM actual_batch_outcomes o
            JOIN harvest_batches b ON b.batch_id = o.batch_id
            JOIN market_locations m ON m.market_id = o.actual_market_id
            WHERE o.organization_id IS NOT NULL AND b.organization_id IS NOT NULL
            ORDER BY o.recorded_at DESC
            """
        ).fetchall()
        outcomes = pd.DataFrame([dict(r) for r in outcome_rows], columns=_OUTCOME_COLS)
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
            with ui_db_session(config) as audit_conn:
                audit_record = get_batch_vision_audit(
                    audit_conn,
                    audit_labels[selected_audit_label],
                    actor=resolve_ui_authorization_context(audit_conn, session),
                )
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
