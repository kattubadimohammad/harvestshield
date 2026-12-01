"""Deterministic post-harvest spoilage, costing, and dispatch ranking engine (Milestone 2)."""

from harvestshield.engine.cold_hub_gates import ColdHubEligibilityResult, evaluate_cold_hub_eligibility
from harvestshield.engine.distance import (
    estimate_road_distance_km,
    estimate_transit_hours,
    haversine_km,
)
from harvestshield.engine.models import (
    BatchInput,
    ColdHubInput,
    CostConfigInput,
    CostWaterfall,
    DispatchCandidateInput,
    DispatchRunResult,
    EvaluatedOption,
    FreezePenaltyConfig,
    MarketQuoteInput,
    PriceAdjustmentConfig,
    SpoilageResult,
    WeatherSegment,
)
from harvestshield.engine.optimizer import (
    evaluate_dispatch_option,
    rank_dispatch_options,
    run_dispatch_optimization,
    save_recommendation_run,
)
from harvestshield.engine.pricing_and_costs import (
    PriceResolution,
    compute_cost_waterfall,
    resolve_condition_adjusted_price,
)
from harvestshield.engine.spoilage import (
    compute_vpd_kpa,
    evaluate_spoilage_timeline,
    tetens_saturation_vapor_pressure_kpa,
)

__all__ = [
    "BatchInput",
    "ColdHubEligibilityResult",
    "ColdHubInput",
    "CostConfigInput",
    "CostWaterfall",
    "DispatchCandidateInput",
    "DispatchRunResult",
    "EvaluatedOption",
    "FreezePenaltyConfig",
    "MarketQuoteInput",
    "PriceAdjustmentConfig",
    "PriceResolution",
    "SpoilageResult",
    "WeatherSegment",
    "compute_cost_waterfall",
    "compute_vpd_kpa",
    "estimate_road_distance_km",
    "estimate_transit_hours",
    "evaluate_cold_hub_eligibility",
    "evaluate_dispatch_option",
    "evaluate_spoilage_timeline",
    "haversine_km",
    "rank_dispatch_options",
    "resolve_condition_adjusted_price",
    "run_dispatch_optimization",
    "save_recommendation_run",
    "tetens_saturation_vapor_pressure_kpa",
]
