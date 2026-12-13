"""Organization-scoped read-only report loaders for Reports & History."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from harvestshield.authz import AuthorizationContext, Permission, require_organization_scope
from harvestshield.db.connection import execute_backend_sql


@dataclass(frozen=True, slots=True)
class ReportsSnapshot:
    """Organization-scoped batches, recommendations, and recorded outcomes."""

    batches: list[dict[str, Any]]
    recommendations: list[dict[str, Any]]
    outcomes: list[dict[str, Any]]


def load_organization_reports(
    conn: Any,
    *,
    actor: AuthorizationContext | None,
) -> ReportsSnapshot:
    """Load batch history, dispatch recommendations, and outcomes for the actor's active org."""
    authorized = require_organization_scope(
        actor,
        Permission.OVERVIEW_REPORTS_READ,
        conn=conn,
    )
    org_id = authorized.organization_id

    batch_rows = execute_backend_sql(
        conn,
        sqlite_sql="""
        SELECT
            batch_id AS "Batch ID",
            batch_label AS "Batch",
            crop_id AS "Crop",
            harvest_timestamp AS "Harvest timestamp",
            initial_weight_kg AS "Initial quantity (kg)",
            origin_label AS "Origin",
            ai_assessment_id AS "AI assessment ID",
            ai_confidence AS "AI confidence",
            ai_defect_severity AS "AI defect severity",
            human_review_status AS "Human review status",
            human_reviewer_id AS "Reviewer ID",
            human_reviewed_at AS "Reviewed at (UTC)",
            effective_quality_factor AS "Effective quality factor",
            created_at AS "Registered at (UTC)"
        FROM harvest_batches
        WHERE organization_id = ?
        ORDER BY created_at DESC, batch_label ASC
        """,
        postgres_sql="""
        SELECT
            batch_id AS "Batch ID",
            batch_label AS "Batch",
            crop_id AS "Crop",
            harvest_timestamp AS "Harvest timestamp",
            initial_weight_kg AS "Initial quantity (kg)",
            origin_label AS "Origin",
            ai_assessment_id AS "AI assessment ID",
            ai_confidence AS "AI confidence",
            ai_defect_severity AS "AI defect severity",
            human_review_status AS "Human review status",
            human_reviewer_id AS "Reviewer ID",
            human_reviewed_at AS "Reviewed at (UTC)",
            effective_quality_factor AS "Effective quality factor",
            created_at AS "Registered at (UTC)"
        FROM harvest_batches
        WHERE organization_id = %s
        ORDER BY created_at DESC, batch_label ASC
        """,
        params=(org_id,),
    ).fetchall()

    rec_rows = execute_backend_sql(
        conn,
        sqlite_sql="""
        SELECT
            r.run_id AS "Run ID",
            b.batch_label AS "Batch",
            b.batch_id AS "Batch ID",
            m.market_name AS "Target market",
            r.strategy_type AS "Strategy",
            r.rank_order AS "Rank",
            r.is_feasible AS "Feasible",
            r.rejection_reason AS "Rejection reason",
            r.est_road_distance_km AS "Estimated distance (km)",
            r.est_transit_hours AS "Estimated transit (hours)",
            r.observed_base_price_inr_per_kg AS "Observed base price (INR/kg)",
            r.price_basis_type AS "Price basis",
            r.est_marketable_qty_kg AS "Marketable quantity (kg)",
            r.est_spoilage_loss_kg AS "Estimated spoilage loss (kg)",
            r.gross_revenue_inr AS "Estimated gross revenue (INR)",
            r.net_return_inr AS "Estimated net return (INR)",
            r.scientific_safety_status AS "Scientific safety status",
            r.calibration_status AS "Calibration status",
            r.created_at AS "Saved at (UTC)"
        FROM dispatch_recommendations r
        JOIN harvest_batches b
          ON b.batch_id = r.batch_id
         AND b.organization_id = r.organization_id
        JOIN market_locations m ON m.market_id = r.target_market_id
        WHERE r.organization_id = ?
        ORDER BY r.created_at DESC, r.run_id, r.rank_order
        """,
        postgres_sql="""
        SELECT
            r.run_id AS "Run ID",
            b.batch_label AS "Batch",
            b.batch_id AS "Batch ID",
            m.market_name AS "Target market",
            r.strategy_type AS "Strategy",
            r.rank_order AS "Rank",
            r.is_feasible AS "Feasible",
            r.rejection_reason AS "Rejection reason",
            r.est_road_distance_km AS "Estimated distance (km)",
            r.est_transit_hours AS "Estimated transit (hours)",
            r.observed_base_price_inr_per_kg AS "Observed base price (INR/kg)",
            r.price_basis_type AS "Price basis",
            r.est_marketable_qty_kg AS "Marketable quantity (kg)",
            r.est_spoilage_loss_kg AS "Estimated spoilage loss (kg)",
            r.gross_revenue_inr AS "Estimated gross revenue (INR)",
            r.net_return_inr AS "Estimated net return (INR)",
            r.scientific_safety_status AS "Scientific safety status",
            r.calibration_status AS "Calibration status",
            r.created_at AS "Saved at (UTC)"
        FROM dispatch_recommendations r
        JOIN harvest_batches b
          ON b.batch_id = r.batch_id
         AND b.organization_id = r.organization_id
        JOIN market_locations m ON m.market_id = r.target_market_id
        WHERE r.organization_id = %s
        ORDER BY r.created_at DESC, r.run_id, r.rank_order
        """,
        params=(org_id,),
    ).fetchall()

    outcome_rows = execute_backend_sql(
        conn,
        sqlite_sql="""
        SELECT
            o.outcome_id AS "Outcome ID",
            b.batch_label AS "Batch",
            b.batch_id AS "Batch ID",
            m.market_name AS "Actual market",
            o.actual_sold_weight_kg AS "Actual sold quantity (kg)",
            o.actual_spoilage_kg AS "Actual spoilage (kg)",
            o.actual_sale_price_inr_per_kg AS "Actual sale price (INR/kg)",
            o.actual_total_costs_inr AS "Actual total costs (INR)",
            o.actual_net_return_inr AS "Actual net return (INR)",
            o.farmer_notes AS "Notes",
            o.recorded_at AS "Recorded at (UTC)"
        FROM actual_batch_outcomes o
        JOIN harvest_batches b
          ON b.batch_id = o.batch_id
         AND b.organization_id = o.organization_id
        JOIN market_locations m ON m.market_id = o.actual_market_id
        WHERE o.organization_id = ?
        ORDER BY o.recorded_at DESC
        """,
        postgres_sql="""
        SELECT
            o.outcome_id AS "Outcome ID",
            b.batch_label AS "Batch",
            b.batch_id AS "Batch ID",
            m.market_name AS "Actual market",
            o.actual_sold_weight_kg AS "Actual sold quantity (kg)",
            o.actual_spoilage_kg AS "Actual spoilage (kg)",
            o.actual_sale_price_inr_per_kg AS "Actual sale price (INR/kg)",
            o.actual_total_costs_inr AS "Actual total costs (INR)",
            o.actual_net_return_inr AS "Actual net return (INR)",
            o.farmer_notes AS "Notes",
            o.recorded_at AS "Recorded at (UTC)"
        FROM actual_batch_outcomes o
        JOIN harvest_batches b
          ON b.batch_id = o.batch_id
         AND b.organization_id = o.organization_id
        JOIN market_locations m ON m.market_id = o.actual_market_id
        WHERE o.organization_id = %s
        ORDER BY o.recorded_at DESC
        """,
        params=(org_id,),
    ).fetchall()

    return ReportsSnapshot(
        batches=[dict(r) for r in batch_rows],
        recommendations=[dict(r) for r in rec_rows],
        outcomes=[dict(r) for r in outcome_rows],
    )
