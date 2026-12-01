"""Tests for source provenance validation and the versioned crop registry."""

from __future__ import annotations

import sqlite3

import pytest
from pydantic import ValidationError

from harvestshield.domain.crop_registry import CropRegistry
from harvestshield.domain.provenance import CropParameterInput


def _base_param_kwargs() -> dict[str, object]:
    return {
        "crop_id": "tomato_firm_ripe",
        "param_version": "v2.0-test",
        "effective_from": "2026-04-01T00:00:00Z",
        "effective_to": None,
        "is_active": True,
        "ref_temp_c": 10.0,
        "baseline_shelf_life_hours": 96.0,
        "q10_coefficient": 2.2,
        "q10_interval_min_c": 10.0,
        "q10_interval_max_c": 20.0,
        "freezing_point_c": None,
        "freezing_threshold_status": "unknown",
        "chilling_injury_temp_c": 7.0,
        "chilling_threshold_status": "estimated",
        "max_cold_storage_temp_c": 12.0,
        "rh_opt_min": 85.0,
        "rh_opt_max": 90.0,
        "k_transp": 0.0008,
        "beta_high_rh": 0.5,
        "beta_chill": 0.2,
        "d_onset": 0.25,
        "cull_gamma": 1.5,
        "max_acceptable_spoilage_pct": 20.0,
        "calibration_status": "uncalibrated_illustrative_default",
        "evidence_status": "illustrative_pending_citation",
    }


def test_seeded_defaults_are_explicitly_unverified_and_uncalibrated(
    seeded_conn: sqlite3.Connection,
) -> None:
    # Re-seeding must be idempotent.
    CropRegistry.seed_defaults(seeded_conn)

    entries = CropRegistry.list_active_entries(seeded_conn)
    assert len(entries) == 5

    for entry in entries:
        assert entry.parameters.evidence_status == "illustrative_pending_citation"
        assert entry.parameters.calibration_status == "uncalibrated_illustrative_default"
        assert entry.parameters.freezing_threshold_status != "verified"
        assert entry.parameters.chilling_threshold_status != "verified"
        assert entry.parameters.source_title is None
        assert "Uncalibrated Assumption (Illustrative Default)" in entry.safety_badges
        assert "Pending Primary-Source Citation (Do Not Cite as Published Data)" in entry.safety_badges


def test_verified_threshold_rejected_without_primary_source_provenance() -> None:
    kwargs = _base_param_kwargs()
    kwargs["chilling_threshold_status"] = "verified"
    kwargs["evidence_status"] = "illustrative_pending_citation"

    with pytest.raises(ValidationError, match="verified_primary_source"):
        CropParameterInput(**kwargs)  # type: ignore[arg-type]

    kwargs_cal = _base_param_kwargs()
    kwargs_cal["calibration_status"] = "field_calibrated"
    kwargs_cal["evidence_status"] = "illustrative_pending_citation"
    with pytest.raises(ValidationError, match="field_calibrated"):
        CropParameterInput(**kwargs_cal)  # type: ignore[arg-type]


def test_verified_primary_source_rejects_missing_or_placeholder_provenance() -> None:
    kwargs = _base_param_kwargs()
    kwargs.update(
        {
            "chilling_threshold_status": "verified",
            "evidence_status": "verified_primary_source",
            "source_title": "Test Manual",
            "source_organization_author": "UC Davis",
            "source_publication_version": "2018",
            "source_url": "https://example.com/tomato",
            "source_page_or_table": "Table 1",
            "source_commodity_name": "Tomato",
            "source_temp_interval_c": "10-20C",
            "reviewed_at": "2026-11-28",
        }
    )
    with pytest.raises(ValidationError, match="placeholder domain"):
        CropParameterInput(**kwargs)  # type: ignore[arg-type]

    kwargs["source_url"] = "https://postharvest.ucdavis.edu/test-fixture-record"
    kwargs["source_page_or_table"] = "TBD"
    with pytest.raises(ValidationError, match="placeholder"):
        CropParameterInput(**kwargs)  # type: ignore[arg-type]


def test_threshold_null_vs_numeric_consistency_enforced() -> None:
    kwargs = _base_param_kwargs()
    kwargs["freezing_threshold_status"] = "unknown"
    kwargs["freezing_point_c"] = -0.5
    with pytest.raises(ValidationError, match="must be None"):
        CropParameterInput(**kwargs)  # type: ignore[arg-type]

    kwargs2 = _base_param_kwargs()
    kwargs2["chilling_threshold_status"] = "estimated"
    kwargs2["chilling_injury_temp_c"] = None
    with pytest.raises(ValidationError, match="must be provided"):
        CropParameterInput(**kwargs2)  # type: ignore[arg-type]


def test_register_new_version_preserves_old_version_and_switches_active(
    seeded_conn: sqlite3.Connection,
) -> None:
    before = CropRegistry.get_active_entry(seeded_conn, "tomato_firm_ripe")
    assert before.parameters.param_version == "v1.0-illustrative"

    kwargs = _base_param_kwargs()
    kwargs.update(
        {
            "param_version": "v2.0-verified-fixture",
            "chilling_threshold_status": "verified",
            "evidence_status": "verified_primary_source",
            "source_title": "Test Fixture Reference",
            "source_organization_author": "Test Agricultural Institute",
            "source_publication_version": "Ed. 2024",
            "source_url": "https://postharvest.ucdavis.edu/test-fixture-only",
            "source_page_or_table": "Table 2, p. 14",
            "source_commodity_name": "Tomato (Firm Ripe)",
            "source_temp_interval_c": "10-20 C",
            "reviewed_at": "2026-11-28",
        }
    )
    new_id = CropRegistry.register_parameter_version(
        seeded_conn, CropParameterInput(**kwargs)  # type: ignore[arg-type]
    )

    after = CropRegistry.get_active_entry(seeded_conn, "tomato_firm_ripe")
    assert after.param_id == new_id
    assert after.parameters.param_version == "v2.0-verified-fixture"

    old_row = seeded_conn.execute(
        "SELECT is_active, effective_to FROM crop_deterioration_parameters WHERE param_id = ?",
        (before.param_id,),
    ).fetchone()
    assert old_row["is_active"] == 0
    assert old_row["effective_to"] == "2026-04-01T00:00:00Z"
