"""Crop-specific validation of Gemini Vision outputs against the Milestone 1 registry."""

from __future__ import annotations

import re
from datetime import datetime, timezone

from harvestshield.domain.provenance import CropProfileInput
from harvestshield.integrations.vision.models import (
    CropMatchStatus,
    GeminiVisionRawAssessment,
    MaturityValidationStatus,
    RipenessStage,
    ValidatedVisionAssessment,
    VISION_DISCLAIMERS,
)

QUARANTINE_PLACEHOLDER = "[QUARANTINED PROHIBITED CLAIM — NOT A VERIFIED OBSERVATION]"

# Explicit canonical maturity vocabularies mapped to harvest_batches.ai_ripeness_stage.
_CROP_MATURITY_MAPS: dict[str, dict[str, RipenessStage]] = {
    "tomato_mature_green": {
        "mature_green": "unripe",
        "green": "unripe",
        "breaker": "unripe",
        "unripe": "unripe",
        "unknown": "unknown",
    },
    "tomato_firm_ripe": {
        "firm_ripe": "ripe",
        "light_red": "ripe",
        "red_ripe": "ripe",
        "ripe": "ripe",
        "optimal": "optimal",
        "overripe": "overripe",
        "unknown": "unknown",
    },
    "onion_cured_dry": {
        "cured_dry": "optimal",
        "cured": "optimal",
        "dry": "optimal",
        "optimal": "optimal",
        "uncured": "unripe",
        "sprouting": "overripe",
        "unknown": "unknown",
    },
    "mango_mature_green": {
        "mature_green": "unripe",
        "unripe": "unripe",
        "turning": "optimal",
        "optimal": "optimal",
        "ripe": "ripe",
        "overripe": "overripe",
        "unknown": "unknown",
    },
    "spinach_fresh_leafy": {
        "fresh_leafy": "optimal",
        "fresh": "optimal",
        "optimal": "optimal",
        "wilting": "overripe",
        "yellowing": "overripe",
        "overripe": "overripe",
        "unknown": "unknown",
    },
}

_STAGE_CONFLICT_LABELS_BY_CROP: dict[str, frozenset[str]] = {
    "tomato_mature_green": frozenset({"firm_ripe", "light_red", "red_ripe", "ripe", "overripe"}),
}

_PROHIBITED_CLAIM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "food_safety_certification",
        re.compile(
            r"\b(food[- ]safety certified|food safety approved|safe to eat|safe to consume|safe for consumption|certified safe)\b",
            re.I,
        ),
    ),
    (
        "chemical_contamination_claim",
        re.compile(
            r"\b(pesticide[- ]free|free of pesticides?|chemical[- ]free|free of chemicals?|no chemical residue|residue[- ]free|toxin[- ]free|uncontaminated)\b",
            re.I,
        ),
    ),
    (
        "official_commercial_grade",
        re.compile(
            r"\b(official agmark|official apmc grade|agmark certified|commercial grade|grade [abc] (certified|quality)|official grade [abc])\b",
            re.I,
        ),
    ),
    (
        "exact_shelf_life_claim",
        re.compile(
            r"\b(shelf[- ]life is\b|\bremaining shelf[- ]life\b|\d+\s*(days|hours)\s*(of\s*)?(shelf[- ]life|remaining)|\blast(s)?\s+\d+\s*(days|hours))\b",
            re.I,
        ),
    ),
    (
        "hidden_internal_quality",
        re.compile(
            r"\b(internally sound|no internal rot|no hidden defects?|hidden defect[- ]free)\b",
            re.I,
        ),
    ),
)


def _normalize_token(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")


def _evaluate_crop_match(
    *,
    raw: GeminiVisionRawAssessment,
    selected_profile: CropProfileInput,
    low_confidence_threshold: float,
) -> tuple[CropMatchStatus, list[str]]:
    flags: list[str] = []
    if not raw.is_produce_image:
        flags.append("NON_PRODUCE_IMAGE")
        return "non_produce", flags

    identified = _normalize_token(raw.identified_crop_name)
    if identified in {"unknown", "unclear", "unidentified"}:
        flags.append("CROP_IDENTIFICATION_UNCERTAIN")
        return "uncertain", flags

    accepted_tokens = {
        _normalize_token(selected_profile.crop_id),
        _normalize_token(selected_profile.common_name),
        _normalize_token(selected_profile.agmarknet_commodity_name),
    }
    commodity_token = _normalize_token(selected_profile.agmarknet_commodity_name)
    is_match = (
        identified in accepted_tokens
        or identified == commodity_token
        or identified.startswith(commodity_token + "_")
        or commodity_token in identified.split("_")
    )
    if not is_match:
        flags.append("CROP_MISMATCH_DETECTED")
        return "mismatch", flags

    if raw.crop_identification_confidence < low_confidence_threshold:
        flags.append("LOW_CROP_ID_CONFIDENCE")
        return "uncertain", flags

    return "matched", flags


def _validate_maturity_label(
    *,
    crop_id: str,
    maturity_indicator: str,
) -> tuple[MaturityValidationStatus, RipenessStage, list[str]]:
    token = _normalize_token(maturity_indicator)
    flags: list[str] = []

    conflict_set = _STAGE_CONFLICT_LABELS_BY_CROP.get(crop_id, frozenset())
    if token in conflict_set:
        flags.append("MATURITY_STAGE_CONFLICT_WITH_SELECTED_CROP")
        return "stage_conflict_with_selected_crop", "unknown", flags

    crop_map = _CROP_MATURITY_MAPS.get(crop_id)
    if crop_map is None:
        generic: dict[str, RipenessStage] = {
            "unripe": "unripe",
            "optimal": "optimal",
            "ripe": "ripe",
            "overripe": "overripe",
            "unknown": "unknown",
        }
        if token in generic:
            return "supported", generic[token], flags
        flags.append("UNSUPPORTED_MATURITY_LABEL")
        return "unsupported_label", "unknown", flags

    if token in crop_map:
        return "supported", crop_map[token], flags

    flags.append("UNSUPPORTED_MATURITY_LABEL")
    return "unsupported_label", "unknown", flags


def _scan_and_quarantine_prohibited_claims(
    raw: GeminiVisionRawAssessment,
) -> tuple[GeminiVisionRawAssessment, tuple[str, ...], tuple[str, ...]]:
    """Scan all model-generated text fields (including image_limitations) and quarantine hits."""
    found_labels: list[str] = []
    quarantined_hits: list[str] = []

    def _sanitize_list(items: list[str], field_name: str) -> list[str]:
        sanitized: list[str] = []
        for text in items:
            matched_here: list[str] = []
            for label, pattern in _PROHIBITED_CLAIM_PATTERNS:
                if pattern.search(text):
                    matched_here.append(label)
                    if label not in found_labels:
                        found_labels.append(label)
            if matched_here:
                quarantined_hits.append(f"{field_name}[{','.join(matched_here)}]: {text}")
                sanitized.append(QUARANTINE_PLACEHOLDER)
            else:
                sanitized.append(text)
        return sanitized

    clean_obs = _sanitize_list(raw.visible_observations, "visible_observations")
    clean_inf = _sanitize_list(raw.ai_inferences, "ai_inferences")
    clean_def = _sanitize_list(raw.visible_defect_indicators, "visible_defect_indicators")
    clean_lim = _sanitize_list(raw.image_limitations, "image_limitations")

    clean_maturity = raw.maturity_indicator
    for label, pattern in _PROHIBITED_CLAIM_PATTERNS:
        if pattern.search(clean_maturity):
            if label not in found_labels:
                found_labels.append(label)
            quarantined_hits.append(f"maturity_indicator[{label}]: {clean_maturity}")
            clean_maturity = "unknown"
            break

    clean_crop = raw.identified_crop_name
    for label, pattern in _PROHIBITED_CLAIM_PATTERNS:
        if pattern.search(clean_crop):
            if label not in found_labels:
                found_labels.append(label)
            quarantined_hits.append(f"identified_crop_name[{label}]: {clean_crop}")
            clean_crop = "Unknown"
            break

    sanitized_raw = raw.model_copy(
        update={
            "identified_crop_name": clean_crop,
            "maturity_indicator": clean_maturity,
            "visible_observations": clean_obs,
            "ai_inferences": clean_inf,
            "visible_defect_indicators": clean_def,
            "image_limitations": clean_lim,
        }
    )
    return sanitized_raw, tuple(found_labels), tuple(quarantined_hits)


def validate_and_enrich_assessment(
    *,
    assessment_id: str,
    batch_id: str | None,
    selected_profile: CropProfileInput,
    raw: GeminiVisionRawAssessment,
    model_name: str,
    model_version: str | None,
    assessed_at: datetime,
    image_sha256: str,
    image_reference: str,
    low_confidence_threshold: float = 0.65,
) -> ValidatedVisionAssessment:
    """Validate Gemini Vision output against crop registry, maturity rules, and safety bounds."""
    if assessed_at.tzinfo is None:
        raise ValueError("assessed_at must be timezone-aware")

    sanitized_raw, prohibited, quarantined = _scan_and_quarantine_prohibited_claims(raw)

    flags: list[str] = []
    crop_match_status, match_flags = _evaluate_crop_match(
        raw=sanitized_raw,
        selected_profile=selected_profile,
        low_confidence_threshold=low_confidence_threshold,
    )
    flags.extend(match_flags)

    maturity_status, ripeness_stage, maturity_flags = _validate_maturity_label(
        crop_id=selected_profile.crop_id,
        maturity_indicator=sanitized_raw.maturity_indicator,
    )
    flags.extend(maturity_flags)

    if sanitized_raw.overall_confidence < low_confidence_threshold:
        flags.append("LOW_OVERALL_CONFIDENCE")
    if sanitized_raw.maturity_confidence < low_confidence_threshold:
        flags.append("LOW_MATURITY_CONFIDENCE")
    if sanitized_raw.defect_confidence < low_confidence_threshold:
        flags.append("LOW_DEFECT_CONFIDENCE")
    if sanitized_raw.defect_severity == "unknown":
        flags.append("UNKNOWN_DEFECT_SEVERITY")
    if sanitized_raw.visual_quality_category == "unassessable":
        flags.append("IMAGE_UNASSESSABLE")
    if sanitized_raw.image_limitations:
        flags.append("IMAGE_LIMITATIONS_REPORTED")

    if prohibited:
        flags.append("PROHIBITED_CLAIM_DETECTED")

    dedup_flags = tuple(dict.fromkeys(flags))

    mandatory_triggers = {
        "NON_PRODUCE_IMAGE",
        "CROP_MISMATCH_DETECTED",
        "CROP_IDENTIFICATION_UNCERTAIN",
        "LOW_CROP_ID_CONFIDENCE",
        "MATURITY_STAGE_CONFLICT_WITH_SELECTED_CROP",
        "UNSUPPORTED_MATURITY_LABEL",
        "LOW_OVERALL_CONFIDENCE",
        "LOW_MATURITY_CONFIDENCE",
        "LOW_DEFECT_CONFIDENCE",
        "UNKNOWN_DEFECT_SEVERITY",
        "IMAGE_UNASSESSABLE",
        "PROHIBITED_CLAIM_DETECTED",
    }
    human_review_required = any(f in mandatory_triggers for f in dedup_flags) or (
        ripeness_stage == "unknown"
    )
    recommendation = (
        "MANDATORY_HUMAN_REVIEW" if human_review_required else "HUMAN_VERIFICATION_RECOMMENDED"
    )

    return ValidatedVisionAssessment(
        assessment_id=assessment_id,
        batch_id=batch_id,
        selected_crop_id=selected_profile.crop_id,
        selected_crop_name=selected_profile.common_name,
        model_name=model_name,
        model_version=model_version,
        assessed_at=assessed_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        image_sha256=image_sha256,
        image_reference=image_reference,
        raw_image_stored=False,
        raw_assessment=sanitized_raw,
        crop_match_status=crop_match_status,
        maturity_validation_status=maturity_status,
        validated_ripeness_stage=ripeness_stage,
        prohibited_claims_flagged=prohibited,
        quarantined_prohibited_statements=quarantined,
        uncertainty_flags=dedup_flags,
        human_review_required=human_review_required,
        human_review_recommendation=recommendation,
        disclaimers=VISION_DISCLAIMERS,
    )
