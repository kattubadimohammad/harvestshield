"""Structured Pydantic models for Gemini Vision assessments and human review."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

DefectSeverityWithUnknown = Literal["none", "low", "moderate", "severe", "unknown"]
ConcreteDefectSeverity = Literal["none", "low", "moderate", "severe"]
RipenessStage = Literal["unripe", "optimal", "ripe", "overripe", "unknown"]
VisualQualityCategory = Literal[
    "high_visual_uniformity",
    "moderate_visual_wear",
    "visible_deterioration",
    "unassessable",
]
CropMatchStatus = Literal["matched", "mismatch", "non_produce", "uncertain"]
MaturityValidationStatus = Literal[
    "supported",
    "stage_conflict_with_selected_crop",
    "unsupported_label",
]
HumanReviewDecision = Literal[
    "accept_unmodified",
    "manual_override",
    "reject_mismatch_or_invalid",
]
HumanReviewStatus = Literal[
    "pending_review",
    "accepted_unmodified",
    "manually_overridden",
    "rejected_mismatch_or_invalid",
]

VISION_DISCLAIMERS: tuple[str, ...] = (
    "Visual surface inspection only — AI cannot verify internal tissue quality or hidden defects.",
    "Not a food safety certification, chemical contamination test, or official AGMARK/APMC grade.",
    "AI does not calculate remaining shelf life, market prices, spoilage equations, or dispatch rankings.",
)


class GeminiVisionRawAssessment(BaseModel):
    """Strict JSON schema returned by Gemini Vision (visual surface assessment only)."""

    is_produce_image: bool
    identified_crop_name: str = Field(min_length=1, max_length=120)
    crop_identification_confidence: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    visible_observations: list[str] = Field(min_length=1)
    ai_inferences: list[str] = Field(default_factory=list)
    maturity_indicator: str = Field(min_length=1, max_length=80)
    maturity_confidence: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    defect_severity: DefectSeverityWithUnknown
    visible_defect_indicators: list[str] = Field(default_factory=list)
    defect_confidence: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    visual_quality_category: VisualQualityCategory
    overall_confidence: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    image_limitations: list[str] = Field(default_factory=list)

    @field_validator("identified_crop_name", "maturity_indicator")
    @classmethod
    def reject_blank_strings(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Field cannot be blank")
        return stripped


class ValidatedVisionAssessment(BaseModel):
    """Crop-validated, disclaimer-tagged assessment ready for audit and optional Q_eff proposal."""

    assessment_id: str
    batch_id: str | None = None
    selected_crop_id: str
    selected_crop_name: str
    model_name: str
    model_version: str | None = None
    assessed_at: str
    image_sha256: str
    image_reference: str
    raw_image_stored: bool = False
    raw_assessment: GeminiVisionRawAssessment
    crop_match_status: CropMatchStatus
    maturity_validation_status: MaturityValidationStatus
    validated_ripeness_stage: RipenessStage
    prohibited_claims_flagged: tuple[str, ...] = ()
    quarantined_prohibited_statements: tuple[str, ...] = ()
    uncertainty_flags: tuple[str, ...] = ()
    human_review_required: bool
    human_review_recommendation: Literal[
        "MANDATORY_HUMAN_REVIEW",
        "HUMAN_VERIFICATION_RECOMMENDED",
    ]
    disclaimers: tuple[str, ...] = VISION_DISCLAIMERS


class HumanQualityReview(BaseModel):
    """Auditable human review or override record for AI quality assessment."""

    reviewer_id: str = Field(min_length=2, max_length=120)
    decision: HumanReviewDecision
    effective_quality_factor: float = Field(ge=0.30, le=1.00, allow_inf_nan=False)
    defect_severity: ConcreteDefectSeverity
    notes: str = Field(min_length=3, max_length=500)
    reviewed_at: str

    @field_validator("reviewer_id", "notes")
    @classmethod
    def reject_blank_fields(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Field cannot be blank")
        return stripped

    @field_validator("reviewed_at")
    @classmethod
    def require_tz_aware_reviewed_at(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            raise ValueError("reviewed_at must include a timezone offset or 'Z'")
        return value.strip()
