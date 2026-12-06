"""Streamlit rendering helpers for the Explainable AI Quality Card and audit trail."""

from __future__ import annotations

import streamlit as st

from harvestshield.ui.explainability import ExplainableQualityCard, HumanReviewAuditDiff


def render_explainable_quality_card(card: ExplainableQualityCard) -> None:
    """Render a structured, transparent Explainable AI Quality Card in Streamlit."""
    with st.container(border=True):
        st.markdown("#### Explainable AI Quality Card")
        st.caption(card.scope_disclaimer)

        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Identified crop", card.identified_crop)
        m2.metric(
            "Confidence",
            "N/A" if card.overall_confidence is None else f"{card.overall_confidence:.0%}",
        )
        m3.metric("Defect severity", card.defect_severity)
        m4.metric(
            "Proposed Q_eff (uncalibrated)",
            "Manual only" if card.proposed_q_eff is None else f"{card.proposed_q_eff:.2f}",
        )

        st.write(
            f"**Crop match:** `{card.crop_match_status}` · "
            f"**Visual category:** `{card.visual_quality_category}` · "
            f"**Maturity:** `{card.maturity_indicator}` -> `{card.validated_ripeness_stage}`"
        )
        st.write(f"**Confidence band:** {card.confidence_band}")
        st.caption(card.confidence_guardrail_note)

        left, right = st.columns(2)
        with left:
            st.markdown("**Visible observations (surface facts)**")
            if card.visible_observations:
                for item in card.visible_observations:
                    st.write(f"• {item}")
            else:
                st.caption("None recorded.")

            if card.visible_defect_indicators:
                st.markdown("**Visible defect indicators**")
                for item in card.visible_defect_indicators:
                    st.write(f"• {item}")

        with right:
            st.markdown("**AI inferences (interpretations)**")
            if card.ai_inferences:
                for item in card.ai_inferences:
                    st.write(f"• {item}")
            else:
                st.caption("None recorded.")

            st.markdown("**Image limitations**")
            if card.image_limitations:
                for item in card.image_limitations:
                    st.write(f"• {item}")
            else:
                st.caption("None noted.")

        if card.uncertainty_flags:
            st.warning("Uncertainty flags: " + ", ".join(card.uncertainty_flags))
        if card.block_reasons:
            st.warning("Auto-apply safety blocks: " + ", ".join(card.block_reasons))

        st.info(f"**Heuristic Q_eff breakdown:** {card.mapping_rationale}")


def render_human_review_diff(diff: HumanReviewAuditDiff) -> None:
    """Render side-by-side AI proposal vs. human decision audit comparison."""
    with st.container(border=True):
        st.markdown("#### AI Proposal vs. Human Decision Audit")
        st.write(diff.summary_label)
        c1, c2, c3 = st.columns(3)
        c1.metric(
            "AI proposed Q_eff",
            "N/A" if diff.ai_proposed_q_eff is None else f"{diff.ai_proposed_q_eff:.2f}",
        )
        if diff.review_status == "rejected_mismatch_or_invalid":
            human_q_display = "Not approved"
        elif diff.human_effective_q_eff is None:
            human_q_display = "Pending"
        else:
            human_q_display = f"{diff.human_effective_q_eff:.2f}"
        c2.metric(
            "Human effective Q_eff",
            human_q_display,
            delta=None if diff.q_eff_delta is None else f"{diff.q_eff_delta:+.2f}",
        )
        c3.metric(
            "Defect (AI -> Human)",
            f"{diff.ai_defect_severity} -> {diff.human_defect_severity}",
        )
        override_label = (
            "Yes"
            if diff.human_override_used
            else ("No (rejected)" if diff.review_status == "rejected_mismatch_or_invalid" else "No")
        )
        st.caption(
            f"Status: `{diff.review_status}` · "
            f"Reviewer: `{diff.reviewer_id or 'pending'}` · "
            f"Reviewed at (UTC): `{diff.reviewed_at or 'pending'}` · "
            f"Override used: `{override_label}`"
        )
        if diff.review_notes:
            st.write(f"**Reviewer notes:** {diff.review_notes}")
