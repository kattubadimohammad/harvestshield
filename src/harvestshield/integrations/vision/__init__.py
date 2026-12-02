"""Gemini Vision crop quality intake, validation, Q_eff mapping, and persistence."""

from harvestshield.integrations.vision.crop_validator import validate_and_enrich_assessment
from harvestshield.integrations.vision.exceptions import (
    EmptyImageError,
    ImageTooLargeError,
    InvalidImageError,
    UnsupportedImageFormatError,
    VisionApiError,
    VisionAuthenticationError,
    VisionError,
    VisionQuotaError,
    VisionServiceUnavailableError,
    VisionTimeoutError,
    VisionValidationError,
)
from harvestshield.integrations.vision.gemini_client import (
    GeminiVisionClient,
    VisionConfig,
    parse_raw_vision_json,
)
from harvestshield.integrations.vision.image_intake import (
    ImageIntakeConfig,
    ImageIntakeResult,
    validate_and_sanitize_image,
)
from harvestshield.integrations.vision.models import (
    CropMatchStatus,
    GeminiVisionRawAssessment,
    HumanQualityReview,
    HumanReviewDecision,
    HumanReviewStatus,
    MaturityValidationStatus,
    RipenessStage,
    ValidatedVisionAssessment,
    VISION_DISCLAIMERS,
    VisualQualityCategory,
)
from harvestshield.integrations.vision.q_eff_mapper import (
    QEffProposal,
    build_batch_input_from_assessment,
    propose_uncalibrated_q_eff,
    validate_human_review_against_proposal,
)
from harvestshield.integrations.vision.repository import (
    apply_human_vision_review,
    build_batch_input_from_stored_batch,
    ensure_batch_eligible_for_dispatch,
    get_batch_vision_audit,
    save_batch_with_vision_assessment,
)

__all__ = [
    "CropMatchStatus",
    "EmptyImageError",
    "GeminiVisionClient",
    "GeminiVisionRawAssessment",
    "HumanQualityReview",
    "HumanReviewDecision",
    "HumanReviewStatus",
    "ImageIntakeConfig",
    "ImageIntakeResult",
    "ImageTooLargeError",
    "InvalidImageError",
    "MaturityValidationStatus",
    "QEffProposal",
    "RipenessStage",
    "UnsupportedImageFormatError",
    "ValidatedVisionAssessment",
    "VISION_DISCLAIMERS",
    "VisionApiError",
    "VisionAuthenticationError",
    "VisionConfig",
    "VisionError",
    "VisionQuotaError",
    "VisionServiceUnavailableError",
    "VisionTimeoutError",
    "VisionValidationError",
    "VisualQualityCategory",
    "apply_human_vision_review",
    "build_batch_input_from_assessment",
    "build_batch_input_from_stored_batch",
    "ensure_batch_eligible_for_dispatch",
    "get_batch_vision_audit",
    "parse_raw_vision_json",
    "propose_uncalibrated_q_eff",
    "save_batch_with_vision_assessment",
    "validate_and_enrich_assessment",
    "validate_and_sanitize_image",
    "validate_human_review_against_proposal",
]
