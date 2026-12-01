"""Source provenance and crop parameter schema validation (Architecture V2.1.4)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, model_validator

CropCategory = Literal["fruit", "vegetable", "leafy"]
EthyleneProfile = Literal["producer", "sensitive", "neutral"]
ThresholdStatus = Literal["verified", "estimated", "not_applicable", "unknown"]
EvidenceStatus = Literal["verified_primary_source", "illustrative_pending_citation"]
CalibrationStatus = Literal["uncalibrated_illustrative_default", "field_calibrated"]

_PLACEHOLDER_TOKENS: frozenset[str] = frozenset(
    {
        "tbd",
        "todo",
        "placeholder",
        "n/a",
        "na",
        "none",
        "null",
        "unknown",
        "pending",
        "example",
        "dummy",
    }
)
_PLACEHOLDER_HOSTS: frozenset[str] = frozenset({"example.com", "example.org", "localhost"})

PROVENANCE_FIELDS: tuple[str, ...] = (
    "source_title",
    "source_organization_author",
    "source_publication_version",
    "source_url",
    "source_page_or_table",
    "source_commodity_name",
    "source_temp_interval_c",
    "reviewed_at",
)


def _is_placeholder_text(value: str) -> bool:
    normalized = value.strip().lower()
    if not normalized:
        return True
    return normalized in _PLACEHOLDER_TOKENS or normalized.startswith("todo")


def _validate_http_url(url: str) -> None:
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"source_url must be a valid http(s) URL, got {url!r}")
    host = (parsed.hostname or "").lower()
    if host in _PLACEHOLDER_HOSTS or host.endswith(".example"):
        raise ValueError(f"source_url cannot use a placeholder domain: {url!r}")


def _validate_iso_date(value: str, field_name: str) -> None:
    try:
        date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValueError(f"{field_name} must be an ISO YYYY-MM-DD date, got {value!r}") from exc


def _validate_iso_datetime(value: str, field_name: str) -> None:
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be an ISO-8601 timestamp, got {value!r}") from exc


def _validate_threshold_pair(
    *,
    name: str,
    numeric_value: float | None,
    status: ThresholdStatus,
) -> None:
    if status in {"verified", "estimated"} and numeric_value is None:
        raise ValueError(f"{name} must be provided when status is {status!r}")
    if status in {"not_applicable", "unknown"} and numeric_value is not None:
        raise ValueError(f"{name} must be None when status is {status!r}")


class CropProfileInput(BaseModel):
    """Canonical crop identity and market/packaging metadata."""

    crop_id: str = Field(min_length=2, max_length=64)
    common_name: str = Field(min_length=2, max_length=120)
    agmarknet_commodity_name: str = Field(min_length=2, max_length=120)
    category: CropCategory
    ethylene_profile: EthyleneProfile
    default_packaging_type: str = Field(min_length=2, max_length=120)
    default_pack_cost_per_kg: float = Field(default=0.0, ge=0.0)
    co2e_kg_per_kg_lost: float | None = Field(default=None, ge=0.0)


class CropParameterInput(BaseModel):
    """Versioned crop deterioration parameters with strict threshold and provenance checks."""

    crop_id: str = Field(min_length=2, max_length=64)
    param_version: str = Field(min_length=2, max_length=64)
    effective_from: str
    effective_to: str | None = None
    is_active: bool = True

    ref_temp_c: float
    baseline_shelf_life_hours: float = Field(gt=0.0)
    q10_coefficient: float = Field(gt=1.0)
    q10_interval_min_c: float
    q10_interval_max_c: float

    freezing_point_c: float | None = None
    freezing_threshold_status: ThresholdStatus
    chilling_injury_temp_c: float | None = None
    chilling_threshold_status: ThresholdStatus

    max_cold_storage_temp_c: float
    rh_opt_min: float = Field(ge=0.0, le=100.0)
    rh_opt_max: float = Field(ge=0.0, le=100.0)

    k_transp: float = Field(ge=0.0)
    beta_high_rh: float = Field(ge=0.0)
    beta_chill: float = Field(ge=0.0)
    d_onset: float = Field(gt=0.0, lt=1.0)
    cull_gamma: float = Field(ge=1.0)
    max_acceptable_spoilage_pct: float = Field(gt=0.0, le=100.0)

    calibration_status: CalibrationStatus
    evidence_status: EvidenceStatus

    source_title: str | None = None
    source_organization_author: str | None = None
    source_publication_version: str | None = None
    source_url: str | None = None
    source_page_or_table: str | None = None
    source_commodity_name: str | None = None
    source_temp_interval_c: str | None = None
    reviewed_at: str | None = None

    @model_validator(mode="after")
    def validate_model_constraints(self) -> CropParameterInput:
        _validate_iso_datetime(self.effective_from, "effective_from")
        if self.effective_to is not None:
            _validate_iso_datetime(self.effective_to, "effective_to")

        if self.q10_interval_max_c <= self.q10_interval_min_c:
            raise ValueError("q10_interval_max_c must be greater than q10_interval_min_c")
        if self.rh_opt_max < self.rh_opt_min:
            raise ValueError("rh_opt_max must be >= rh_opt_min")

        _validate_threshold_pair(
            name="freezing_point_c",
            numeric_value=self.freezing_point_c,
            status=self.freezing_threshold_status,
        )
        _validate_threshold_pair(
            name="chilling_injury_temp_c",
            numeric_value=self.chilling_injury_temp_c,
            status=self.chilling_threshold_status,
        )

        # Reject placeholder tokens regardless of evidence_status.
        for field_name in PROVENANCE_FIELDS:
            val = getattr(self, field_name)
            if val is not None and _is_placeholder_text(val):
                raise ValueError(f"{field_name} cannot contain blank or placeholder text: {val!r}")

        # Verified thresholds or field_calibrated parameters MUST have traceable primary-source evidence.
        if (
            self.freezing_threshold_status == "verified"
            or self.chilling_threshold_status == "verified"
        ) and self.evidence_status != "verified_primary_source":
            raise ValueError(
                "freezing_threshold_status or chilling_threshold_status cannot be 'verified' "
                "unless evidence_status is 'verified_primary_source' with complete provenance."
            )
        if (
            self.calibration_status == "field_calibrated"
            and self.evidence_status != "verified_primary_source"
        ):
            raise ValueError(
                "calibration_status cannot be 'field_calibrated' unless evidence_status is "
                "'verified_primary_source' with complete traceable crop-specific provenance."
            )

        if self.evidence_status == "verified_primary_source":
            missing = [f for f in PROVENANCE_FIELDS if getattr(self, f) is None]
            if missing:
                raise ValueError(
                    "verified_primary_source requires complete provenance; missing fields: "
                    + ", ".join(missing)
                )
            assert self.source_url is not None and self.reviewed_at is not None
            _validate_http_url(self.source_url)
            _validate_iso_date(self.reviewed_at, "reviewed_at")
        elif self.source_url is not None:
            _validate_http_url(self.source_url)

        if self.reviewed_at is not None:
            _validate_iso_date(self.reviewed_at, "reviewed_at")

        return self


def build_safety_badges(params: CropParameterInput) -> list[str]:
    """Generate transparent UI/audit labels indicating unverified or uncalibrated status."""
    badges: list[str] = []
    if params.calibration_status == "uncalibrated_illustrative_default":
        badges.append("Uncalibrated Assumption (Illustrative Default)")
    if params.evidence_status == "illustrative_pending_citation":
        badges.append("Pending Primary-Source Citation (Do Not Cite as Published Data)")
    if params.freezing_threshold_status == "estimated":
        badges.append("Freezing Threshold Estimated (Uncertain)")
    elif params.freezing_threshold_status == "unknown":
        badges.append("Freezing Threshold Unknown — Manual Review Required")
    if params.chilling_threshold_status == "estimated":
        badges.append("Chilling Threshold Estimated (Uncertain)")
    elif params.chilling_threshold_status == "unknown":
        badges.append("Chilling Threshold Unknown — Manual Review Required")
    return badges
