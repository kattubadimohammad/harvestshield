"""Deterministic dispatch evaluator, ranker, and SQLite audit-snapshot saver."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from harvestshield import ENGINE_VERSION
from harvestshield.authz.models import AuthorizationContext, Permission
from harvestshield.authz.service import (
    require_batch_scope,
    require_organization_scope,
)
from harvestshield.db.connection import insert_returning_id_any
from harvestshield.domain.provenance import (
    CropParameterInput,
    CropProfileInput,
    build_safety_badges,
)
from harvestshield.domain.threshold_safety import ScientificSafetyStatus
from harvestshield.engine.cold_hub_gates import evaluate_cold_hub_eligibility
from harvestshield.engine.distance import estimate_road_distance_km, estimate_transit_hours
from harvestshield.engine.models import (
    BatchInput,
    CostConfigInput,
    DispatchCandidateInput,
    DispatchRunResult,
    EvaluatedOption,
    FreezePenaltyConfig,
    PriceAdjustmentConfig,
    Q10HighTempMode,
    Q10LowTempMode,
    WeatherSegment,
)
from harvestshield.engine.pricing_and_costs import (
    compute_cost_waterfall,
    resolve_condition_adjusted_price,
)
from harvestshield.engine.spoilage import evaluate_spoilage_timeline

_UNSET = object()

COLD_HUB_PHONE_CONFIRMATION_NOTICE = (
    "Action Required Before Dispatch: Confirm current chamber availability, temperature "
    "setpoint, and holding rate by phone with the facility operator before dispatching."
)


def _derive_direct_safety_status(params: CropParameterInput) -> ScientificSafetyStatus:
    if (
        params.freezing_threshold_status == "unknown"
        or params.chilling_threshold_status == "unknown"
    ):
        return "unknown_threshold_manual_review"
    if (
        params.freezing_threshold_status == "estimated"
        or params.chilling_threshold_status == "estimated"
    ):
        return "estimated_threshold_warning"
    if (
        params.freezing_threshold_status == "not_applicable"
        and params.chilling_threshold_status == "not_applicable"
    ):
        return "not_applicable_only"
    return "scientifically_verified_safe"


def _resolve_distance_km(
    *,
    batch: BatchInput,
    candidate: DispatchCandidateInput,
    cost_config: CostConfigInput,
) -> tuple[float, str]:
    if candidate.explicit_road_distance_km is not None:
        return candidate.explicit_road_distance_km, "explicit_user_distance"

    if candidate.strategy_type == "direct_dispatch":
        dist = estimate_road_distance_km(
            lat1=batch.origin_lat,
            lon1=batch.origin_lon,
            lat2=candidate.market.latitude,
            lon2=candidate.market.longitude,
            road_tortuosity_factor=cost_config.road_tortuosity_factor,
        )
        return dist, "haversine_tortuosity_proxy"

    assert candidate.cold_hub is not None
    if candidate.leg1_distance_km is not None and candidate.leg2_distance_km is not None:
        return candidate.leg1_distance_km + candidate.leg2_distance_km, "explicit_user_distance"

    leg1 = (
        candidate.leg1_distance_km
        if candidate.leg1_distance_km is not None
        else estimate_road_distance_km(
            lat1=batch.origin_lat,
            lon1=batch.origin_lon,
            lat2=candidate.cold_hub.latitude,
            lon2=candidate.cold_hub.longitude,
            road_tortuosity_factor=cost_config.road_tortuosity_factor,
        )
    )
    leg2 = (
        candidate.leg2_distance_km
        if candidate.leg2_distance_km is not None
        else estimate_road_distance_km(
            lat1=candidate.cold_hub.latitude,
            lon1=candidate.cold_hub.longitude,
            lat2=candidate.market.latitude,
            lon2=candidate.market.longitude,
            road_tortuosity_factor=cost_config.road_tortuosity_factor,
        )
    )
    basis = (
        "haversine_tortuosity_proxy"
        if (candidate.leg1_distance_km is None or candidate.leg2_distance_km is None)
        else "explicit_user_distance"
    )
    return leg1 + leg2, basis


def _resolve_transit_hours(
    *,
    candidate: DispatchCandidateInput,
    est_road_distance_km: float,
    cost_config: CostConfigInput,
) -> float:
    if candidate.transit_time_source == "user_override":
        assert candidate.explicit_transit_hours is not None
        return candidate.explicit_transit_hours
    return estimate_transit_hours(
        est_road_distance_km=est_road_distance_km,
        avg_speed_kmh=cost_config.avg_speed_kmh,
        transit_buffer_hours=cost_config.transit_buffer_hours,
    )


def evaluate_dispatch_option(
    *,
    batch: BatchInput,
    profile: CropProfileInput,
    params: CropParameterInput,
    candidate: DispatchCandidateInput,
    cost_config: CostConfigInput,
    price_adj: PriceAdjustmentConfig,
    evaluation_time: datetime,
    q10_low_temp_mode: Q10LowTempMode = "extrapolate_with_warning",
    q10_high_temp_mode: Q10HighTempMode = "extrapolate_with_warning",
    freeze_penalty_config: FreezePenaltyConfig | object = _UNSET,
) -> EvaluatedOption:
    """Evaluate one dispatch candidate deterministically without AI involvement."""
    if batch.source_review_status == "rejected_mismatch_or_invalid":
        raise ValueError("Batch has a rejected vision review and is not eligible for dispatch.")
    if freeze_penalty_config is None:
        raise ValueError(
            "freeze_penalty_config cannot be None; omit for the explicitly labelled "
            "uncalibrated illustrative default (1.0) or pass FreezePenaltyConfig(...)"
        )
    resolved_freeze_cfg = (
        FreezePenaltyConfig()
        if freeze_penalty_config is _UNSET
        else freeze_penalty_config
    )
    if not isinstance(resolved_freeze_cfg, FreezePenaltyConfig):
        raise TypeError("freeze_penalty_config must be a FreezePenaltyConfig instance")

    est_distance_km, distance_basis = _resolve_distance_km(
        batch=batch,
        candidate=candidate,
        cost_config=cost_config,
    )
    est_transit_hours = _resolve_transit_hours(
        candidate=candidate,
        est_road_distance_km=est_distance_km,
        cost_config=cost_config,
    )

    warnings: list[str] = []
    safety_badges = list(build_safety_badges(params))
    if not price_adj.is_calibrated:
        safety_badges.append("Condition Price Multipliers Uncalibrated")

    weather_exposure_scope: str | None = None
    if candidate.weather_audit is not None:
        freshness = candidate.weather_audit.get("freshness_status")
        if freshness == "live":
            safety_badges.append("Weather: Live Open-Meteo Origin Proxy")
        elif freshness == "cached_fresh":
            safety_badges.append("Weather: Cached Open-Meteo Snapshot (Fresh)")
        elif freshness == "cached_stale":
            safety_badges.append("Weather: Cached Open-Meteo Snapshot (Stale)")
        elif freshness == "user_override":
            safety_badges.append("Weather: User Override Assumption")
        raw_scope = candidate.weather_audit.get("exposure_scope")
        if raw_scope is not None:
            weather_exposure_scope = str(raw_scope)
        if weather_exposure_scope == "origin_anchored_proxy_not_route_wide":
            safety_badges.append("Origin-Anchored Weather Proxy (Not Route-Wide)")
        for w_item in candidate.weather_audit.get("warnings", ()):
            w_str = str(w_item)
            if w_str not in warnings:
                warnings.append(w_str)

    is_feasible = True
    rejection_reason: str | None = None
    manual_review_required = (
        params.freezing_threshold_status == "unknown"
        or params.chilling_threshold_status == "unknown"
    )
    scientific_safety_status = _derive_direct_safety_status(params)
    human_exception_audit: dict[str, object] | None = None
    phone_notice: str | None = None

    segments: list[WeatherSegment] = []
    if candidate.strategy_type == "precool_and_hold_dispatch":
        assert candidate.cold_hub is not None
        phone_notice = COLD_HUB_PHONE_CONFIRMATION_NOTICE
        gate_res = evaluate_cold_hub_eligibility(
            hub=candidate.cold_hub,
            batch_weight_kg=batch.initial_weight_kg,
            profile=profile,
            params=params,
            evaluation_time=evaluation_time,
            rh_tolerance_pct=candidate.rh_tolerance_pct,
            human_exception=candidate.human_threshold_exception,
        )
        warnings.extend(gate_res.warnings)
        scientific_safety_status = gate_res.scientific_safety_status
        human_exception_audit = gate_res.human_exception_audit
        if gate_res.manual_review_required:
            manual_review_required = True
        if not gate_res.is_eligible:
            is_feasible = False
            rejection_reason = gate_res.rejection_reason
        elif scientific_safety_status == "human_authorized_exception":
            safety_badges.append(
                "Human-Authorized Exception (Unknown Threshold — NOT Scientifically Verified Safe)"
            )

        if candidate.hold_segments is not None:
            segments.extend(candidate.hold_segments)
        else:
            segments.append(
                WeatherSegment(
                    duration_hours=candidate.hold_hours,
                    air_temp_c=candidate.cold_hub.chamber_temp_c,
                    relative_humidity_pct=candidate.cold_hub.chamber_rh_pct,
                    crate_heat_offset_c=0.0,
                    segment_kind="cold_storage_hold",
                )
            )
    segments.extend(candidate.ambient_segments)

    spoilage = evaluate_spoilage_timeline(
        initial_weight_kg=batch.initial_weight_kg,
        effective_quality_factor=batch.effective_quality_factor,
        defect_severity=batch.defect_severity,
        params=params,
        segments=segments,
        q10_low_temp_mode=q10_low_temp_mode,
        q10_high_temp_mode=q10_high_temp_mode,
        freeze_penalty_config=resolved_freeze_cfg,
    )
    for w in spoilage.warnings:
        if w not in warnings:
            warnings.append(w)
    for lbl in spoilage.uncertainty_labels:
        if lbl not in safety_badges:
            safety_badges.append(lbl)

    if is_feasible and spoilage.est_marketable_qty_kg <= 0.0:
        is_feasible = False
        rejection_reason = "TOTAL_SPOILAGE_LOSS"

    price_res = resolve_condition_adjusted_price(
        market=candidate.market,
        arrival_tier=spoilage.arrival_condition_tier,
        price_adj=price_adj,
    )

    costs = compute_cost_waterfall(
        initial_weight_kg=batch.initial_weight_kg,
        est_marketable_qty_kg=spoilage.est_marketable_qty_kg,
        effective_price_inr_per_kg=price_res.effective_price_inr_per_kg,
        strategy_type=candidate.strategy_type,
        cost_config=cost_config,
        market=candidate.market,
        est_road_distance_km=est_distance_km,
        cold_hub=candidate.cold_hub,
        hold_hours=candidate.hold_hours,
    )

    return EvaluatedOption(
        strategy_type=candidate.strategy_type,
        target_market_id=candidate.market.market_id,
        target_market_name=candidate.market.market_name,
        cold_facility_id=candidate.cold_hub.facility_id if candidate.cold_hub else None,
        cold_facility_name=candidate.cold_hub.facility_name if candidate.cold_hub else None,
        hold_hours=candidate.hold_hours,
        est_transit_hours=est_transit_hours,
        transit_time_source=candidate.transit_time_source,
        est_road_distance_km=est_distance_km,
        distance_basis=distance_basis,
        is_feasible=is_feasible,
        rank_order=0,
        rejection_reason=rejection_reason,
        manual_review_required=manual_review_required,
        scientific_safety_status=scientific_safety_status,
        human_exception_audit=human_exception_audit,
        cold_hub_phone_confirmation_notice=phone_notice,
        spoilage=spoilage,
        price_basis_type=price_res.price_basis_type,
        observed_base_price_inr_per_kg=price_res.observed_base_price_inr_per_kg,
        price_multiplier_applied=price_res.price_multiplier_applied,
        effective_price_inr_per_kg=price_res.effective_price_inr_per_kg,
        price_multiplier_status=price_res.price_multiplier_status,
        calibration_status=params.calibration_status,
        costs=costs,
        weather_exposure_scope=weather_exposure_scope,
        weather_audit=candidate.weather_audit,
        warnings=tuple(warnings),
        safety_badges=tuple(safety_badges),
    )


def rank_dispatch_options(
    options: list[EvaluatedOption],
) -> tuple[tuple[EvaluatedOption, ...], tuple[EvaluatedOption, ...]]:
    """Deterministically rank feasible options by net return, lowest loss, and remaining life."""
    feasible = [opt for opt in options if opt.is_feasible]
    blocked = [opt.model_copy(update={"rank_order": 0}) for opt in options if not opt.is_feasible]

    feasible_sorted = sorted(
        feasible,
        key=lambda opt: (
            -opt.costs.net_return_inr,
            opt.spoilage.est_spoilage_loss_kg,
            -opt.spoilage.remaining_life_index,
            opt.strategy_type,
            opt.target_market_id,
            opt.cold_facility_id or "",
            opt.hold_hours,
        ),
    )
    ranked = tuple(
        opt.model_copy(update={"rank_order": idx})
        for idx, opt in enumerate(feasible_sorted, start=1)
    )
    return ranked, tuple(blocked)


def _run_dispatch_optimization(
    *,
    batch: BatchInput,
    profile: CropProfileInput,
    params: CropParameterInput,
    crop_param_id: int,
    candidates: list[DispatchCandidateInput],
    cost_config: CostConfigInput,
    price_adj: PriceAdjustmentConfig,
    evaluation_time: datetime | None = None,
    q10_low_temp_mode: Q10LowTempMode = "extrapolate_with_warning",
    q10_high_temp_mode: Q10HighTempMode = "extrapolate_with_warning",
    freeze_penalty_config: FreezePenaltyConfig | object = _UNSET,
    run_id: str | None = None,
) -> DispatchRunResult:
    """Evaluate and rank all candidates for a batch, producing a full audit snapshot."""
    if batch.source_review_status == "rejected_mismatch_or_invalid":
        raise ValueError("Batch has a rejected vision review and is not eligible for dispatch.")
    if not candidates:
        raise ValueError("At least one DispatchCandidateInput is required")
    if freeze_penalty_config is None:
        raise ValueError(
            "freeze_penalty_config cannot be None; omit for the explicitly labelled "
            "uncalibrated illustrative default (1.0) or pass FreezePenaltyConfig(...)"
        )
    resolved_freeze_cfg = (
        FreezePenaltyConfig()
        if freeze_penalty_config is _UNSET
        else freeze_penalty_config
    )
    if not isinstance(resolved_freeze_cfg, FreezePenaltyConfig):
        raise TypeError("freeze_penalty_config must be a FreezePenaltyConfig instance")

    eval_dt = evaluation_time or datetime.now(timezone.utc)
    if eval_dt.tzinfo is None:
        raise ValueError("evaluation_time must be timezone-aware")

    resolved_run_id = run_id or str(uuid.uuid4())
    evaluated = [
        evaluate_dispatch_option(
            batch=batch,
            profile=profile,
            params=params,
            candidate=cand,
            cost_config=cost_config,
            price_adj=price_adj,
            evaluation_time=eval_dt,
            q10_low_temp_mode=q10_low_temp_mode,
            q10_high_temp_mode=q10_high_temp_mode,
            freeze_penalty_config=resolved_freeze_cfg,
        )
        for cand in candidates
    ]
    ranked, blocked = rank_dispatch_options(evaluated)

    snapshot_payload = {
        "run_id": resolved_run_id,
        "evaluated_at": eval_dt.isoformat(),
        "engine_version": ENGINE_VERSION,
        "batch": batch.model_dump(),
        "crop_profile": profile.model_dump(),
        "crop_param_id": crop_param_id,
        "crop_parameters": params.model_dump(),
        "cost_config": cost_config.model_dump(),
        "price_adjustment": price_adj.model_dump(),
        "freeze_penalty_config": resolved_freeze_cfg.to_audit_dict(),
        "q10_low_temp_mode": q10_low_temp_mode,
        "q10_high_temp_mode": q10_high_temp_mode,
        "candidate_market_quotes": [
            {
                "target_market_id": cand.market.market_id,
                "market_quote": cand.market.model_dump(),
                "market_price_audit": cand.market.market_price_audit,
            }
            for cand in candidates
        ],
        "candidate_weather_audits": [
            {
                "strategy_type": cand.strategy_type,
                "target_market_id": cand.market.market_id,
                "cold_facility_id": cand.cold_hub.facility_id if cand.cold_hub else None,
                "exposure_scope": cand.weather_audit.get("exposure_scope"),
                "weather_audit": cand.weather_audit,
            }
            for cand in candidates
            if cand.weather_audit is not None
        ],
    }

    return DispatchRunResult(
        run_id=resolved_run_id,
        batch_id=batch.batch_id,
        crop_id=batch.crop_id,
        crop_param_id=crop_param_id,
        evaluated_at=eval_dt.isoformat(),
        engine_version=ENGINE_VERSION,
        ranked_feasible_options=ranked,
        blocked_options=blocked,
        input_snapshot_json=json.dumps(snapshot_payload, sort_keys=True),
    )


def run_dispatch_optimization(
    *,
    actor: AuthorizationContext | None = None,
    conn: Any = None,
    batch: BatchInput,
    profile: CropProfileInput,
    params: CropParameterInput,
    crop_param_id: int,
    candidates: list[DispatchCandidateInput],
    cost_config: CostConfigInput,
    price_adj: PriceAdjustmentConfig,
    evaluation_time: datetime | None = None,
    q10_low_temp_mode: Q10LowTempMode = "extrapolate_with_warning",
    q10_high_temp_mode: Q10HighTempMode = "extrapolate_with_warning",
    freeze_penalty_config: FreezePenaltyConfig | object = _UNSET,
    run_id: str | None = None,
) -> DispatchRunResult:
    """Authorize and run a dispatch comparison."""
    require_organization_scope(actor, Permission.DISPATCH_RUN, conn=conn)
    if conn is not None:
        require_batch_scope(
            conn,
            actor=actor,
            batch_id=batch.batch_id,
            permission=Permission.DISPATCH_RUN,
        )
    return _run_dispatch_optimization(
        batch=batch,
        profile=profile,
        params=params,
        crop_param_id=crop_param_id,
        candidates=candidates,
        cost_config=cost_config,
        price_adj=price_adj,
        evaluation_time=evaluation_time,
        q10_low_temp_mode=q10_low_temp_mode,
        q10_high_temp_mode=q10_high_temp_mode,
        freeze_penalty_config=freeze_penalty_config,
        run_id=run_id,
    )


def save_recommendation_run(
    conn: Any,
    run_result: DispatchRunResult,
    *,
    actor: AuthorizationContext | None = None,
) -> list[int]:
    """Persist all ranked and blocked options for an optimization run to SQLite or PostgreSQL."""
    require_organization_scope(actor, Permission.DISPATCH_RUN, conn=conn)
    authorized = require_batch_scope(
        conn,
        actor=actor,
        batch_id=run_result.batch_id,
        permission=Permission.DISPATCH_RUN,
    )
    inserted_ids: list[int] = []
    all_options = list(run_result.ranked_feasible_options) + list(run_result.blocked_options)
    insert_cols = """(
                    organization_id, run_id, batch_id, crop_param_id, strategy_type, target_market_id,
                    cold_facility_id, hold_hours, est_transit_hours, transit_time_source,
                    est_road_distance_km, distance_basis,
                    f_mass, cumulative_d, f_cull, arrival_condition_tier,
                    price_basis_type, observed_base_price_inr_per_kg,
                    price_multiplier_applied, effective_price_inr_per_kg,
                    est_marketable_qty_kg, est_spoilage_loss_kg, gross_revenue_inr,
                    pack_cost_inr, precool_cost_inr, labor_cost_inr,
                    transport_cost_inr, cold_storage_cost_inr, mandi_fees_inr,
                    net_return_inr, rank_order, is_feasible, rejection_reason,
                    scientific_safety_status, human_exception_json,
                    calibration_status, price_multiplier_status,
                    freeze_penalty_per_c, freeze_penalty_units, freeze_penalty_status,
                    q10_below_interval_hours, q10_above_interval_hours,
                    chilling_exposure_hours, freezing_exposure_hours,
                    q10_interval_status, q10_low_temp_mode, q10_high_temp_mode,
                    engine_version, input_snapshot_json
                )"""
    sqlite_placeholders = ", ".join(["?"] * 49)
    pg_placeholders = ", ".join(["%s"] * 49)

    with conn:
        for opt in all_options:
            exception_json = (
                json.dumps(opt.human_exception_audit, sort_keys=True)
                if opt.human_exception_audit is not None
                else None
            )
            rec_id = insert_returning_id_any(
                conn,
                sqlite_sql=f"INSERT INTO dispatch_recommendations {insert_cols} VALUES ({sqlite_placeholders})",
                postgres_sql=f"INSERT INTO dispatch_recommendations {insert_cols} VALUES ({pg_placeholders}) RETURNING rec_id",
                params=(
                    authorized.organization_id,
                    run_result.run_id,
                    run_result.batch_id,
                    run_result.crop_param_id,
                    opt.strategy_type,
                    opt.target_market_id,
                    opt.cold_facility_id,
                    opt.hold_hours,
                    opt.est_transit_hours,
                    opt.transit_time_source,
                    opt.est_road_distance_km,
                    opt.distance_basis,
                    opt.spoilage.f_mass,
                    opt.spoilage.cumulative_d,
                    opt.spoilage.f_cull,
                    opt.spoilage.arrival_condition_tier,
                    opt.price_basis_type,
                    opt.observed_base_price_inr_per_kg,
                    opt.price_multiplier_applied,
                    opt.effective_price_inr_per_kg,
                    opt.spoilage.est_marketable_qty_kg,
                    opt.spoilage.est_spoilage_loss_kg,
                    opt.costs.gross_revenue_inr,
                    opt.costs.pack_cost_inr,
                    opt.costs.precool_cost_inr,
                    opt.costs.labor_cost_inr,
                    opt.costs.transport_cost_inr,
                    opt.costs.cold_storage_cost_inr,
                    opt.costs.mandi_fees_inr,
                    opt.costs.net_return_inr,
                    opt.rank_order,
                    1 if opt.is_feasible else 0,
                    opt.rejection_reason,
                    opt.scientific_safety_status,
                    exception_json,
                    opt.calibration_status,
                    opt.price_multiplier_status,
                    opt.spoilage.freeze_penalty_per_c,
                    opt.spoilage.freeze_penalty_units,
                    opt.spoilage.freeze_penalty_status,
                    opt.spoilage.q10_below_interval_hours,
                    opt.spoilage.q10_above_interval_hours,
                    opt.spoilage.chilling_exposure_hours,
                    opt.spoilage.freezing_exposure_hours,
                    opt.spoilage.q10_interval_status,
                    opt.spoilage.q10_low_temp_mode,
                    opt.spoilage.q10_high_temp_mode,
                    run_result.engine_version,
                    run_result.input_snapshot_json,
                ),
            )
            inserted_ids.append(rec_id)
    return inserted_ids
