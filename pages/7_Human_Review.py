"""Human review workflow for persisted Gemini Vision assessments."""

from __future__ import annotations

import json
from datetime import datetime, timezone

from harvestshield.ui.reviewer_auth import verify_reviewer_credentials

import streamlit as st

from harvestshield.config import AppConfig
from harvestshield.db.schema import initialize_database
from harvestshield.integrations.vision.models import HumanQualityReview
from harvestshield.integrations.vision.repository import (
    apply_human_vision_review,
    get_batch_vision_audit,
)

st.title("Human Review & Approval")
st.write("Review the saved AI observations before the quality factor can influence dispatch planning.")
st.warning(
    "Reviewer ID and passphrase must match a locally configured reviewer credential. "
    "Accept unmodified is available only when crop match and assessment safeguards pass. "
    "Manual override requires a documented reason. Rejected batches remain blocked from dispatch."
)

try:
    reviewer_credentials = dict(st.secrets.get("reviewers", {}))
except Exception:
    reviewer_credentials = {}

if not reviewer_credentials:
    st.error(
        "Reviewer authentication is not configured. Add reviewer credential hashes to "
        "your local .streamlit/secrets.toml file before submitting a review."
    )

config = AppConfig.from_env()
conn = None
try:
    conn = initialize_database(config.db_path)
    rows = conn.execute(
        """
        SELECT batch_id, batch_label, crop_id, harvest_timestamp,
               initial_weight_kg, origin_label, ai_assessment_id,
               ai_quality_factor, ai_confidence, ai_defect_severity,
               effective_quality_factor, human_review_status
        FROM harvest_batches
        WHERE ai_assessment_id IS NOT NULL AND human_review_status = 'pending_review'
        ORDER BY ai_assessed_at DESC, batch_label ASC
        """
    ).fetchall()
    batches = [dict(row) for row in rows]
except Exception:
    st.error("The batch review queue is temporarily unavailable.")
    batches = []
finally:
    if conn is not None:
        conn.close()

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

review_conn = None
try:
    review_conn = initialize_database(config.db_path)
    audit = get_batch_vision_audit(review_conn, str(batch["batch_id"]))
finally:
    if review_conn is not None:
        review_conn.close()

payload = audit.get("ai_assessment_payload", {})
assessment = payload.get("assessment", {}) if isinstance(payload, dict) else {}
raw = assessment.get("raw_assessment", {}) if isinstance(assessment, dict) else {}
proposal = payload.get("q_eff_proposal", {}) if isinstance(payload, dict) else {}

left, middle, right = st.columns(3)
left.metric("AI proposed Q factor", "Not available" if batch["ai_quality_factor"] is None else f"{batch['ai_quality_factor']:.2f}")
middle.metric("AI confidence", "Not available" if batch["ai_confidence"] is None else f"{batch['ai_confidence']:.0%}")
right.metric("AI defect severity", str(batch["ai_defect_severity"] or "unknown"))

st.write(f"**Identified crop:** {batch['crop_id']} / {batch['batch_label']}")
st.write(f"**Crop match:** {assessment.get('crop_match_status', 'not recorded')}")
st.write(f"**Maturity validation:** {assessment.get('maturity_validation_status', 'not recorded')}")
st.write(f"**Visual category:** {raw.get('visual_quality_category', 'not recorded')}")

st.markdown("**Visible observations**")
for item in raw.get("visible_observations", []):
    st.write(f"• {item}")
if raw.get("visible_defect_indicators"):
    st.markdown("**Visible defect indicators**")
    for item in raw["visible_defect_indicators"]:
        st.write(f"• {item}")
if raw.get("image_limitations"):
    st.markdown("**Image limitations**")
    for item in raw["image_limitations"]:
        st.write(f"• {item}")
flags = assessment.get("uncertainty_flags", [])
if flags:
    st.warning("Uncertainty flags: " + ", ".join(flags))
if proposal.get("block_reasons"):
    st.warning("AI review blocks: " + ", ".join(proposal["block_reasons"]))

can_accept = (
    batch["ai_quality_factor"] is not None
    and assessment.get("crop_match_status") == "matched"
    and not proposal.get("auto_apply_blocked", True)
)
choices = ["Manual override", "Reject assessment"]
if can_accept:
    choices.insert(0, "Accept AI proposal unchanged")

reviewer = st.text_input("Reviewer ID", placeholder="Enter your configured reviewer ID")
reviewer_passphrase = st.text_input("Reviewer passphrase", type="password")
if st.button("Verify reviewer credentials"):
    if verify_reviewer_credentials(reviewer, reviewer_passphrase, reviewer_credentials):
        st.success("Reviewer credentials verified. No review decision has been saved.")
    else:
        st.error("Reviewer credentials are invalid or reviewer access is not configured.")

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
        if not verify_reviewer_credentials(reviewer, reviewer_passphrase, reviewer_credentials):
            raise ValueError("Reviewer credentials are invalid or reviewer access is not configured.")
        decision = {
            "Accept AI proposal unchanged": "accept_unmodified",
            "Manual override": "manual_override",
            "Reject assessment": "reject_mismatch_or_invalid",
        }[decision_label]
        review = HumanQualityReview(
            reviewer_id=reviewer,
            decision=decision,
            effective_quality_factor=float(q_eff),
            defect_severity=defect,
            notes=notes,
            reviewed_at=datetime.now(timezone.utc).isoformat(),
        )
        save_conn = initialize_database(config.db_path)
        try:
            apply_human_vision_review(save_conn, batch_id=str(batch["batch_id"]), review=review)
        finally:
            save_conn.close()
        if decision == "reject_mismatch_or_invalid":
            st.error("Assessment rejected. This batch remains ineligible for dispatch.")
        elif decision == "manual_override":
            st.success("Manual review saved. The reviewer-provided quality factor and defect severity were applied.")
        else:
            st.success("AI proposal accepted unchanged after human review.")
        st.rerun()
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
