"""Validated batch registration using the existing database schema and domain model."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from harvestshield.authz.models import AuthorizationContext, Permission
from harvestshield.authz.service import (
    require_organization_scope,
    require_permission,
)
from harvestshield.db.connection import execute_backend_sql
from harvestshield.engine.models import BatchInput


class BatchRegistrationError(ValueError):
    """Raised when batch registration input is invalid."""


def require_batch_scope(
    conn: Any,
    *,
    actor: AuthorizationContext | None,
    batch_id: str,
    permission: Permission = Permission.OVERVIEW_REPORTS_READ,
) -> AuthorizationContext:
    """Return the revalidated active organization that owns an existing batch."""
    authorized = require_organization_scope(
        actor,
        permission,
        conn=conn,
    )
    row = execute_backend_sql(
        conn,
        sqlite_sql="""
        SELECT 1 FROM harvest_batches
        WHERE organization_id = ? AND batch_id = ?
        """,
        postgres_sql="""
        SELECT 1 FROM harvest_batches
        WHERE organization_id = %s AND batch_id = %s
        """,
        params=(authorized.organization_id, batch_id),
    ).fetchone()
    if row is None:
        raise KeyError(f"Batch not found in the active organization: {batch_id!r}")
    return authorized


def list_batches(
    conn: Any,
    *,
    actor: AuthorizationContext | None,
) -> tuple[dict[str, Any], ...]:
    """List batches owned by the authenticated active organization."""
    authorized = require_organization_scope(
        actor,
        Permission.OVERVIEW_REPORTS_READ,
        conn=conn,
    )
    rows = execute_backend_sql(
        conn,
        sqlite_sql="""
        SELECT batch_id, crop_id, batch_label, harvest_timestamp,
               initial_weight_kg, origin_label, origin_lat, origin_lon,
               human_review_status, effective_quality_factor,
               ai_assessment_id, ai_assessed_at,
               ai_quality_factor, ai_confidence, ai_defect_severity,
               human_reviewer_id, human_reviewed_at,
               organization_id, created_at
        FROM harvest_batches
        WHERE organization_id = ?
        ORDER BY harvest_timestamp DESC, batch_label ASC
        """,
        postgres_sql="""
        SELECT batch_id, crop_id, batch_label, harvest_timestamp,
               initial_weight_kg, origin_label, origin_lat, origin_lon,
               human_review_status, effective_quality_factor,
               ai_assessment_id, ai_assessed_at,
               ai_quality_factor, ai_confidence, ai_defect_severity,
               human_reviewer_id, human_reviewed_at,
               organization_id, created_at
        FROM harvest_batches
        WHERE organization_id = %s
        ORDER BY harvest_timestamp DESC, batch_label ASC
        """,
        params=(authorized.organization_id,),
    ).fetchall()
    return tuple(dict(row) for row in rows)


def get_batch(
    conn: Any,
    *,
    actor: AuthorizationContext | None,
    batch_id: str,
) -> dict[str, Any]:
    """Retrieve one batch only when it belongs to the active organization."""
    authorized = require_batch_scope(conn, actor=actor, batch_id=batch_id)
    row = execute_backend_sql(
        conn,
        sqlite_sql="""
        SELECT batch_id, crop_id, batch_label, harvest_timestamp,
               initial_weight_kg, origin_label, origin_lat, origin_lon,
               human_review_status, effective_quality_factor,
               ai_assessment_id, ai_assessed_at,
               ai_quality_factor, ai_confidence, ai_defect_severity,
               human_reviewer_id, human_reviewed_at,
               organization_id, created_at
        FROM harvest_batches
        WHERE organization_id = ? AND batch_id = ?
        """,
        postgres_sql="""
        SELECT batch_id, crop_id, batch_label, harvest_timestamp,
               initial_weight_kg, origin_label, origin_lat, origin_lon,
               human_review_status, effective_quality_factor,
               ai_assessment_id, ai_assessed_at,
               ai_quality_factor, ai_confidence, ai_defect_severity,
               human_reviewer_id, human_reviewed_at,
               organization_id, created_at
        FROM harvest_batches
        WHERE organization_id = %s AND batch_id = %s
        """,
        params=(authorized.organization_id, batch_id),
    ).fetchone()
    if row is None:
        raise KeyError(f"Batch not found in the active organization: {batch_id!r}")
    return dict(row)


def register_batch(
    conn: Any,
    *,
    actor: AuthorizationContext | None = None,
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
    authorized = require_permission(actor, Permission.BATCH_REGISTER, conn=conn)
    if authorized.organization_id is None:
        raise PermissionError("Authorization denied: active organization context is required.")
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
            batch_id, organization_id, crop_id, batch_label, harvest_timestamp,
            initial_weight_kg, origin_label, origin_lat, origin_lon,
            human_review_status, effective_quality_factor, created_by_user_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_review', ?, ?)
        """,
        postgres_sql="""
        INSERT INTO harvest_batches (
            batch_id, organization_id, crop_id, batch_label, harvest_timestamp,
            initial_weight_kg, origin_label, origin_lat, origin_lon,
            human_review_status, effective_quality_factor, created_by_user_id
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending_review', %s, %s)
        """,
        params=(
            batch.batch_id,
            authorized.organization_id,
            batch.crop_id,
            clean_label,
            parsed_harvest.isoformat(),
            batch.initial_weight_kg,
            clean_origin,
            batch.origin_lat,
            batch.origin_lon,
            batch.effective_quality_factor,
            authorized.user_id,
        ),
    )
    conn.commit()
    return batch.batch_id
