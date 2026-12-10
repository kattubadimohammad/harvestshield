"""Batch-linked Gemini Vision quality assessment workflow."""

from __future__ import annotations

import os

import streamlit as st

from harvestshield.domain.crop_registry import CropRegistry
from harvestshield.integrations.vision.exceptions import (
    VisionError,
    VisionQuotaError,
    VisionServiceUnavailableError,
    VisionTimeoutError,
)
from harvestshield.integrations.vision.gemini_client import GeminiVisionClient, VisionConfig
from harvestshield.integrations.vision.image_intake import validate_and_sanitize_image
from harvestshield.ui.auth_gate import (
    require_active_organization_context,
    require_authenticated_session,
    resolve_ui_authorization_context,
)
from harvestshield.ui.db_session import load_ui_config, ui_db_session
from harvestshield.ui.explainability import build_explainable_quality_card
from harvestshield.ui.quality_card_view import render_explainable_quality_card
from harvestshield.ui.workflow_stepper import render_workflow_stepper
from harvestshield.ui.vision import (
    assess_and_persist_vision_for_batch,
    list_batches_pending_vision,
)

st.title("Quality Assessment")
config = load_ui_config()
session = require_authenticated_session(config)
require_active_organization_context(session, config)
render_workflow_stepper("quality")
st.write("Upload a produce image and assess visible surface characteristics for a registered batch.")

st.warning(
    "AI observations are not food-safety certification, an official grade, "
    "a chemical-contamination test, or an exact shelf-life prediction. "
    "Human review is required before quality can inform dispatch."
)

api_key = config.gemini_api_key
if not api_key:
    try:
        api_key = str(st.secrets.get("GEMINI_API_KEY", "")).strip() or None
    except Exception:
        api_key = None

try:
    with ui_db_session(config) as conn:
        CropRegistry.seed_defaults(conn)
        actor = resolve_ui_authorization_context(conn, session)
        batches = list_batches_pending_vision(conn, actor=actor)
except Exception:
    st.error("The batch registry is temporarily unavailable. Please try again.")
    batches = []

if not batches:
    st.info("No registered batches are waiting for a first image assessment.")
    st.caption("Register a batch first. Existing AI-assessed batches are not reassessed from this page.")
    st.stop()

batch_labels = {
    f"{row['batch_label']} · {row['crop_id']} · {row['batch_id'][:8]}": row
    for row in batches
}
selected_label = st.selectbox("Select registered batch", list(batch_labels))
selected_batch = batch_labels[selected_label]
st.caption(
    f"Harvest: {selected_batch['harvest_timestamp']} · "
    f"Quantity: {selected_batch['initial_weight_kg']:.2f} kg · "
    f"Origin: {selected_batch['origin_label']}"
)

uploaded = st.file_uploader(
    "Upload produce image",
    type=["jpg", "jpeg", "png", "webp", "avif"],
    help="Maximum 5 MB. JPEG, PNG, WEBP and AVIF are supported. The image is sanitized and resized before analysis; the original image is not stored.",
    max_upload_size=5,
)

if uploaded is not None:
    st.image(uploaded, caption="Selected image preview", width="stretch")

if st.button("Assess visible quality", type="primary", disabled=uploaded is None):
    if not api_key:
        st.error(
            "Gemini API key is not configured. Add GEMINI_API_KEY to your local environment "
            "or Streamlit secrets, then restart the app."
        )
        st.stop()

    try:
        image_result = validate_and_sanitize_image(
            uploaded.getvalue(),
            source_name=uploaded.name,
        )
        with ui_db_session(config) as assessment_conn:
            crop_entry = CropRegistry.get_active_entry(
                assessment_conn, str(selected_batch["crop_id"])
            )

        default_vision_cfg = VisionConfig()
        resolved_model = (
            getattr(config, "gemini_model_name", None)
            or os.environ.get("HARVESTSHIELD_GEMINI_MODEL", "").strip()
            or default_vision_cfg.model_name
        )
        resolved_fallbacks = getattr(config, "gemini_fallback_models", None)
        if resolved_fallbacks is None:
            resolved_fallbacks = default_vision_cfg.fallback_models
        client = GeminiVisionClient(
            VisionConfig(
                api_key=api_key,
                model_name=resolved_model,
                fallback_models=resolved_fallbacks,
                low_confidence_threshold=getattr(
                    config, "ai_low_confidence_threshold", default_vision_cfg.low_confidence_threshold
                ),
            )
        )
        with ui_db_session(config) as save_conn:
            actor = resolve_ui_authorization_context(save_conn, session)
            assessment, proposal = assess_and_persist_vision_for_batch(
                save_conn,
                actor=actor,
                batch_id=str(selected_batch["batch_id"]),
                image_intake=image_result,
                selected_profile=crop_entry.profile,
                client=client,
            )

        st.success("Image assessment saved. Human review is pending.")
        card = build_explainable_quality_card(
            {
                "assessment": assessment.model_dump(mode="json"),
                "q_eff_proposal": proposal.model_dump(mode="json"),
            },
            low_confidence_threshold=config.ai_low_confidence_threshold,
        )
        render_explainable_quality_card(card)
        st.caption(
            f"Assessment ID: {assessment.assessment_id} · "
            f"Image SHA-256: {assessment.image_sha256[:16]}… · "
            "Raw image stored: No"
        )
        for disclaimer in assessment.disclaimers:
            st.caption(disclaimer)

    except VisionServiceUnavailableError as exc:
        st.error("Gemini is temporarily busy (HTTP 503). No AI assessment was saved.")
        st.warning("Please wait 10–15 minutes, then retry once. Repeated clicks while the model is overloaded are unlikely to help.")
        st.caption(str(exc))
    except VisionQuotaError as exc:
        st.error("Gemini quota or rate limit reached. No assessment was saved.")
        st.warning(
            "Please wait until the quota reset shown in the provider error, then retry once. "
            "Repeated retries will not restore quota."
        )
        st.caption(str(exc))
    except VisionTimeoutError as exc:
        st.error("Gemini took too long to respond. No AI assessment was saved.")
        st.warning(
            "Wait a few minutes before trying again. If this continues, check the Gemini API "
            "model availability and request limits."
        )
        st.caption(str(exc))
    except PermissionError as exc:
        st.error(str(exc))
    except (ValueError, VisionError) as exc:
        st.error(f"Assessment could not be completed: {exc}")
    except Exception:
        st.error(
            "Assessment could not be completed or saved. Check the local app logs; "
            "no quality approval has been applied."
        )

st.caption(
    "Only a successfully saved AI assessment can enter human review. Any quality-factor "
    "proposal is an uncalibrated heuristic, not a measured or scientifically calibrated quality score."
)
