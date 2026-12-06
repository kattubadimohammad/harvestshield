"""Validated batch registration using the existing database schema and domain model."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from harvestshield.db.connection import execute_backend_sql
from harvestshield.engine.models import BatchInput


class BatchRegistrationError(ValueError):
    """Raised when batch registration input is invalid."""


def register_batch(
    conn: Any,
    *,
    crop_id: str,
    batch_label: str,
    harvest_timestamp: str,
    initial_weight_kg: float,
    origin_label: str,
    origin_lat: float,
    origin_lon: float,
) -> str:
    """Validate and persist one batch; return its generated batch ID.

    The initial quality factor is a neutral database-required placeholder, not
    an AI assessment. Human review remains pending until the quality workflow.
    """
    clean_label = batch_label.strip()
    clean_origin = origin_label.strip()
    if not clean_label:
        raise BatchRegistrationError("Enter a batch name or reference.")
    if not clean_origin:
        raise BatchRegistrationError("Enter the harvest origin.")

    try:
        parsed_harvest = datetime.fromisoformat(harvest_timestamp)
        if parsed_harvest.tzinfo is None:
            raise ValueError("Harvest date and time must include a timezone.")
        batch = BatchInput(
            batch_id=str(uuid4()),
            crop_id=crop_id,
            initial_weight_kg=initial_weight_kg,
            origin_lat=origin_lat,
            origin_lon=origin_lon,
            effective_quality_factor=1.0,
            defect_severity="none",
            source_review_status="pending_review",
        )
    except (ValueError, ValidationError) as exc:
        raise BatchRegistrationError(str(exc)) from exc

    execute_backend_sql(
        conn,
        sqlite_sql="""
        INSERT INTO harvest_batches (
            batch_id, crop_id, batch_label, harvest_timestamp,
            initial_weight_kg, origin_label, origin_lat, origin_lon,
            human_review_status, effective_quality_factor
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending_review', ?)
        """,
        postgres_sql="""
        INSERT INTO harvest_batches (
            batch_id, crop_id, batch_label, harvest_timestamp,
            initial_weight_kg, origin_label, origin_lat, origin_lon,
            human_review_status, effective_quality_factor
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'pending_review', %s)
        """,
        params=(
            batch.batch_id,
            batch.crop_id,
            clean_label,
            parsed_harvest.isoformat(),
            batch.initial_weight_kg,
            clean_origin,
            batch.origin_lat,
            batch.origin_lon,
            batch.effective_quality_factor,
        ),
    )
    conn.commit()
    return batch.batch_id
