"""Human review workflow for persisted Gemini Vision assessments."""

from __future__ import annotations

import json
from datetime import datetime, timezone

from harvestshield.ui.explainability import (
    build_explainable_quality_card,
    build_human_review_diff,
)
from harvestshield.ui.quality_card_view import (
    render_explainable_quality_card,
    render_human_review_diff,
)
from harvestshield.ui.auth_gate import (
    require_active_organization_context,
    require_authenticated_session,
    resolve_ui_authorization_context,
)
from harvestshield.ui.workflow_stepper import render_workflow_stepper

import streamlit as st

from harvestshield.authz import Permission, require_permission
from harvestshield.integrations.vision.models import HumanQualityReview
from harvestshield.integrations.vision.repository import (
    apply_human_vision_review,
    get_batch_vision_audit,
)
from harvestshield.ui.db_session import load_ui_config, ui_db_session
from harvestshield.db.connection import execute_backend_sql

st.title("Human Review & Approval")
config = load_ui_config()
session = require_authenticated_session(config)
require_active_organization_context(session, config)
try:
    with ui_db_session(config) as auth_conn:
        actor = resolve_ui_authorization_context(auth_conn, session)
        require_permission(actor, Permission.HUMAN_REVIEW_DECIDE, conn=auth_conn)
except PermissionError as exc:
    st.error(str(exc))
    st.stop()
render_workflow_stepper("review")
st.write("Review the saved AI observations before the quality factor can influence dispatch planning.")
st.warning(
    "Authenticated reviewer identity is recorded automatically from your active session. "
    "Accept unmodified is available only when crop match and assessment safeguards pass. "
    "Manual override requires a documented reason. Operators cannot review their own registered "
    "or AI-assessed batches. Rejected batches remain blocked from dispatch."
)
st.info(f"Authenticated reviewer: **{session.display_name}** (`@{session.username}`)")

try:
    with ui_db_session(config) as conn:
        actor = resolve_ui_authorization_context(conn, session)
        rows = execute_backend_sql(
            conn,
            sqlite_sql="""
            SELECT batch_id, batch_label, crop_id, harvest_timestamp,
                   initial_weight_kg, origin_label, ai_assessment_id,
                   ai_quality_factor, ai_confidence, ai_defect_severity,
                   effective_quality_factor, human_review_status,
                   created_by_user_id, ai_assessed_by_user_id
            FROM harvest_batches
            WHERE organization_id = ?
              AND ai_assessment_id IS NOT NULL AND human_review_status = 'pending_review'
            ORDER BY ai_assessed_at DESC, batch_label ASC
            """,
            postgres_sql="""
            SELECT batch_id, batch_label, crop_id, harvest_timestamp,
                   initial_weight_kg, origin_label, ai_assessment_id,
                   ai_quality_factor, ai_confidence, ai_defect_severity,
                   effective_quality_factor, human_review_status,
                   created_by_user_id, ai_assessed_by_user_id
            FROM harvest_batches
            WHERE organization_id = %s
              AND ai_assessment_id IS NOT NULL AND human_review_status = 'pending_review'
            ORDER BY ai_assessed_at DESC, batch_label ASC
            """,
            params=(actor.organization_id,),
        ).fetchall()
        batches = [dict(row) for row in rows]
except Exception:
    st.error("The batch review queue is temporarily unavailable.")
    batches = []

if not batches:
    st.info("There are no pending AI assessments to review.")
    st.stop()

labels = {
    f"{b['batch_label']} · {b['crop_id']} · {b['batch_id'][:8]}": b
    for b in batches
}
selected = st.selectbox("Select batch awaiting review", list(labels))
batch = labels[selected]

st.subheader(batch["batch_label"])
st.caption(
    f"Batch ID: {batch['batch_id']} · Crop profile: {batch['crop_id']} · "
    f"Harvest: {batch['harvest_timestamp']} · Quantity: {batch['initial_weight_kg']:.2f} kg · "
    f"Origin: {batch['origin_label']}"
)

with ui_db_session(config) as review_conn:
    audit_actor = resolve_ui_authorization_context(review_conn, session)
    audit = get_batch_vision_audit(
        review_conn,
        str(batch["batch_id"]),
        actor=audit_actor,
    )

payload = audit.get("ai_assessment_payload", {})
assessment = payload.get("assessment", {}) if isinstance(payload, dict) else {}
raw = assessment.get("raw_assessment", {}) if isinstance(assessment, dict) else {}
proposal = payload.get("q_eff_proposal", {}) if isinstance(payload, dict) else {}

card = build_explainable_quality_card(
    payload if isinstance(payload, dict) else {},
    batch_row=batch,
    low_confidence_threshold=config.ai_low_confidence_threshold,
)
render_explainable_quality_card(card)
render_human_review_diff(build_human_review_diff(batch, audit=audit))

can_accept = (
    batch["ai_quality_factor"] is not None
    and assessment.get("crop_match_status") == "matched"
    and not proposal.get("auto_apply_blocked", True)
)
choices = ["Manual override", "Reject assessment"]
if can_accept:
    choices.insert(0, "Accept AI proposal unchanged")

is_self_review = (
    batch.get("created_by_user_id") == session.user_id
    or batch.get("ai_assessed_by_user_id") == session.user_id
)
if is_self_review:
    st.error(
        "Separation of duties: you registered or assessed this batch, so another "
        "authenticated reviewer must complete human review."
    )

decision_label = st.selectbox("Review decision", choices, key="human_review_decision")

with st.form("human_review_form"):
    if decision_label == "Accept AI proposal unchanged":
        proposed = float(batch["ai_quality_factor"])
        defect_default = raw.get("defect_severity", batch["ai_defect_severity"] or "unknown")
        st.info(f"Accept unchanged will apply Q factor {proposed:.2f} and defect severity {defect_default}.")
        q_eff = proposed
        defect = defect_default if defect_default in ["none", "low", "moderate", "severe"] else "none"
        notes = st.text_area("Review notes", placeholder="Explain why the AI proposal is accepted", max_chars=500)
    elif decision_label == "Manual override":
        default_q = float(batch["ai_quality_factor"] or batch["effective_quality_factor"] or 0.75)
        q_eff = st.number_input("Approved effective quality factor", min_value=0.30, max_value=1.00, value=default_q, step=0.01, format="%.2f")
        current_defect = raw.get("defect_severity", "unknown")
        options = ["none", "low", "moderate", "severe"]
        defect = st.selectbox("Reviewer-confirmed defect severity", options, index=options.index(current_defect) if current_defect in options else 0)
        notes = st.text_area("Override reason (required)", placeholder="Explain the evidence for changing the AI proposal", max_chars=500)
    else:
        q_eff = float(batch["effective_quality_factor"])
        current_defect = raw.get("defect_severity", "unknown")
        options = ["none", "low", "moderate", "severe"]
        defect = current_defect if current_defect in options else "none"
        notes = st.text_area("Rejection reason (required)", placeholder="Explain why this assessment is invalid or mismatched", max_chars=500)

    submitted = st.form_submit_button("Save human review", type="primary")

if submitted:
    try:
        decision = {
            "Accept AI proposal unchanged": "accept_unmodified",
            "Manual override": "manual_override",
            "Reject assessment": "reject_mismatch_or_invalid",
        }[decision_label]
        review = HumanQualityReview(
            reviewer_id=session.username,
            decision=decision,
            effective_quality_factor=float(q_eff),
            defect_severity=defect,
            notes=notes,
            reviewed_at=datetime.now(timezone.utc).isoformat(),
        )
        with ui_db_session(config) as save_conn:
            actor = resolve_ui_authorization_context(save_conn, session)
            apply_human_vision_review(
                save_conn,
                actor=actor,
                batch_id=str(batch["batch_id"]),
                review=review,
            )
        if decision == "reject_mismatch_or_invalid":
            st.error("Assessment rejected. This batch remains ineligible for dispatch.")
        elif decision == "manual_override":
            st.success("Manual review saved. The reviewer-provided quality factor and defect severity were applied.")
        else:
            st.success("AI proposal accepted unchanged after human review.")
        st.rerun()
    except PermissionError as exc:
        st.error(str(exc))
    except (ValueError, KeyError) as exc:
        st.error(f"Review was not saved: {exc}")
    except Exception:
        st.error("Review could not be saved. Check the local app logs.")

st.caption(
    "Review decisions are recorded with reviewer ID, UTC timestamp and notes. The passphrase is verified "
    "against a SHA-256 digest and is never stored in the review record. This is a demo credential gate, "
    "not enterprise SSO or multi-factor authentication. A completed decision cannot be overwritten. "
    "Rejection never applies the proposed quality factor."
)
