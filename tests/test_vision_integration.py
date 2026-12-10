"""Tests for Milestone 4 Gemini Vision intake, validation, Q_eff mapping, and persistence."""

from __future__ import annotations

import io
import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone

import pytest
from PIL import Image

from authz_test_utils import create_test_context
from harvestshield.authz import Role
from harvestshield.domain.crop_registry import CropRegistry
from harvestshield.engine import (
    BatchInput,
    CostConfigInput,
    DispatchCandidateInput,
    MarketQuoteInput,
    PriceAdjustmentConfig,
    WeatherSegment,
    run_dispatch_optimization,
)
import harvestshield.integrations.vision.repository as vision_repository
from harvestshield.integrations.vision import (
    EmptyImageError,
    GeminiVisionClient,
    HumanQualityReview,
    ImageIntakeConfig,
    ImageTooLargeError,
    InvalidImageError,
    UnsupportedImageFormatError,
    VisionAuthenticationError,
    VisionConfig,
    VisionQuotaError,
    VisionServiceUnavailableError,
    VisionTimeoutError,
    VisionValidationError,
    apply_human_vision_review,
    build_batch_input_from_assessment,
    build_batch_input_from_stored_batch,
    ensure_batch_eligible_for_dispatch,
    get_batch_vision_audit,
    propose_uncalibrated_q_eff,
    save_batch_with_vision_assessment,
    validate_and_sanitize_image,
)


def _make_jpeg_bytes(
    *,
    width: int = 320,
    height: int = 240,
    with_exif_gps: bool = False,
) -> bytes:
    img = Image.new("RGB", (width, height), color=(210, 45, 35))
    buf = io.BytesIO()
    if with_exif_gps:
        exif = img.getexif()
        # 271 = Make, 34853 = GPSInfo IFD pointer / tag
        exif[271] = "PrivateFarmerPhone"
        exif[272] = "Model-XYZ-Secret"
        img.save(buf, format="JPEG", exif=exif)
    else:
        img.save(buf, format="JPEG")
    return buf.getvalue()


def _valid_raw_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "is_produce_image": True,
        "identified_crop_name": "Tomato",
        "crop_identification_confidence": 0.94,
        "visible_observations": [
            "Uniform red surface coloration across top layer of plastic crate.",
            "Two fruits show minor superficial scuffing.",
        ],
        "ai_inferences": [
            "Surface appearance aligns with firm-ripe harvest condition.",
        ],
        "maturity_indicator": "firm_ripe",
        "maturity_confidence": 0.90,
        "defect_severity": "low",
        "visible_defect_indicators": ["minor surface scuffing"],
        "defect_confidence": 0.88,
        "visual_quality_category": "high_visual_uniformity",
        "overall_confidence": 0.89,
        "image_limitations": ["Only top crate layer visible; lower crates occluded."],
    }
    payload.update(overrides)
    return payload


def test_image_intake_validates_resizes_and_strips_exif() -> None:
    raw = _make_jpeg_bytes(width=1600, height=1200, with_exif_gps=True)
    intake = validate_and_sanitize_image(raw, source_name="/Users/farmer/private/IMG_001.jpg")

    assert intake.exif_stripped is True
    assert intake.raw_image_stored is False
    assert intake.original_format == "JPEG"
    assert intake.original_width == 1600
    assert intake.processed_width == 1024
    assert intake.processed_height == 768
    assert "/Users/farmer" not in intake.image_reference
    assert intake.image_reference.startswith("ephemeral-ref:")
    assert intake.image_reference.endswith("IMG_001.jpg")

    # Windows backslash paths must also strip cleanly on any OS.
    win_intake = validate_and_sanitize_image(
        raw, source_name=r"C:\Users\farmer\Desktop\secret_crate.jpg"
    )
    assert win_intake.image_reference.startswith("ephemeral-ref:")
    assert "Users" not in win_intake.image_reference
    assert "C:" not in win_intake.image_reference
    assert win_intake.image_reference.endswith("secret_crate.jpg")

    with Image.open(io.BytesIO(intake.sanitized_jpeg_bytes)) as clean:
        assert len(clean.getexif()) == 0
        assert b"PrivateFarmerPhone" not in intake.sanitized_jpeg_bytes


def test_image_intake_rejects_empty_unsupported_corrupted_and_oversized() -> None:
    with pytest.raises(EmptyImageError):
        validate_and_sanitize_image(b"")

    with pytest.raises(UnsupportedImageFormatError):
        validate_and_sanitize_image(b"not an image at all")

    gif_buf = io.BytesIO()
    Image.new("RGB", (128, 128), color=(10, 200, 10)).save(gif_buf, format="GIF")
    with pytest.raises(UnsupportedImageFormatError, match="GIF"):
        validate_and_sanitize_image(gif_buf.getvalue())

    valid_jpg = _make_jpeg_bytes(width=200, height=200)
    truncated = valid_jpg[: len(valid_jpg) // 3]
    with pytest.raises(InvalidImageError):
        validate_and_sanitize_image(truncated)

    tiny_jpg = _make_jpeg_bytes(width=32, height=32)
    with pytest.raises(InvalidImageError, match="below minimum"):
        validate_and_sanitize_image(tiny_jpg)

    with pytest.raises(ImageTooLargeError, match="exceeds max allowed"):
        validate_and_sanitize_image(
            valid_jpg,
            config=ImageIntakeConfig(max_file_bytes=50),
        )


def test_valid_structured_vision_assessment_and_q_eff_mapping(
    seeded_conn: sqlite3.Connection,
) -> None:
    tomato = CropRegistry.get_active_entry(seeded_conn, "tomato_firm_ripe")
    intake = validate_and_sanitize_image(_make_jpeg_bytes(), source_name="crate.jpg")
    fixed_time = datetime(2026, 11, 28, 6, 0, tzinfo=timezone.utc)

    client = GeminiVisionClient(
        VisionConfig(api_key="AIza-test-secret-key", model_name="gemini-3.8-flash"),
        backend_caller=lambda model, jpg, prompt, timeout: (
            json.dumps(_valid_raw_payload()),
            "gemini-3.8-flash-001",
        ),
        clock_fn=lambda: fixed_time,
    )

    assessed = client.assess_produce_image(
        image_intake=intake,
        selected_profile=tomato.profile,
        batch_id="batch_v_1",
        assessment_id="assess_001",
    )
    assert assessed.crop_match_status == "matched"
    assert assessed.maturity_validation_status == "supported"
    assert assessed.validated_ripeness_stage == "ripe"
    assert assessed.human_review_required is False
    assert assessed.human_review_recommendation == "HUMAN_VERIFICATION_RECOMMENDED"
    assert assessed.model_name == "gemini-3.8-flash"
    assert assessed.model_version == "gemini-3.8-flash-001"
    assert len(assessed.disclaimers) == 3

    proposal = propose_uncalibrated_q_eff(assessed)
    # high_visual_uniformity (0.95) + low defect (-0.05) + ripe (0.0) = 0.90
    assert proposal.proposed_q_eff == pytest.approx(0.90)
    assert proposal.confidence_used_in_math is False
    assert proposal.is_scientifically_calibrated is False
    assert proposal.calibration_status == "uncalibrated_visual_heuristic"
    assert proposal.auto_apply_blocked is False

    # Confidence does NOT change numeric Q_eff when visual observations/categories match.
    assessed_high_conf = client.assess_produce_image(
        image_intake=intake,
        selected_profile=tomato.profile,
        assessment_id="assess_002",
    )
    assert propose_uncalibrated_q_eff(assessed_high_conf).proposed_q_eff == 0.90


def test_invalid_json_and_missing_fields_rejected(seeded_conn: sqlite3.Connection) -> None:
    tomato = CropRegistry.get_active_entry(seeded_conn, "tomato_firm_ripe")
    intake = validate_and_sanitize_image(_make_jpeg_bytes())

    bad_json_client = GeminiVisionClient(
        VisionConfig(api_key="test-key"),
        backend_caller=lambda m, b, p, t: ("{not valid json", None),
    )
    with pytest.raises(VisionValidationError, match="schema validation"):
        bad_json_client.assess_produce_image(image_intake=intake, selected_profile=tomato.profile)

    incomplete_payload = _valid_raw_payload()
    del incomplete_payload["maturity_indicator"]
    missing_field_client = GeminiVisionClient(
        VisionConfig(api_key="test-key"),
        backend_caller=lambda m, b, p, t: (json.dumps(incomplete_payload), None),
    )
    with pytest.raises(VisionValidationError, match="schema validation"):
        missing_field_client.assess_produce_image(
            image_intake=intake, selected_profile=tomato.profile
        )


def test_crop_mismatch_unsupported_maturity_and_low_confidence_block_auto_apply(
    seeded_conn: sqlite3.Connection,
) -> None:
    tomato_ripe = CropRegistry.get_active_entry(seeded_conn, "tomato_firm_ripe")
    tomato_green = CropRegistry.get_active_entry(seeded_conn, "tomato_mature_green")
    intake = validate_and_sanitize_image(_make_jpeg_bytes())

    # 1) Crop mismatch (Mango identified when Tomato selected).
    mismatch_client = GeminiVisionClient(
        VisionConfig(api_key="test-key"),
        backend_caller=lambda m, b, p, t: (
            json.dumps(_valid_raw_payload(identified_crop_name="Mango")),
            None,
        ),
    )
    mismatch_res = mismatch_client.assess_produce_image(
        image_intake=intake, selected_profile=tomato_ripe.profile
    )
    assert mismatch_res.crop_match_status == "mismatch"
    assert "CROP_MISMATCH_DETECTED" in mismatch_res.uncertainty_flags
    assert mismatch_res.human_review_required is True
    assert mismatch_res.human_review_recommendation == "MANDATORY_HUMAN_REVIEW"
    mismatch_prop = propose_uncalibrated_q_eff(mismatch_res)
    assert mismatch_prop.proposed_q_eff is None
    assert mismatch_prop.auto_apply_blocked is True

    # 2) Unsupported maturity label.
    unsupported_client = GeminiVisionClient(
        VisionConfig(api_key="test-key"),
        backend_caller=lambda m, b, p, t: (
            json.dumps(_valid_raw_payload(maturity_indicator="export_super_grade_xyz")),
            None,
        ),
    )
    unsup_res = unsupported_client.assess_produce_image(
        image_intake=intake, selected_profile=tomato_ripe.profile
    )
    assert unsup_res.maturity_validation_status == "unsupported_label"
    assert unsup_res.validated_ripeness_stage == "unknown"
    assert "UNSUPPORTED_MATURITY_LABEL" in unsup_res.uncertainty_flags
    assert unsup_res.human_review_required is True

    # 3) Maturity stage conflict (firm_ripe detected when Mature Green selected).
    conflict_res = GeminiVisionClient(
        VisionConfig(api_key="test-key"),
        backend_caller=lambda m, b, p, t: (
            json.dumps(_valid_raw_payload(maturity_indicator="firm_ripe")),
            None,
        ),
    ).assess_produce_image(image_intake=intake, selected_profile=tomato_green.profile)
    assert conflict_res.maturity_validation_status == "stage_conflict_with_selected_crop"
    assert "MATURITY_STAGE_CONFLICT_WITH_SELECTED_CROP" in conflict_res.uncertainty_flags
    assert conflict_res.human_review_required is True

    # 4) Low overall confidence forces mandatory human review & blocks auto-apply to BatchInput.
    low_conf_res = GeminiVisionClient(
        VisionConfig(api_key="test-key", low_confidence_threshold=0.65),
        backend_caller=lambda m, b, p, t: (
            json.dumps(_valid_raw_payload(overall_confidence=0.42)),
            None,
        ),
    ).assess_produce_image(image_intake=intake, selected_profile=tomato_ripe.profile)
    assert "LOW_OVERALL_CONFIDENCE" in low_conf_res.uncertainty_flags
    assert low_conf_res.human_review_required is True
    low_prop = propose_uncalibrated_q_eff(low_conf_res)
    assert low_prop.proposed_q_eff == pytest.approx(0.90)  # confidence NOT multiplied into math
    assert low_prop.auto_apply_blocked is True

    with pytest.raises(ValueError, match="Mandatory human review is required"):
        build_batch_input_from_assessment(
            batch_id="b_blocked",
            initial_weight_kg=500.0,
            origin_lat=18.15,
            origin_lon=74.58,
            assessment=low_conf_res,
            proposal=low_prop,
            human_review=None,
        )

    # 5) Prohibited claim detection across image_limitations and expanded phrases.
    prohibited_res = GeminiVisionClient(
        VisionConfig(api_key="test-key"),
        backend_caller=lambda m, b, p, t: (
            json.dumps(
                _valid_raw_payload(
                    visible_observations=[
                        "Uniform red skin, safe for consumption and free of chemical residue."
                    ],
                    image_limitations=[
                        "Top layer only; shelf life is 7 days under shade."
                    ],
                )
            ),
            None,
        ),
    ).assess_produce_image(image_intake=intake, selected_profile=tomato_ripe.profile)
    assert "PROHIBITED_CLAIM_DETECTED" in prohibited_res.uncertainty_flags
    assert "food_safety_certification" in prohibited_res.prohibited_claims_flagged
    assert "chemical_contamination_claim" in prohibited_res.prohibited_claims_flagged
    assert "exact_shelf_life_claim" in prohibited_res.prohibited_claims_flagged
    assert len(prohibited_res.quarantined_prohibited_statements) == 2
    assert "QUARANTINED PROHIBITED CLAIM" in prohibited_res.raw_assessment.visible_observations[0]
    assert "QUARANTINED PROHIBITED CLAIM" in prohibited_res.raw_assessment.image_limitations[0]
    assert "safe for consumption" not in prohibited_res.raw_assessment.visible_observations[0]
    assert "shelf life is 7 days" not in prohibited_res.raw_assessment.image_limitations[0]
    assert prohibited_res.human_review_required is True


def test_gemini_timeout_auth_quota_errors_and_api_key_masking(
    seeded_conn: sqlite3.Connection,
) -> None:
    tomato = CropRegistry.get_active_entry(seeded_conn, "tomato_firm_ripe")
    intake = validate_and_sanitize_image(_make_jpeg_bytes())
    secret_key = "AIza-super-secret-do-not-leak"

    cfg = VisionConfig(api_key=secret_key, max_retries=1, backoff_seconds=0.0)
    assert cfg.timeout_seconds == 60.0
    assert VisionConfig().backoff_seconds == 2.0
    assert secret_key not in repr(cfg)

    # Missing API key fails immediately without caller.
    no_key_client = GeminiVisionClient(VisionConfig(api_key=None))
    with pytest.raises(VisionAuthenticationError, match="not configured"):
        no_key_client.assess_produce_image(image_intake=intake, selected_profile=tomato.profile)

    # Timeout retries then raises VisionTimeoutError.
    attempts = {"n": 0}

    def _timeout_caller(m: str, b: bytes, p: str, t: float) -> tuple[str, str | None]:
        attempts["n"] += 1
        raise TimeoutError("deadline exceeded")

    with pytest.raises(VisionTimeoutError, match="timed out"):
        GeminiVisionClient(
            cfg, backend_caller=_timeout_caller, sleep_fn=lambda _: None
        ).assess_produce_image(image_intake=intake, selected_profile=tomato.profile)
    assert attempts["n"] == 2

    # Quota 429 fails immediately (no retry) and redacts the API key.
    quota_attempts = {"n": 0}

    def _quota_caller(m: str, b: bytes, p: str, t: float) -> tuple[str, str | None]:
        quota_attempts["n"] += 1
        raise RuntimeError(f"429 RESOURCE_EXHAUSTED for key {secret_key}")

    with pytest.raises(VisionQuotaError) as quota_exc:
        GeminiVisionClient(
            cfg, backend_caller=_quota_caller, sleep_fn=lambda _: None
        ).assess_produce_image(image_intake=intake, selected_profile=tomato.profile)
    assert quota_attempts["n"] == 1
    assert secret_key not in str(quota_exc.value)
    assert "[REDACTED]" in str(quota_exc.value)

    # Authentication error redacts key and raises VisionAuthenticationError.
    def _auth_caller(m: str, b: bytes, p: str, t: float) -> tuple[str, str | None]:
        raise RuntimeError(f"API_KEY_INVALID: {secret_key}")

    with pytest.raises(VisionAuthenticationError) as auth_exc:
        GeminiVisionClient(
            cfg, backend_caller=_auth_caller, sleep_fn=lambda _: None
        ).assess_produce_image(image_intake=intake, selected_profile=tomato.profile)
    assert secret_key not in str(auth_exc.value)



def test_gemini_503_uses_supported_fallback_model(
    seeded_conn: sqlite3.Connection,
) -> None:
    tomato = CropRegistry.get_active_entry(seeded_conn, "tomato_firm_ripe")
    intake = validate_and_sanitize_image(_make_jpeg_bytes())
    calls: list[str] = []
    client = GeminiVisionClient(VisionConfig(api_key="test-key"))

    def _fake_sdk_call(*, model_name: str, jpeg_bytes: bytes, user_prompt: str, timeout_seconds: float):
        calls.append(model_name)
        if model_name == "gemini-3.8-flash":
            from google.genai import errors as genai_errors
            raise genai_errors.APIError(503, {"message": "model overloaded"})
        return json.dumps(_valid_raw_payload()), model_name

    client._call_google_genai_sdk = _fake_sdk_call  # type: ignore[method-assign]
    result = client.assess_produce_image(
        image_intake=intake,
        selected_profile=tomato.profile,
        batch_id="fallback_batch",
    )

    assert calls == ["gemini-3.8-flash", "gemini-3.6-flash"]
    assert result.model_name == "gemini-3.6-flash"
    assert result.model_version == "gemini-3.6-flash"


def test_gemini_fallback_deadline_is_reported_as_timeout(
    seeded_conn: sqlite3.Connection,
) -> None:
    tomato = CropRegistry.get_active_entry(seeded_conn, "tomato_firm_ripe")
    intake = validate_and_sanitize_image(_make_jpeg_bytes())
    client = GeminiVisionClient(VisionConfig(api_key="test-key"))

    def _fake_sdk_call(*, model_name: str, jpeg_bytes: bytes, user_prompt: str, timeout_seconds: float):
        from google.genai import errors as genai_errors
        if model_name == "gemini-3.8-flash":
            raise genai_errors.APIError(503, {"message": "model overloaded"})
        raise genai_errors.APIError(504, {"message": "DEADLINE_EXCEEDED"})

    client._call_google_genai_sdk = _fake_sdk_call  # type: ignore[method-assign]
    with pytest.raises(VisionTimeoutError, match="fallback model request timed out"):
        client.assess_produce_image(
            image_intake=intake,
            selected_profile=tomato.profile,
            batch_id="fallback_timeout_batch",
        )


def test_gemini_503_service_unavailable_fails_fast_without_retry(
    seeded_conn: sqlite3.Connection,
) -> None:
    tomato = CropRegistry.get_active_entry(seeded_conn, "tomato_firm_ripe")
    intake = validate_and_sanitize_image(_make_jpeg_bytes())
    attempts = {"n": 0}
    secret_key = "AIza-test-secret-do-not-leak"

    def _overloaded_caller(m: str, b: bytes, p: str, t: float) -> tuple[str, str | None]:
        attempts["n"] += 1
        raise RuntimeError(
            f"503 UNAVAILABLE: model high demand; key={secret_key}"
        )

    client = GeminiVisionClient(
        VisionConfig(api_key=secret_key, max_retries=2, backoff_seconds=0.0),
        backend_caller=_overloaded_caller,
        sleep_fn=lambda _: None,
    )
    with pytest.raises(VisionServiceUnavailableError, match="temporarily overloaded") as exc_info:
        client.assess_produce_image(
            image_intake=intake,
            selected_profile=tomato.profile,
        )

    assert attempts["n"] == 1
    assert secret_key not in str(exc_info.value)

def test_manual_override_sqlite_persistence_and_milestone2_bridge(
    seeded_conn: sqlite3.Connection,
) -> None:
    assessor = create_test_context(seeded_conn, username="vision_operator", role=Role.OPERATOR)
    reviewer = create_test_context(seeded_conn, username="vision_reviewer", role=Role.HUMAN_REVIEWER)
    tomato = CropRegistry.get_active_entry(seeded_conn, "tomato_firm_ripe")
    intake = validate_and_sanitize_image(_make_jpeg_bytes(), source_name="lot42.jpg")
    fixed_time = datetime(2026, 11, 28, 6, 0, tzinfo=timezone.utc)

    client = GeminiVisionClient(
        VisionConfig(api_key="test-key"),
        backend_caller=lambda m, b, p, t: (
            json.dumps(_valid_raw_payload(overall_confidence=0.55)),
            "gemini-3.8-flash-001",
        ),
        clock_fn=lambda: fixed_time,
    )
    assessed = client.assess_produce_image(
        image_intake=intake,
        selected_profile=tomato.profile,
        batch_id="batch_vision_42",
        assessment_id="assess_42",
    )
    proposal = propose_uncalibrated_q_eff(assessed)
    assert proposal.auto_apply_blocked is True

    # Persist initially as pending_review, then apply manual human override.
    save_batch_with_vision_assessment(
        seeded_conn,
        actor=assessor,
        batch_id="batch_vision_42",
        batch_label="Lot 42 Crate",
        harvest_timestamp="2026-11-28T05:30:00Z",
        initial_weight_kg=800.0,
        origin_label="Baramati",
        origin_lat=18.15,
        origin_lon=74.58,
        assessment=assessed,
        proposal=proposal,
    )
    assert seeded_conn.execute(
        "SELECT organization_id FROM harvest_batches WHERE batch_id = ?",
        ("batch_vision_42",),
    ).fetchone()["organization_id"] == assessor.organization_id

    review = HumanQualityReview(
        reviewer_id="fpo_inspector_02",
        decision="manual_override",
        effective_quality_factor=0.78,
        defect_severity="moderate",
        notes="Lower crate layer showed moderate bruising after manual crate dump.",
        reviewed_at="2026-11-28T06:15:00Z",
    )
    apply_human_vision_review(
        seeded_conn, actor=reviewer, batch_id="batch_vision_42", review=review
    )

    audit = get_batch_vision_audit(seeded_conn, "batch_vision_42", actor=reviewer)
    assert audit["ai_assessment_id"] == "assess_42"
    assert audit["ai_identified_crop"] == "Tomato"
    assert audit["ai_model_name"] == "gemini-3.8-flash"
    assert audit["ai_model_version"] == "gemini-3.8-flash-001"
    assert audit["human_review_status"] == "manually_overridden"
    assert audit["human_reviewer_id"] == "vision_reviewer"
    assert audit["human_override_used"] == 1
    assert audit["effective_quality_factor"] == pytest.approx(0.78)
    assert audit["ai_defect_severity"] == "moderate"
    assert "LOW_OVERALL_CONFIDENCE" in audit["ai_uncertainty_flags"]
    assert audit["image_reference"] == intake.image_reference
    assert "test-key" not in str(audit)

    # Bridge into Milestone 2 BatchInput and run deterministic optimization.
    batch_input, bridge_audit = build_batch_input_from_assessment(
        batch_id="batch_vision_42",
        initial_weight_kg=800.0,
        origin_lat=18.15,
        origin_lon=74.58,
        assessment=assessed,
        proposal=proposal,
        human_review=review,
    )
    assert batch_input.effective_quality_factor == pytest.approx(0.78)
    assert batch_input.defect_severity == "moderate"
    assert bridge_audit["q_eff_source"] == "human_review:manual_override"
    assert bridge_audit["is_scientifically_calibrated"] is False

    run_res = run_dispatch_optimization(
        actor=assessor,
        conn=seeded_conn,
        batch=batch_input,
        profile=tomato.profile,
        params=tomato.parameters,
        crop_param_id=tomato.param_id,
        candidates=[
            DispatchCandidateInput(
                strategy_type="direct_dispatch",
                market=MarketQuoteInput(
                    market_id="mkt_pune",
                    market_name="Pune APMC",
                    latitude=18.52,
                    longitude=73.85,
                    modal_price_inr_per_kg=25.0,
                    min_price_inr_per_kg=16.0,
                    base_price_source="observed_agmarknet",
                    price_observed_at="2026-11-28",
                    commission_pct=4.0,
                    cess_pct=1.0,
                ),
                ambient_segments=[
                    WeatherSegment(duration_hours=2.5, air_temp_c=30.0, relative_humidity_pct=55.0)
                ],
            )
        ],
        cost_config=CostConfigInput(
            pack_cost_per_kg=1.0,
            precool_cost_per_kg=1.2,
            loading_cost_per_kg=0.3,
            unloading_cost_per_kg=0.3,
            hub_transfer_cost_per_kg=0.3,
            transport_base_inr=500.0,
            transport_rate_per_km=18.0,
        ),
        price_adj=PriceAdjustmentConfig(tier2_multiplier=0.90, tier3_multiplier=0.70, is_calibrated=False),
        evaluation_time=fixed_time,
    )
    assert len(run_res.ranked_feasible_options) == 1
    assert run_res.ranked_feasible_options[0].costs.net_return_inr > 0.0

    # Rejected human review cannot be converted into BatchInput.
    rejected_review = HumanQualityReview(
        reviewer_id="fpo_inspector_02",
        decision="reject_mismatch_or_invalid",
        effective_quality_factor=0.30,
        defect_severity="severe",
        notes="Photo showed empty crates.",
        reviewed_at="2026-11-28T06:20:00Z",
    )
    with pytest.raises(ValueError, match="rejected by human review"):
        build_batch_input_from_assessment(
            batch_id="batch_vision_42",
            initial_weight_kg=800.0,
            origin_lat=18.15,
            origin_lon=74.58,
            assessment=assessed,
            proposal=proposal,
            human_review=rejected_review,
        )


def test_accept_unmodified_bypass_prevented_and_exact_match_allowed(
    seeded_conn: sqlite3.Connection,
) -> None:
    assessor = create_test_context(seeded_conn, username="vision_operator", role=Role.OPERATOR)
    reviewer = create_test_context(seeded_conn, username="vision_reviewer", role=Role.HUMAN_REVIEWER)
    tomato = CropRegistry.get_active_entry(seeded_conn, "tomato_firm_ripe")
    intake = validate_and_sanitize_image(_make_jpeg_bytes(), source_name="ok_crate.jpg")
    fixed_time = datetime(2026, 11, 28, 6, 0, tzinfo=timezone.utc)

    # Clean, matched, high-confidence assessment (proposed_q_eff = 0.90, defect = low).
    assessed_ok = GeminiVisionClient(
        VisionConfig(api_key="test-key"),
        backend_caller=lambda m, b, p, t: (json.dumps(_valid_raw_payload()), "gemini-3.8-flash-001"),
        clock_fn=lambda: fixed_time,
    ).assess_produce_image(
        image_intake=intake, selected_profile=tomato.profile, batch_id="b_acc", assessment_id="a_acc"
    )
    prop_ok = propose_uncalibrated_q_eff(assessed_ok)
    assert prop_ok.proposed_q_eff == pytest.approx(0.90)

    # Attempted accept_unmodified with altered Q_eff must fail!
    sneaky_q = HumanQualityReview(
        reviewer_id="operator_1",
        decision="accept_unmodified",
        effective_quality_factor=0.99,
        defect_severity="low",
        notes="Attempting to sneak higher Q_eff as unmodified.",
        reviewed_at="2026-11-28T06:10:00Z",
    )
    with pytest.raises(ValueError, match="manual_override"):
        build_batch_input_from_assessment(
            batch_id="b_acc",
            initial_weight_kg=500.0,
            origin_lat=18.15,
            origin_lon=74.58,
            assessment=assessed_ok,
            proposal=prop_ok,
            human_review=sneaky_q,
        )

    # Attempted accept_unmodified with altered defect_severity must fail!
    sneaky_def = HumanQualityReview(
        reviewer_id="operator_1",
        decision="accept_unmodified",
        effective_quality_factor=0.90,
        defect_severity="none",
        notes="Attempting to alter defect severity silently.",
        reviewed_at="2026-11-28T06:10:00Z",
    )
    with pytest.raises(ValueError, match="manual_override"):
        build_batch_input_from_assessment(
            batch_id="b_acc",
            initial_weight_kg=500.0,
            origin_lat=18.15,
            origin_lon=74.58,
            assessment=assessed_ok,
            proposal=prop_ok,
            human_review=sneaky_def,
        )

    # Mismatched crop cannot be accepted as accept_unmodified!
    assessed_mismatch = GeminiVisionClient(
        VisionConfig(api_key="test-key"),
        backend_caller=lambda m, b, p, t: (
            json.dumps(_valid_raw_payload(identified_crop_name="Mango")),
            None,
        ),
        clock_fn=lambda: fixed_time,
    ).assess_produce_image(
        image_intake=intake, selected_profile=tomato.profile, batch_id="b_mis", assessment_id="a_mis"
    )
    prop_mismatch = propose_uncalibrated_q_eff(assessed_mismatch)
    with pytest.raises(ValueError, match="crop_match_status"):
        build_batch_input_from_assessment(
            batch_id="b_mis",
            initial_weight_kg=500.0,
            origin_lat=18.15,
            origin_lon=74.58,
            assessment=assessed_mismatch,
            proposal=prop_mismatch,
            human_review=HumanQualityReview(
                reviewer_id="operator_1",
                decision="accept_unmodified",
                effective_quality_factor=0.90,
                defect_severity="low",
                notes="Trying to accept mismatched crop.",
                reviewed_at="2026-11-28T06:10:00Z",
            ),
        )

    # Exact accept_unmodified succeeds cleanly and records accepted_unmodified with override_used=0.
    exact_accept = HumanQualityReview(
        reviewer_id="operator_1",
        decision="accept_unmodified",
        effective_quality_factor=0.90,
        defect_severity="low",
        notes="Confirmed top crate matches surface visual assessment.",
        reviewed_at="2026-11-28T06:10:00Z",
    )
    save_batch_with_vision_assessment(
        seeded_conn,
        actor=assessor,
        batch_id="b_acc",
        batch_label="Accepted Lot",
        harvest_timestamp="2026-11-28T05:30:00Z",
        initial_weight_kg=500.0,
        origin_label="Baramati",
        origin_lat=18.15,
        origin_lon=74.58,
        assessment=assessed_ok,
        proposal=prop_ok,
    )
    # DB-level apply_human_vision_review also rejects sneaky Q_eff under accept_unmodified.
    with pytest.raises(ValueError, match="manual_override"):
        apply_human_vision_review(
            seeded_conn, actor=reviewer, batch_id="b_acc", review=sneaky_q
        )

    apply_human_vision_review(
        seeded_conn, actor=reviewer, batch_id="b_acc", review=exact_accept
    )
    audit = get_batch_vision_audit(seeded_conn, "b_acc", actor=reviewer)
    assert audit["human_review_status"] == "accepted_unmodified"
    assert audit["human_override_used"] == 0
    assert audit["is_eligible_for_dispatch"] is True
    assert audit["raw_image_stored"] is False


def test_rejected_review_cannot_overwrite_quality_or_enter_dispatch(
    seeded_conn: sqlite3.Connection,
) -> None:
    assessor = create_test_context(seeded_conn, username="vision_operator", role=Role.OPERATOR)
    reviewer = create_test_context(seeded_conn, username="vision_reviewer", role=Role.HUMAN_REVIEWER)
    tomato = CropRegistry.get_active_entry(seeded_conn, "tomato_firm_ripe")
    intake = validate_and_sanitize_image(_make_jpeg_bytes())
    fixed_time = datetime(2026, 11, 28, 6, 0, tzinfo=timezone.utc)

    assessed = GeminiVisionClient(
        VisionConfig(api_key="test-key"),
        backend_caller=lambda m, b, p, t: (json.dumps(_valid_raw_payload()), None),
        clock_fn=lambda: fixed_time,
    ).assess_produce_image(
        image_intake=intake, selected_profile=tomato.profile, batch_id="b_rej", assessment_id="a_rej"
    )
    proposal = propose_uncalibrated_q_eff(assessed)

    save_batch_with_vision_assessment(
        seeded_conn,
        actor=assessor,
        batch_id="b_rej",
        batch_label="Rejected Lot",
        harvest_timestamp="2026-11-28T05:30:00Z",
        initial_weight_kg=600.0,
        origin_label="Baramati",
        origin_lat=18.15,
        origin_lon=74.58,
        assessment=assessed,
        proposal=proposal,
    )

    reject_review = HumanQualityReview(
        reviewer_id="fpo_inspector_09",
        decision="reject_mismatch_or_invalid",
        effective_quality_factor=0.35,
        defect_severity="severe",
        notes="Photo was taken from neighboring rotten cull bin, not this lot.",
        reviewed_at="2026-11-28T06:25:00Z",
    )
    apply_human_vision_review(
        seeded_conn, actor=reviewer, batch_id="b_rej", review=reject_review
    )

    audit = get_batch_vision_audit(seeded_conn, "b_rej", actor=reviewer)
    assert audit["human_review_status"] == "rejected_mismatch_or_invalid"
    assert audit["human_reviewer_id"] == "vision_reviewer"
    # Rejection must NOT overwrite stored effective_quality_factor or defect_severity with rejected inputs.
    assert audit["effective_quality_factor"] == pytest.approx(0.90)
    assert audit["ai_defect_severity"] == "low"
    assert audit["is_eligible_for_dispatch"] is False
    assert audit["dispatch_ineligible_reason"] == "REJECTED_VISION_ASSESSMENT"

    with pytest.raises(ValueError, match="not eligible for dispatch"):
        ensure_batch_eligible_for_dispatch(seeded_conn, "b_rej", actor=reviewer)
    with pytest.raises(ValueError, match="not eligible for dispatch"):
        build_batch_input_from_stored_batch(seeded_conn, "b_rej", actor=reviewer)

    # Even manual BatchInput construction with rejected review status is blocked by Milestone 2 guard.
    with pytest.raises(ValueError, match="rejected_mismatch_or_invalid"):
        BatchInput(
            batch_id="b_rej",
            crop_id="tomato_firm_ripe",
            initial_weight_kg=600.0,
            origin_lat=18.15,
            origin_lon=74.58,
            effective_quality_factor=0.90,
            defect_severity="low",
            source_review_status="rejected_mismatch_or_invalid",
        )

    # Also verify direct optimizer guard if constructed bypassing Pydantic validator.
    bypassed_batch = BatchInput.model_construct(
        batch_id="b_rej",
        crop_id="tomato_firm_ripe",
        initial_weight_kg=600.0,
        origin_lat=18.15,
        origin_lon=74.58,
        effective_quality_factor=0.90,
        defect_severity="low",
        source_review_status="rejected_mismatch_or_invalid",
    )
    with pytest.raises(ValueError, match="rejected vision review"):
        run_dispatch_optimization(
            actor=assessor,
            conn=seeded_conn,
            batch=bypassed_batch,
            profile=tomato.profile,
            params=tomato.parameters,
            crop_param_id=tomato.param_id,
            candidates=[
                DispatchCandidateInput(
                    strategy_type="direct_dispatch",
                    market=MarketQuoteInput(
                        market_id="mkt_1",
                        market_name="Pune APMC",
                        latitude=18.52,
                        longitude=73.85,
                        modal_price_inr_per_kg=25.0,
                        base_price_source="observed_agmarknet",
                        price_observed_at="2026-11-28",
                        commission_pct=4.0,
                        cess_pct=1.0,
                    ),
                    ambient_segments=[
                        WeatherSegment(duration_hours=2.0, air_temp_c=30.0, relative_humidity_pct=55.0)
                    ],
                )
            ],
            cost_config=CostConfigInput(
                pack_cost_per_kg=1.0,
                precool_cost_per_kg=1.2,
                loading_cost_per_kg=0.3,
                unloading_cost_per_kg=0.3,
                hub_transfer_cost_per_kg=0.3,
                transport_base_inr=500.0,
                transport_rate_per_km=18.0,
            ),
            price_adj=PriceAdjustmentConfig(),
        )


def test_legacy_inline_review_rejects_batch_creator_as_reviewer(
    seeded_conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    creator = create_test_context(
        seeded_conn, username="inline_review_creator", role=Role.OPERATOR
    )
    # Model an authorized reviewer context for the same user so this test reaches
    # the backend separation-of-duties check rather than failing at RBAC first.
    reviewer = replace(creator, role=Role.HUMAN_REVIEWER)
    monkeypatch.setattr(
        vision_repository,
        "require_organization_scope",
        lambda actor, permission, conn: reviewer,
    )

    tomato = CropRegistry.get_active_entry(seeded_conn, "tomato_firm_ripe")
    intake = validate_and_sanitize_image(_make_jpeg_bytes())
    assessed = GeminiVisionClient(
        VisionConfig(api_key="test-key"),
        backend_caller=lambda m, b, p, t: (
            json.dumps(_valid_raw_payload()),
            "gemini-3.8-flash-001",
        ),
    ).assess_produce_image(
        image_intake=intake,
        selected_profile=tomato.profile,
        batch_id="inline_creator_review_batch",
        assessment_id="inline_creator_review_assessment",
    )
    proposal = propose_uncalibrated_q_eff(assessed)
    review = HumanQualityReview(
        reviewer_id=creator.username,
        decision="accept_unmodified",
        effective_quality_factor=proposal.proposed_q_eff,
        defect_severity="low",
        notes="Creator must not approve their own batch.",
        reviewed_at="2026-12-10T12:00:00Z",
    )

    with pytest.raises(PermissionError, match="batch creator cannot review"):
        save_batch_with_vision_assessment(
            seeded_conn,
            actor=creator,
            review_actor=reviewer,
            batch_id="inline_creator_review_batch",
            batch_label="Creator Review Test",
            harvest_timestamp="2026-12-10T11:00:00Z",
            initial_weight_kg=100.0,
            origin_label="Kolar",
            origin_lat=13.1367,
            origin_lon=78.1292,
            assessment=assessed,
            proposal=proposal,
            human_review=review,
        )

    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM harvest_batches WHERE batch_id = ?",
        ("inline_creator_review_batch",),
    ).fetchone()[0] == 0
    assert seeded_conn.execute(
        """
        SELECT COUNT(*) FROM auth_events
        WHERE event_type = 'authorization_denied' AND user_id = ?
        """,
        (creator.user_id,),
    ).fetchone()[0] == 1
