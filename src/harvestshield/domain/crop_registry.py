"""Versioned crop parameter registry with strict unverified/uncalibrated labelling."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from harvestshield.db.connection import (
    execute_backend_sql,
    insert_returning_id_any,
)
from harvestshield.domain.provenance import (
    CropParameterInput,
    CropProfileInput,
    build_safety_badges,
)

DEFAULT_CROP_PROFILES: tuple[CropProfileInput, ...] = (
    CropProfileInput(
        crop_id="tomato_mature_green",
        common_name="Tomato (Mature Green)",
        agmarknet_commodity_name="Tomato",
        category="fruit",
        ethylene_profile="producer",
        default_packaging_type="Ventilated Plastic Crate (20 kg)",
        default_pack_cost_per_kg=1.00,
        co2e_kg_per_kg_lost=None,
    ),
    CropProfileInput(
        crop_id="tomato_firm_ripe",
        common_name="Tomato (Firm Ripe)",
        agmarknet_commodity_name="Tomato",
        category="fruit",
        ethylene_profile="producer",
        default_packaging_type="Ventilated Plastic Crate (20 kg)",
        default_pack_cost_per_kg=1.00,
        co2e_kg_per_kg_lost=None,
    ),
    CropProfileInput(
        crop_id="onion_cured_dry",
        common_name="Onion (Cured Dry)",
        agmarknet_commodity_name="Onion",
        category="vegetable",
        ethylene_profile="neutral",
        default_packaging_type="Mesh Bag (50 kg)",
        default_pack_cost_per_kg=1.00,
        co2e_kg_per_kg_lost=None,
    ),
    CropProfileInput(
        crop_id="mango_mature_green",
        common_name="Mango (Mature Green)",
        agmarknet_commodity_name="Mango",
        category="fruit",
        ethylene_profile="producer",
        default_packaging_type="Corrugated Fiberboard Box (10 kg)",
        default_pack_cost_per_kg=1.50,
        co2e_kg_per_kg_lost=None,
    ),
    CropProfileInput(
        crop_id="spinach_fresh_leafy",
        common_name="Spinach (Fresh Leafy)",
        agmarknet_commodity_name="Spinach",
        category="leafy",
        ethylene_profile="sensitive",
        default_packaging_type="Perforated Crate with Liner (10 kg)",
        default_pack_cost_per_kg=2.00,
        co2e_kg_per_kg_lost=None,
    ),
)

# IMPORTANT: All Milestone 1 seed parameter rows are explicitly marked as
# illustrative_pending_citation and uncalibrated_illustrative_default with NULL provenance.
# No row is claimed as verified primary-source data until reviewed citations are recorded.
DEFAULT_CROP_PARAMETERS: tuple[CropParameterInput, ...] = (
    CropParameterInput(
        crop_id="tomato_mature_green",
        param_version="v1.0-illustrative",
        effective_from="2026-01-01T00:00:00Z",
        effective_to=None,
        is_active=True,
        ref_temp_c=13.0,
        baseline_shelf_life_hours=336.0,
        q10_coefficient=2.2,
        q10_interval_min_c=12.5,
        q10_interval_max_c=25.0,
        freezing_point_c=None,
        freezing_threshold_status="unknown",
        chilling_injury_temp_c=12.5,
        chilling_threshold_status="estimated",
        max_cold_storage_temp_c=15.0,
        rh_opt_min=85.0,
        rh_opt_max=90.0,
        k_transp=0.0006,
        beta_high_rh=0.4,
        beta_chill=0.2,
        d_onset=0.25,
        cull_gamma=1.5,
        max_acceptable_spoilage_pct=25.0,
        calibration_status="uncalibrated_illustrative_default",
        evidence_status="illustrative_pending_citation",
    ),
    CropParameterInput(
        crop_id="tomato_firm_ripe",
        param_version="v1.0-illustrative",
        effective_from="2026-01-01T00:00:00Z",
        effective_to=None,
        is_active=True,
        ref_temp_c=10.0,
        baseline_shelf_life_hours=96.0,
        q10_coefficient=2.2,
        q10_interval_min_c=10.0,
        q10_interval_max_c=25.0,
        freezing_point_c=None,
        freezing_threshold_status="unknown",
        chilling_injury_temp_c=7.0,
        chilling_threshold_status="estimated",
        max_cold_storage_temp_c=12.0,
        rh_opt_min=85.0,
        rh_opt_max=90.0,
        k_transp=0.0008,
        beta_high_rh=0.5,
        beta_chill=0.2,
        d_onset=0.25,
        cull_gamma=1.5,
        max_acceptable_spoilage_pct=20.0,
        calibration_status="uncalibrated_illustrative_default",
        evidence_status="illustrative_pending_citation",
    ),
    CropParameterInput(
        crop_id="onion_cured_dry",
        param_version="v1.0-illustrative",
        effective_from="2026-01-01T00:00:00Z",
        effective_to=None,
        is_active=True,
        ref_temp_c=0.0,
        baseline_shelf_life_hours=4320.0,
        q10_coefficient=2.0,
        q10_interval_min_c=0.0,
        q10_interval_max_c=20.0,
        freezing_point_c=-1.1,
        freezing_threshold_status="estimated",
        chilling_injury_temp_c=None,
        chilling_threshold_status="not_applicable",
        max_cold_storage_temp_c=4.0,
        rh_opt_min=65.0,
        rh_opt_max=75.0,
        k_transp=0.00015,
        beta_high_rh=4.0,
        beta_chill=0.2,
        d_onset=0.15,
        cull_gamma=1.2,
        max_acceptable_spoilage_pct=15.0,
        calibration_status="uncalibrated_illustrative_default",
        evidence_status="illustrative_pending_citation",
    ),
    CropParameterInput(
        crop_id="mango_mature_green",
        param_version="v1.0-illustrative",
        effective_from="2026-01-01T00:00:00Z",
        effective_to=None,
        is_active=True,
        ref_temp_c=13.0,
        baseline_shelf_life_hours=336.0,
        q10_coefficient=2.3,
        q10_interval_min_c=13.0,
        q10_interval_max_c=25.0,
        freezing_point_c=None,
        freezing_threshold_status="unknown",
        chilling_injury_temp_c=13.0,
        chilling_threshold_status="estimated",
        max_cold_storage_temp_c=15.0,
        rh_opt_min=90.0,
        rh_opt_max=95.0,
        k_transp=0.0005,
        beta_high_rh=0.3,
        beta_chill=0.25,
        d_onset=0.20,
        cull_gamma=1.4,
        max_acceptable_spoilage_pct=20.0,
        calibration_status="uncalibrated_illustrative_default",
        evidence_status="illustrative_pending_citation",
    ),
    CropParameterInput(
        crop_id="spinach_fresh_leafy",
        param_version="v1.0-illustrative",
        effective_from="2026-01-01T00:00:00Z",
        effective_to=None,
        is_active=True,
        ref_temp_c=0.0,
        baseline_shelf_life_hours=288.0,
        q10_coefficient=2.8,
        q10_interval_min_c=0.0,
        q10_interval_max_c=15.0,
        freezing_point_c=-0.3,
        freezing_threshold_status="estimated",
        chilling_injury_temp_c=None,
        chilling_threshold_status="not_applicable",
        max_cold_storage_temp_c=2.0,
        rh_opt_min=95.0,
        rh_opt_max=98.0,
        k_transp=0.012,
        beta_high_rh=0.2,
        beta_chill=0.2,
        d_onset=0.20,
        cull_gamma=1.4,
        max_acceptable_spoilage_pct=15.0,
        calibration_status="uncalibrated_illustrative_default",
        evidence_status="illustrative_pending_citation",
    ),
)


@dataclass(frozen=True, slots=True)
class CropRegistryEntry:
    """Resolved active crop profile + parameter version with explicit safety labels."""

    param_id: int
    profile: CropProfileInput
    parameters: CropParameterInput
    safety_badges: tuple[str, ...]
    requires_manual_threshold_review: bool


def _row_to_profile(row: Any) -> CropProfileInput:
    return CropProfileInput(
        crop_id=row["crop_id"],
        common_name=row["common_name"],
        agmarknet_commodity_name=row["agmarknet_commodity_name"],
        category=row["category"],
        ethylene_profile=row["ethylene_profile"],
        default_packaging_type=row["default_packaging_type"],
        default_pack_cost_per_kg=row["default_pack_cost_per_kg"],
        co2e_kg_per_kg_lost=row["co2e_kg_per_kg_lost"],
    )


def _row_to_params(row: Any) -> CropParameterInput:
    return CropParameterInput(
        crop_id=row["crop_id"],
        param_version=row["param_version"],
        effective_from=row["effective_from"],
        effective_to=row["effective_to"],
        is_active=bool(row["is_active"]),
        ref_temp_c=row["ref_temp_c"],
        baseline_shelf_life_hours=row["baseline_shelf_life_hours"],
        q10_coefficient=row["q10_coefficient"],
        q10_interval_min_c=row["q10_interval_min_c"],
        q10_interval_max_c=row["q10_interval_max_c"],
        freezing_point_c=row["freezing_point_c"],
        freezing_threshold_status=row["freezing_threshold_status"],
        chilling_injury_temp_c=row["chilling_injury_temp_c"],
        chilling_threshold_status=row["chilling_threshold_status"],
        max_cold_storage_temp_c=row["max_cold_storage_temp_c"],
        rh_opt_min=row["rh_opt_min"],
        rh_opt_max=row["rh_opt_max"],
        k_transp=row["k_transp"],
        beta_high_rh=row["beta_high_rh"],
        beta_chill=row["beta_chill"],
        d_onset=row["d_onset"],
        cull_gamma=row["cull_gamma"],
        max_acceptable_spoilage_pct=row["max_acceptable_spoilage_pct"],
        calibration_status=row["calibration_status"],
        evidence_status=row["evidence_status"],
        source_title=row["source_title"],
        source_organization_author=row["source_organization_author"],
        source_publication_version=row["source_publication_version"],
        source_url=row["source_url"],
        source_page_or_table=row["source_page_or_table"],
        source_commodity_name=row["source_commodity_name"],
        source_temp_interval_c=row["source_temp_interval_c"],
        reviewed_at=row["reviewed_at"],
    )


class CropRegistry:
    """Repository and version manager for crop profiles and deterioration parameters."""

    @staticmethod
    def upsert_crop_profile(conn: Any, profile: CropProfileInput) -> None:
        execute_backend_sql(
            conn,
            sqlite_sql="""
            INSERT INTO crop_profiles (
                crop_id, common_name, agmarknet_commodity_name, category,
                ethylene_profile, default_packaging_type, default_pack_cost_per_kg,
                co2e_kg_per_kg_lost
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(crop_id) DO UPDATE SET
                common_name = excluded.common_name,
                agmarknet_commodity_name = excluded.agmarknet_commodity_name,
                category = excluded.category,
                ethylene_profile = excluded.ethylene_profile,
                default_packaging_type = excluded.default_packaging_type,
                default_pack_cost_per_kg = excluded.default_pack_cost_per_kg,
                co2e_kg_per_kg_lost = excluded.co2e_kg_per_kg_lost
            """,
            postgres_sql="""
            INSERT INTO crop_profiles (
                crop_id, common_name, agmarknet_commodity_name, category,
                ethylene_profile, default_packaging_type, default_pack_cost_per_kg,
                co2e_kg_per_kg_lost
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT(crop_id) DO UPDATE SET
                common_name = EXCLUDED.common_name,
                agmarknet_commodity_name = EXCLUDED.agmarknet_commodity_name,
                category = EXCLUDED.category,
                ethylene_profile = EXCLUDED.ethylene_profile,
                default_packaging_type = EXCLUDED.default_packaging_type,
                default_pack_cost_per_kg = EXCLUDED.default_pack_cost_per_kg,
                co2e_kg_per_kg_lost = EXCLUDED.co2e_kg_per_kg_lost
            """,
            params=(
                profile.crop_id,
                profile.common_name,
                profile.agmarknet_commodity_name,
                profile.category,
                profile.ethylene_profile,
                profile.default_packaging_type,
                profile.default_pack_cost_per_kg,
                profile.co2e_kg_per_kg_lost,
            ),
        )
        conn.commit()

    @staticmethod
    def register_parameter_version(
        conn: Any,
        params: CropParameterInput,
    ) -> int:
        """Validate provenance and insert a versioned crop parameter row."""
        validated = CropParameterInput.model_validate(params)
        insert_cols = """(
                    crop_id, param_version, effective_from, effective_to, is_active,
                    ref_temp_c, baseline_shelf_life_hours, q10_coefficient,
                    q10_interval_min_c, q10_interval_max_c,
                    freezing_point_c, freezing_threshold_status,
                    chilling_injury_temp_c, chilling_threshold_status,
                    max_cold_storage_temp_c, rh_opt_min, rh_opt_max,
                    k_transp, beta_high_rh, beta_chill, d_onset, cull_gamma,
                    max_acceptable_spoilage_pct, calibration_status, evidence_status,
                    source_title, source_organization_author, source_publication_version,
                    source_url, source_page_or_table, source_commodity_name,
                    source_temp_interval_c, reviewed_at
                )"""
        sqlite_placeholders = ", ".join(["?"] * 33)
        pg_placeholders = ", ".join(["%s"] * 33)
        with conn:
            if validated.is_active:
                execute_backend_sql(
                    conn,
                    sqlite_sql="""
                    UPDATE crop_deterioration_parameters
                    SET is_active = 0,
                        effective_to = COALESCE(effective_to, ?)
                    WHERE crop_id = ? AND is_active = 1
                    """,
                    postgres_sql="""
                    UPDATE crop_deterioration_parameters
                    SET is_active = 0,
                        effective_to = COALESCE(effective_to, %s)
                    WHERE crop_id = %s AND is_active = 1
                    """,
                    params=(validated.effective_from, validated.crop_id),
                )

            return insert_returning_id_any(
                conn,
                sqlite_sql=f"INSERT INTO crop_deterioration_parameters {insert_cols} VALUES ({sqlite_placeholders})",
                postgres_sql=f"INSERT INTO crop_deterioration_parameters {insert_cols} VALUES ({pg_placeholders}) RETURNING param_id",
                params=(
                    validated.crop_id,
                    validated.param_version,
                    validated.effective_from,
                    validated.effective_to,
                    1 if validated.is_active else 0,
                    validated.ref_temp_c,
                    validated.baseline_shelf_life_hours,
                    validated.q10_coefficient,
                    validated.q10_interval_min_c,
                    validated.q10_interval_max_c,
                    validated.freezing_point_c,
                    validated.freezing_threshold_status,
                    validated.chilling_injury_temp_c,
                    validated.chilling_threshold_status,
                    validated.max_cold_storage_temp_c,
                    validated.rh_opt_min,
                    validated.rh_opt_max,
                    validated.k_transp,
                    validated.beta_high_rh,
                    validated.beta_chill,
                    validated.d_onset,
                    validated.cull_gamma,
                    validated.max_acceptable_spoilage_pct,
                    validated.calibration_status,
                    validated.evidence_status,
                    validated.source_title,
                    validated.source_organization_author,
                    validated.source_publication_version,
                    validated.source_url,
                    validated.source_page_or_table,
                    validated.source_commodity_name,
                    validated.source_temp_interval_c,
                    validated.reviewed_at,
                ),
            )

    @classmethod
    def seed_defaults(cls, conn: Any) -> None:
        """Idempotently seed initial crop profiles and unverified illustrative defaults."""
        for profile in DEFAULT_CROP_PROFILES:
            cls.upsert_crop_profile(conn, profile)
        for params in DEFAULT_CROP_PARAMETERS:
            existing = execute_backend_sql(
                conn,
                sqlite_sql="""
                SELECT param_id FROM crop_deterioration_parameters
                WHERE crop_id = ? AND param_version = ?
                """,
                postgres_sql="""
                SELECT param_id FROM crop_deterioration_parameters
                WHERE crop_id = %s AND param_version = %s
                """,
                params=(params.crop_id, params.param_version),
            ).fetchone()
            if existing is None:
                cls.register_parameter_version(conn, params)

    @staticmethod
    def get_active_entry(conn: Any, crop_id: str) -> CropRegistryEntry:
        row = execute_backend_sql(
            conn,
            sqlite_sql="""
            SELECT p.*, c.common_name, c.agmarknet_commodity_name, c.category,
                   c.ethylene_profile, c.default_packaging_type,
                   c.default_pack_cost_per_kg, c.co2e_kg_per_kg_lost
            FROM crop_deterioration_parameters p
            JOIN crop_profiles c ON c.crop_id = p.crop_id
            WHERE p.crop_id = ? AND p.is_active = 1
            """,
            postgres_sql="""
            SELECT p.*, c.common_name, c.agmarknet_commodity_name, c.category,
                   c.ethylene_profile, c.default_packaging_type,
                   c.default_pack_cost_per_kg, c.co2e_kg_per_kg_lost
            FROM crop_deterioration_parameters p
            JOIN crop_profiles c ON c.crop_id = p.crop_id
            WHERE p.crop_id = %s AND p.is_active = 1
            """,
            params=(crop_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"No active crop parameter version found for crop_id={crop_id!r}")
        profile = _row_to_profile(row)
        params = _row_to_params(row)
        requires_review = (
            params.freezing_threshold_status == "unknown"
            or params.chilling_threshold_status == "unknown"
        )
        return CropRegistryEntry(
            param_id=int(row["param_id"]),
            profile=profile,
            parameters=params,
            safety_badges=tuple(build_safety_badges(params)),
            requires_manual_threshold_review=requires_review,
        )

    @staticmethod
    def list_active_entries(conn: Any) -> list[CropRegistryEntry]:
        rows = conn.execute(
            """
            SELECT p.*, c.common_name, c.agmarknet_commodity_name, c.category,
                   c.ethylene_profile, c.default_packaging_type,
                   c.default_pack_cost_per_kg, c.co2e_kg_per_kg_lost
            FROM crop_deterioration_parameters p
            JOIN crop_profiles c ON c.crop_id = p.crop_id
            WHERE p.is_active = 1
            ORDER BY c.common_name ASC
            """
        ).fetchall()
        entries: list[CropRegistryEntry] = []
        for row in rows:
            profile = _row_to_profile(row)
            params = _row_to_params(row)
            requires_review = (
                params.freezing_threshold_status == "unknown"
                or params.chilling_threshold_status == "unknown"
            )
            entries.append(
                CropRegistryEntry(
                    param_id=int(row["param_id"]),
                    profile=profile,
                    parameters=params,
                    safety_badges=tuple(build_safety_badges(params)),
                    requires_manual_threshold_review=requires_review,
                )
            )
        return entries
