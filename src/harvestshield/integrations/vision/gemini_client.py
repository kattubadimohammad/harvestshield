"""Configurable Gemini Vision client using the official google-genai SDK."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Protocol

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import ValidationError

from harvestshield.domain.provenance import CropProfileInput
from harvestshield.integrations.vision.crop_validator import validate_and_enrich_assessment
from harvestshield.integrations.vision.exceptions import (
    VisionApiError,
    VisionAuthenticationError,
    VisionQuotaError,
    VisionServiceUnavailableError,
    VisionTimeoutError,
    VisionValidationError,
)
from harvestshield.integrations.vision.image_intake import ImageIntakeResult
from harvestshield.integrations.vision.models import (
    GeminiVisionRawAssessment,
    ValidatedVisionAssessment,
)

VisionBackendCaller = Callable[[str, bytes, str, float], tuple[str, str | None]]

SYSTEM_INSTRUCTION = """You are a visual agricultural produce surface-inspection assistant.
Rules:
1. Report ONLY what is directly observable on the surface of the produce in the photograph.
2. Clearly separate 'visible_observations' (direct surface facts) from 'ai_inferences' (interpretations).
3. NEVER invent or claim: internal tissue quality, hidden defects, exact remaining shelf life (days/hours),
   food safety certification, chemical/pesticide contamination status, or official AGMARK/APMC commercial grades.
4. Always note lighting, occlusion, crate-layer visibility, or blur in 'image_limitations'.
5. If uncertain or if the image does not clearly show produce, use lower confidence scores and 'unknown'/'unassessable'."""


@dataclass(frozen=True, slots=True)
class VisionConfig:
    """Configuration for Gemini Vision API requests (API key masked in repr)."""

    api_key: str | None = field(default=None, repr=False)
    model_name: str = "gemini-3.8-flash"
    fallback_models: tuple[str, ...] = ("gemini-3.6-flash", "gemini-3.5-flash-lite")
    timeout_seconds: float = 60.0
    max_retries: int = 2
    backoff_seconds: float = 2.0
    low_confidence_threshold: float = 0.65

    def __post_init__(self) -> None:
        if not self.model_name.strip():
            raise ValueError("model_name cannot be empty")
        if self.timeout_seconds <= 0.0:
            raise ValueError("timeout_seconds must be > 0")
        if self.max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        if self.backoff_seconds < 0.0:
            raise ValueError("backoff_seconds must be >= 0")
        if not (0.0 <= self.low_confidence_threshold <= 1.0):
            raise ValueError("low_confidence_threshold must be in [0.0, 1.0]")


class _GenAIModelsProtocol(Protocol):
    def generate_content(self, *, model: str, contents: object, config: object) -> object: ...


def _redact_secret(text: str, api_key: str | None) -> str:
    if api_key and api_key in text:
        return text.replace(api_key, "[REDACTED]")
    return text


def _build_user_prompt(selected_profile: CropProfileInput) -> str:
    return (
        f"The operator selected crop: '{selected_profile.common_name}' "
        f"(commodity '{selected_profile.agmarknet_commodity_name}', crop_id '{selected_profile.crop_id}'). "
        "Inspect ONLY the visible surface of the produce in this photo and populate the structured schema. "
        "Do not estimate shelf life, prices, food safety, or commercial grades."
    )


def parse_raw_vision_json(raw_json: str) -> GeminiVisionRawAssessment:
    """Parse and strictly validate Gemini's JSON text into GeminiVisionRawAssessment."""
    if not raw_json or not raw_json.strip():
        raise VisionValidationError("Gemini Vision returned an empty response payload.")
    try:
        return GeminiVisionRawAssessment.model_validate_json(raw_json)
    except ValidationError as exc:
        raise VisionValidationError(f"Gemini Vision JSON failed schema validation: {exc}") from exc


class GeminiVisionClient:
    """Testable Gemini Vision client wrapping the official google-genai SDK."""

    def __init__(
        self,
        config: VisionConfig,
        *,
        backend_caller: VisionBackendCaller | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.config = config
        self._backend_caller = backend_caller
        self._sleep = sleep_fn
        self._clock = clock_fn

    def _call_google_genai_sdk(
        self,
        *,
        model_name: str,
        jpeg_bytes: bytes,
        user_prompt: str,
        timeout_seconds: float,
    ) -> tuple[str, str | None]:
        api_key = (self.config.api_key or "").strip()
        if not api_key:
            raise VisionAuthenticationError("GEMINI_API_KEY is not configured.")

        client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=max(1000, int(timeout_seconds * 1000))),
        )
        image_part = types.Part.from_bytes(data=jpeg_bytes, mime_type="image/jpeg")
        gen_config = types.GenerateContentConfig(
            system_instruction=SYSTEM_INSTRUCTION,
            response_mime_type="application/json",
            response_schema=GeminiVisionRawAssessment,
            temperature=0.1,
        )
        response = client.models.generate_content(
            model=model_name,
            contents=[image_part, user_prompt],
            config=gen_config,
        )
        raw_text = getattr(response, "text", None) or ""
        model_version = getattr(response, "model_version", None)
        return raw_text, str(model_version) if model_version else None

    def _invoke_with_retries(
        self,
        *,
        jpeg_bytes: bytes,
        user_prompt: str,
    ) -> tuple[str, str | None, str]:
        if self._backend_caller is None and not (self.config.api_key or "").strip():
            raise VisionAuthenticationError("GEMINI_API_KEY is not configured.")

        caller = self._backend_caller or (
            lambda m, b, p, t: self._call_google_genai_sdk(
                model_name=m,
                jpeg_bytes=b,
                user_prompt=p,
                timeout_seconds=t,
            )
        )

        last_exc: Exception | None = None
        for attempt in range(self.config.max_retries + 1):
            try:
                raw_text, model_version = caller(
                    self.config.model_name,
                    jpeg_bytes,
                    user_prompt,
                    self.config.timeout_seconds,
                )
                return raw_text, model_version, self.config.model_name
            except VisionValidationError:
                raise
            except VisionAuthenticationError:
                raise
            except TimeoutError as exc:
                last_exc = exc
                if attempt < self.config.max_retries:
                    self._sleep(self.config.backoff_seconds * (2**attempt))
                    continue
                raise VisionTimeoutError(
                    f"Gemini Vision timed out after {self.config.max_retries + 1} attempts"
                ) from exc
            except genai_errors.APIError as exc:
                code = getattr(exc, "code", None)
                msg = _redact_secret(str(exc), self.config.api_key)
                upper = msg.upper()
                if code in {401, 403} or "API_KEY_INVALID" in upper or "UNAUTHENTICATED" in upper or "PERMISSION_DENIED" in upper:
                    raise VisionAuthenticationError(f"Gemini authentication failed: {msg}") from exc
                if code == 429 or "RESOURCE_EXHAUSTED" in upper or "QUOTA" in upper:
                    # Quota failures are not transient retries: another request can
                    # consume more quota without helping. Fail fast and preserve allowance.
                    raise VisionQuotaError(f"Gemini quota/rate limit exceeded: {msg}") from exc
                if code == 503 or "503 UNAVAILABLE" in upper or "SERVICE_UNAVAILABLE" in upper:
                    # A model-specific overload may not affect every supported model.
                    # Try stable alternatives once each; never persist unless one returns
                    # a valid response that passes the normal schema and crop validation.
                    if self._backend_caller is None:
                        for fallback_model in self.config.fallback_models:
                            if not fallback_model or fallback_model == self.config.model_name:
                                continue
                            try:
                                raw_text, model_version = self._call_google_genai_sdk(
                                    model_name=fallback_model,
                                    jpeg_bytes=jpeg_bytes,
                                    user_prompt=user_prompt,
                                    timeout_seconds=self.config.timeout_seconds,
                                )
                                return raw_text, model_version, fallback_model
                            except genai_errors.APIError as fallback_exc:
                                fallback_code = getattr(fallback_exc, "code", None)
                                fallback_msg = _redact_secret(str(fallback_exc), self.config.api_key)
                                fallback_upper = fallback_msg.upper()
                                if fallback_code == 429 or "RESOURCE_EXHAUSTED" in fallback_upper or "QUOTA" in fallback_upper:
                                    raise VisionQuotaError(
                                        f"Gemini quota/rate limit exceeded on fallback model: {fallback_msg}"
                                    ) from fallback_exc
                                if fallback_code in {401, 403} or "UNAUTHENTICATED" in fallback_upper or "PERMISSION_DENIED" in fallback_upper:
                                    raise VisionAuthenticationError(
                                        f"Gemini authentication failed on fallback model: {fallback_msg}"
                                    ) from fallback_exc
                                if fallback_code in {408, 504} or "DEADLINE_EXCEEDED" in fallback_upper or "TIMEOUT" in fallback_upper:
                                    raise VisionTimeoutError(
                                        f"Gemini fallback model request timed out (code={fallback_code}): {fallback_msg}"
                                    ) from fallback_exc
                                if not (fallback_code == 503 or "503 UNAVAILABLE" in fallback_upper or "SERVICE_UNAVAILABLE" in fallback_upper):
                                    raise VisionApiError(
                                        f"Gemini fallback model error (code={fallback_code}): {fallback_msg}"
                                    ) from fallback_exc
                    raise VisionServiceUnavailableError(
                        "Gemini primary and fallback models are temporarily unavailable (HTTP 503). "
                        "No assessment was saved; try again later."
                    ) from exc
                if code in {408, 504} or "DEADLINE_EXCEEDED" in upper or "TIMEOUT" in upper:
                    last_exc = exc
                    if attempt < self.config.max_retries:
                        self._sleep(self.config.backoff_seconds * (2**attempt))
                        continue
                    raise VisionTimeoutError(f"Gemini request timed out: {msg}") from exc
                if code in {500, 502, 503} and attempt < self.config.max_retries:
                    last_exc = exc
                    self._sleep(self.config.backoff_seconds * (2**attempt))
                    continue
                raise VisionApiError(f"Gemini API error (code={code}): {msg}") from exc
            except Exception as exc:
                msg = _redact_secret(str(exc), self.config.api_key)
                upper = msg.upper()
                if "API_KEY" in upper and ("INVALID" in upper or "MISSING" in upper or "AUTH" in upper):
                    raise VisionAuthenticationError(f"Gemini authentication failed: {msg}") from exc
                if "QUOTA" in upper or "429" in upper or "RESOURCE_EXHAUSTED" in upper:
                    # Do not retry exhausted quotas; surface the reset guidance to the UI.
                    raise VisionQuotaError(f"Gemini quota/rate limit exceeded: {msg}") from exc
                if "503 UNAVAILABLE" in upper or "SERVICE_UNAVAILABLE" in upper:
                    raise VisionServiceUnavailableError(
                        "Gemini is temporarily overloaded (HTTP 503). No assessment was saved; wait 10–15 minutes and try once."
                    ) from exc
                if "TIMEOUT" in upper or "DEADLINE_EXCEEDED" in upper:
                    last_exc = exc
                    if attempt < self.config.max_retries:
                        self._sleep(self.config.backoff_seconds * (2**attempt))
                        continue
                    raise VisionTimeoutError(f"Gemini request timed out: {msg}") from exc
                if attempt < self.config.max_retries:
                    last_exc = exc
                    self._sleep(self.config.backoff_seconds * (2**attempt))
                    continue
                raise VisionApiError(f"Gemini Vision request failed: {msg}") from exc

        raise VisionApiError(f"Gemini Vision request failed: {last_exc}")

    def assess_produce_image(
        self,
        *,
        image_intake: ImageIntakeResult,
        selected_profile: CropProfileInput,
        batch_id: str | None = None,
        assessment_id: str | None = None,
    ) -> ValidatedVisionAssessment:
        """Analyze sanitized image bytes via Gemini Vision and validate against crop registry."""
        prompt = _build_user_prompt(selected_profile)
        raw_text, model_version, actual_model_name = self._invoke_with_retries(
            jpeg_bytes=image_intake.sanitized_jpeg_bytes,
            user_prompt=prompt,
        )
        raw_assessment = parse_raw_vision_json(raw_text)

        assessed_at = self._clock()
        if assessed_at.tzinfo is None:
            assessed_at = assessed_at.replace(tzinfo=timezone.utc)

        return validate_and_enrich_assessment(
            assessment_id=assessment_id or str(uuid.uuid4()),
            batch_id=batch_id,
            selected_profile=selected_profile,
            raw=raw_assessment,
            model_name=actual_model_name,
            model_version=model_version,
            assessed_at=assessed_at,
            image_sha256=image_intake.image_sha256,
            image_reference=image_intake.image_reference,
            low_confidence_threshold=self.config.low_confidence_threshold,
        )
