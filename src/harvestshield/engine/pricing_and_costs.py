"""Condition-adjusted price resolution and itemized cost-waterfall calculations."""

from __future__ import annotations

import math
from dataclasses import dataclass

from harvestshield.engine.models import (
    ArrivalConditionTier,
    ColdHubInput,
    CostConfigInput,
    CostWaterfall,
    MarketQuoteInput,
    PriceAdjustmentConfig,
    PriceBasisType,
    StrategyType,
)


@dataclass(frozen=True, slots=True)
class PriceResolution:
    """Resolved selling price with full provenance and uncalibrated-assumption status."""

    price_basis_type: PriceBasisType
    observed_base_price_inr_per_kg: float
    price_multiplier_applied: float
    effective_price_inr_per_kg: float
    price_multiplier_status: str


def resolve_condition_adjusted_price(
    *,
    market: MarketQuoteInput,
    arrival_tier: ArrivalConditionTier,
    price_adj: PriceAdjustmentConfig,
) -> PriceResolution:
    """Separate observed base quotes from uncalibrated condition-tier price adjustments."""
    p_base = market.modal_price_inr_per_kg

    if arrival_tier == "Tier 1 (High)":
        return PriceResolution(
            price_basis_type=market.base_price_source,
            observed_base_price_inr_per_kg=p_base,
            price_multiplier_applied=1.0,
            effective_price_inr_per_kg=p_base,
            price_multiplier_status="observed_no_multiplier",
        )

    if arrival_tier == "Tier 2 (Moderate)":
        mult = price_adj.tier2_multiplier
        if math.isclose(mult, 1.0, rel_tol=0.0, abs_tol=1e-12):
            return PriceResolution(
                price_basis_type=market.base_price_source,
                observed_base_price_inr_per_kg=p_base,
                price_multiplier_applied=1.0,
                effective_price_inr_per_kg=p_base,
                price_multiplier_status="observed_no_multiplier",
            )
        status = (
            "calibrated_multiplier"
            if price_adj.is_calibrated
            else "uncalibrated_assumption"
        )
        return PriceResolution(
            price_basis_type="estimated_condition_adjusted",
            observed_base_price_inr_per_kg=p_base,
            price_multiplier_applied=mult,
            effective_price_inr_per_kg=p_base * mult,
            price_multiplier_status=status,
        )

    # Tier 3 (Degraded): bounded above by observed min_price if present.
    raw_tier3_price = p_base * price_adj.tier3_multiplier
    if market.min_price_inr_per_kg is not None:
        effective_price = min(raw_tier3_price, market.min_price_inr_per_kg)
    else:
        effective_price = raw_tier3_price
    effective_mult = effective_price / p_base
    status = "calibrated_multiplier" if price_adj.is_calibrated else "uncalibrated_assumption"
    return PriceResolution(
        price_basis_type="estimated_condition_adjusted",
        observed_base_price_inr_per_kg=p_base,
        price_multiplier_applied=effective_mult,
        effective_price_inr_per_kg=effective_price,
        price_multiplier_status=status,
    )


def compute_cost_waterfall(
    *,
    initial_weight_kg: float,
    est_marketable_qty_kg: float,
    effective_price_inr_per_kg: float,
    strategy_type: StrategyType,
    cost_config: CostConfigInput,
    market: MarketQuoteInput,
    est_road_distance_km: float,
    cold_hub: ColdHubInput | None = None,
    hold_hours: float = 0.0,
    uses_two_leg_base_charge: bool = True,
) -> CostWaterfall:
    """Compute full-precision gross revenue, itemized expenses, and net return."""
    if initial_weight_kg <= 0.0:
        raise ValueError(f"initial_weight_kg must be > 0, got {initial_weight_kg}")
    if est_marketable_qty_kg < 0.0:
        raise ValueError(f"est_marketable_qty_kg must be >= 0, got {est_marketable_qty_kg}")

    uses_cold_hub = strategy_type == "precool_and_hold_dispatch"
    gross_revenue_inr = est_marketable_qty_kg * effective_price_inr_per_kg
    pack_cost_inr = initial_weight_kg * cost_config.pack_cost_per_kg
    precool_cost_inr = (
        initial_weight_kg * cost_config.precool_cost_per_kg if uses_cold_hub else 0.0
    )
    labor_per_kg = cost_config.loading_cost_per_kg + cost_config.unloading_cost_per_kg
    if uses_cold_hub:
        labor_per_kg += cost_config.hub_transfer_cost_per_kg
    labor_cost_inr = initial_weight_kg * labor_per_kg

    base_legs = 2 if (uses_cold_hub and uses_two_leg_base_charge) else 1
    transport_cost_inr = (
        base_legs * cost_config.transport_base_inr
        + est_road_distance_km * cost_config.transport_rate_per_km
    )

    if uses_cold_hub:
        if cold_hub is None or hold_hours <= 0.0:
            raise ValueError("cold_hub and hold_hours > 0 are required for precool_and_hold_dispatch")
        storage_days = math.ceil(hold_hours / 24.0)
        cold_storage_cost_inr = initial_weight_kg * (
            cold_hub.handling_fee_inr_per_kg + cold_hub.daily_fee_inr_per_kg * storage_days
        )
    else:
        cold_storage_cost_inr = 0.0

    mandi_fees_inr = gross_revenue_inr * ((market.commission_pct + market.cess_pct) / 100.0)
    total_cost_inr = (
        pack_cost_inr
        + precool_cost_inr
        + labor_cost_inr
        + transport_cost_inr
        + cold_storage_cost_inr
        + mandi_fees_inr
    )
    net_return_inr = gross_revenue_inr - total_cost_inr

    return CostWaterfall(
        gross_revenue_inr=gross_revenue_inr,
        pack_cost_inr=pack_cost_inr,
        precool_cost_inr=precool_cost_inr,
        labor_cost_inr=labor_cost_inr,
        transport_cost_inr=transport_cost_inr,
        cold_storage_cost_inr=cold_storage_cost_inr,
        mandi_fees_inr=mandi_fees_inr,
        total_cost_inr=total_cost_inr,
        net_return_inr=net_return_inr,
    )
