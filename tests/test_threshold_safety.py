"""Tests for Gate 4 cold-storage threshold safety and unknown-threshold manual review."""

from __future__ import annotations

import sqlite3

import pytest
from pydantic import ValidationError

from harvestshield.domain.crop_registry import CropRegistry
from harvestshield.domain.provenance import CropParameterInput
from harvestshield.domain.threshold_safety import (
    HumanThresholdException,
    evaluate_cold_storage_threshold_safety,
    evaluate_sub_interval_safety_label,
)


def _make_verified_params() -> CropParameterInput:
    return CropParameterInput(
        crop_id="tomato_firm_ripe",
        param_version="v-verified-fixture",
        effective_from="2026-01-01T00:00:00Z",
        is_active=True,
        ref_temp_c=10.0,
        baseline_shelf_life_hours=96.0,
        q10_coefficient=2.2,
        q10_interval_min_c=10.0,
        q10_interval_max_c=20.0,
        freezing_point_c=-0.5,
        freezing_threshold_status="verified",
        chilling_injury_temp_c=7.0,
        chilling_threshold_status="verified",
        max_cold_storage_temp_c=12.0,
        rh_opt_min=85.0,
        rh_opt_max=90.0,
        k_transp=0.0008,
        beta_high_rh=0.5,
        beta_chill=0.2,
        d_onset=0.25,
        cull_gamma=1.5,
        max_acceptable_spoilage_pct=20.0,
        calibration_status="field_calibrated",
        evidence_status="verified_primary_source",
        source_title="Fixture Reference",
        source_organization_author="Fixture Org",
        source_publication_version="2025",
        source_url="https://postharvest.ucdavis.edu/test-fixture-only",
        source_page_or_table="Table 1",
        source_commodity_name="Tomato (Firm Ripe)",
        source_temp_interval_c="10-20 C",
        reviewed_at="2026-11-28",
    )


def test_verified_thresholds_enforce_pass_and_block() -> None:
    params = _make_verified_params()

    ok = evaluate_cold_storage_threshold_safety(chamber_temp_c=9.0, params=params)
    assert ok.confirmed_feasible is True
    assert ok.manual_review_required is False
    assert ok.scientific_safety_status == "scientifically_verified_safe"
    assert ok.gate4_status == "passed_scientifically_verified"
    assert ok.warnings == ()

    chilling_fail = evaluate_cold_storage_threshold_safety(chamber_temp_c=5.0, params=params)
    assert chilling_fail.confirmed_feasible is False
    assert chilling_fail.scientific_safety_status == "blocked_unsafe"
    assert chilling_fail.gate4_status == "blocked_chilling_risk"
    assert "CHILLING_INJURY_RISK" in chilling_fail.warnings

    freezing_fail = evaluate_cold_storage_threshold_safety(chamber_temp_c=-1.0, params=params)
    assert freezing_fail.confirmed_feasible is False
    assert freezing_fail.scientific_safety_status == "blocked_unsafe"
    assert freezing_fail.gate4_status == "blocked_freezing_risk"
    assert "FREEZING_INJURY_RISK" in freezing_fail.warnings


def test_estimated_thresholds_enforce_and_warn(seeded_conn: sqlite3.Connection) -> None:
    onion = CropRegistry.get_active_entry(seeded_conn, "onion_cured_dry").parameters

    # 1.0C > -1.1C (estimated freezing), chilling is not_applicable -> passes with warning
    res = evaluate_cold_storage_threshold_safety(chamber_temp_c=1.0, params=onion)
    assert res.confirmed_feasible is True
    assert res.manual_review_required is False
    assert res.scientific_safety_status == "estimated_threshold_warning"
    assert res.gate4_status == "passed_with_estimated_warning"
    assert "ESTIMATED_FREEZING_THRESHOLD_WARNING" in res.warnings

    # -2.0C <= -1.1C -> blocked even though threshold is estimated
    blocked = evaluate_cold_storage_threshold_safety(chamber_temp_c=-2.0, params=onion)
    assert blocked.confirmed_feasible is False
    assert blocked.scientific_safety_status == "blocked_unsafe"
    assert blocked.gate4_status == "blocked_freezing_risk"


def test_unknown_threshold_requires_auditable_human_exception(
    seeded_conn: sqlite3.Connection,
) -> None:
    tomato = CropRegistry.get_active_entry(seeded_conn, "tomato_firm_ripe").parameters
    assert tomato.freezing_threshold_status == "unknown"

    unreviewed = evaluate_cold_storage_threshold_safety(chamber_temp_c=9.0, params=tomato)
    assert unreviewed.confirmed_feasible is False
    assert unreviewed.manual_review_required is True
    assert unreviewed.scientific_safety_status == "unknown_threshold_manual_review"
    assert unreviewed.gate4_status == "manual_review_required_unknown_threshold"
    assert "UNKNOWN_FREEZING_THRESHOLD" in unreviewed.warnings

    rejected_exc = HumanThresholdException(
        reviewer_id="fpo_supervisor_01",
        decision="reject",
        reason="Facility chamber log unavailable for night cycle.",
        authorized_at="2026-11-28T05:30:00Z",
    )
    rejected = evaluate_cold_storage_threshold_safety(
        chamber_temp_c=9.0,
        params=tomato,
        human_exception=rejected_exc,
    )
    assert rejected.confirmed_feasible is False
    assert rejected.scientific_safety_status == "unknown_threshold_manual_review"
    assert rejected.human_exception_audit is not None
    assert rejected.human_exception_audit["decision"] == "reject"

    authorized_exc = HumanThresholdException(
        reviewer_id="fpo_supervisor_01",
        decision="authorize_exception",
        reason="Chamber set to 9.0C (+-0.5C controller), well above freezing risk for short 12h hold.",
        authorized_at="2026-11-28T05:35:00Z",
    )
    authorized = evaluate_cold_storage_threshold_safety(
        chamber_temp_c=9.0,
        params=tomato,
        human_exception=authorized_exc,
    )
    assert authorized.confirmed_feasible is True
    assert authorized.manual_review_required is True
    assert authorized.scientific_safety_status == "human_authorized_exception"
    assert authorized.gate4_status == "passed_human_authorized_exception"
    assert authorized.human_exception_audit == {
        "reviewer_id": "fpo_supervisor_01",
        "decision": "authorize_exception",
        "reason": "Chamber set to 9.0C (+-0.5C controller), well above freezing risk for short 12h hold.",
        "authorized_at": "2026-11-28T05:35:00Z",
        "original_freezing_threshold_status": "unknown",
        "original_chilling_threshold_status": "estimated",
    }


def test_human_exception_requires_valid_fields_and_timezone() -> None:
    with pytest.raises(ValidationError):
        HumanThresholdException(
            reviewer_id="   ",
            decision="authorize_exception",
            reason="Valid reason text",
            authorized_at="2026-11-28T05:35:00Z",
        )
    with pytest.raises(ValidationError, match="timezone"):
        HumanThresholdException(
            reviewer_id="reviewer_1",
            decision="authorize_exception",
            reason="Valid reason text",
            authorized_at="2026-11-28T05:35:00",
        )


def test_sub_interval_safety_label_never_claims_safe_when_threshold_unknown(
    seeded_conn: sqlite3.Connection,
) -> None:
    tomato = CropRegistry.get_active_entry(seeded_conn, "tomato_firm_ripe").parameters
    report = evaluate_sub_interval_safety_label(product_temp_c=9.0, params=tomato)

    assert report.below_q10_interval is True
    assert report.manual_review_required is True
    assert "BELOW_Q10_CALIBRATION_INTERVAL" in report.warning_codes
    assert "UNKNOWN_FREEZING_THRESHOLD" in report.warning_codes
    assert report.uncertainty_label is not None
    assert "Safety Unverified" in report.uncertainty_label

    verified_report = evaluate_sub_interval_safety_label(
        product_temp_c=9.0, params=_make_verified_params()
    )
    assert verified_report.below_q10_interval is True
    assert verified_report.manual_review_required is False
    assert verified_report.uncertainty_label is not None
    assert "Above Configured Freezing/Chilling Thresholds" in verified_report.uncertainty_label
