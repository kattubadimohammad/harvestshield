"""Interactive, no-API walkthrough of the HarvestShield decision workflow."""

from __future__ import annotations

from datetime import datetime, timezone

import pandas as pd
import streamlit as st

from harvestshield.domain.crop_registry import (
    DEFAULT_CROP_PARAMETERS,
    DEFAULT_CROP_PROFILES,
)
from harvestshield.domain.threshold_safety import HumanThresholdException
from harvestshield.engine import (
    BatchInput,
    ColdHubInput,
    CostConfigInput,
    DispatchCandidateInput,
    MarketQuoteInput,
    PriceAdjustmentConfig,
    WeatherSegment,
)
from harvestshield.engine.optimizer import _run_dispatch_optimization

_SAFETY_GATE_EXPLANATIONS: dict[str, str] = {
    "TOTAL_SPOILAGE_LOSS": (
        "Projected spoilage reaches 100% (or leaves zero marketable produce) for this transit and "
        "hold duration. Reduce transit hours or choose a closer direct market."
    ),
    "CAPACITY_UNCONFIRMED": (
        "Gate 2 (Fresh Capacity): Cold-hub capacity has not been confirmed within the configured "
        "TTL window, so the optimizer blocks cold storage rather than assuming space exists."
    ),
    "MANUAL_REVIEW_REQUIRED_UNKNOWN_THRESHOLD": (
        "Gate 4 (Threshold Safety): Chilling or freezing thresholds require explicit human-reviewer "
        "authorization before cold storage can be recommended."
    ),
}


def _format_strategy_label(strategy_type: str) -> str:
    return {
        "direct_dispatch": "Direct Dispatch",
        "precool_and_hold_dispatch": "Pre-Cool & Hold Dispatch",
    }.get(strategy_type, strategy_type.replace("_", " ").title())


def _explain_rejection_reason(reason: str | None) -> str:
    code = (reason or "BLOCKED").strip()
    explanation = _SAFETY_GATE_EXPLANATIONS.get(code)
    if explanation:
        return f"{code} — {explanation}"
    return (
        f"{code} — Blocked by a HarvestShield deterministic safety gate because an operational, "
        "capacity, or biological threshold prerequisite was not met."
    )


st.title("HarvestShield Interactive Demo Walkthrough")
st.markdown(
    """
    <style>
    [data-testid="stCheckbox"] label p {
        white-space: normal !important;
        overflow: visible !important;
        text-overflow: clip !important;
    }
    [data-testid="stMetricLabel"] p {
        white-space: normal !important;
        overflow: visible !important;
        text-overflow: clip !important;
    }
    @media (max-width: 900px) {
        [data-testid="stMetricValue"] > div {
            font-size: 1.2rem !important;
        }
    }
    </style>
    """,
    unsafe_allow_html=True,
)
st.caption(
    "Simulated scenario · No Gemini, weather, market, or facility API calls are made; "
    "no operational database records are created."
)
st.warning(
    "SIMULATED SANDBOX: All crop prices, weather, and facility figures on this page are "
    "fictional example inputs to demonstrate the deterministic engine and safety gates."
)
st.write(
    "**HarvestShield** helps smallholder farmers and FPOs reduce post-harvest spoilage by combining "
    "surface-quality observations, mandatory human review, market/weather context, and a deterministic "
    "spoilage-and-cost dispatch engine with 5 cold-hub safety gates."
)

st.subheader("Interactive deterministic engine sandbox (simulated inputs)")
st.caption(
    "Adjust the simulated Tomato batch (`DEMO-TOMATO-001`, Kolar, Karnataka) below to see how the "
    "deterministic Q10/VPD spoilage engine and cold-hub safety gates respond in real time. "
    "Tip: lower transit duration to 4 hours to unlock the pre-cool hub option, or uncheck either gate below."
)

sc1, sc2 = st.columns(2)
sim_weight = sc1.slider(
    "Simulated batch weight (kg)",
    100,
    1000,
    500,
    step=50,
    key="demo_weight",
)
sim_q_eff = sc2.slider(
    "Human-approved quality factor (Q_eff)",
    0.50,
    1.00,
    0.90,
    step=0.05,
    key="demo_qeff",
    help=(
        "Quality factor (0.50 to 1.00) approved by a human reviewer after inspecting surface "
        "observations. 1.00 represents peak harvest condition; lower values reflect defects or "
        "ripeness loss and accelerate spoilage."
    ),
)
sim_temp = sc1.slider(
    "Simulated ambient transit temp (°C)",
    18.0,
    42.0,
    34.0,
    step=1.0,
    key="demo_temp",
)
sim_rh = sc2.slider(
    "Simulated ambient RH (%)",
    30.0,
    95.0,
    55.0,
    step=5.0,
    key="demo_rh",
)
sim_transit_h = sc1.slider(
    "Simulated transit duration (hours)",
    2.0,
    24.0,
    8.0,
    step=1.0,
    key="demo_transit",
    help="Transit hours to Metro Mandi (Local Mandi stays at 2 hours). Try 4.0 hours to compare cold-hub pre-cooling.",
)
sim_gate_ok = st.checkbox(
    "Cold hub capacity confirmed",
    value=True,
    key="demo_hub_confirmed",
    help="Gate 2 (Fresh Capacity): Uncheck to test CAPACITY_UNCONFIRMED when capacity is not confirmed within TTL.",
)
sim_threshold_auth = st.checkbox(
    "Human threshold exception authorized",
    value=True,
    key="demo_threshold_auth",
    help="Gate 4 (Threshold Safety): Uncheck to test MANUAL_REVIEW_REQUIRED_UNKNOWN_THRESHOLD.",
)

now_utc = datetime.now(timezone.utc)
profile = next(p for p in DEFAULT_CROP_PROFILES if p.crop_id == "tomato_firm_ripe")
params = next(p for p in DEFAULT_CROP_PARAMETERS if p.crop_id == "tomato_firm_ripe")

demo_batch = BatchInput(
    batch_id="DEMO-TOMATO-001",
    crop_id="tomato_firm_ripe",
    initial_weight_kg=float(sim_weight),
    origin_lat=13.1367,
    origin_lon=78.1292,
    effective_quality_factor=float(sim_q_eff),
    defect_severity="low",
    source_review_status="accepted_unmodified",
)
demo_market_near = MarketQuoteInput(
    market_id="demo_local",
    market_name="[SIMULATED] Local Mandi",
    latitude=13.13,
    longitude=78.13,
    modal_price_inr_per_kg=18.0,
    base_price_source="observed_agmarknet",
    price_observed_at=now_utc.date().isoformat(),
    commission_pct=0.0,
    cess_pct=0.0,
)
demo_market_far = MarketQuoteInput(
    market_id="demo_metro",
    market_name="[SIMULATED] Metro Mandi",
    latitude=12.9716,
    longitude=77.5946,
    modal_price_inr_per_kg=26.0,
    base_price_source="observed_agmarknet",
    price_observed_at=now_utc.date().isoformat(),
    commission_pct=2.0,
    cess_pct=0.5,
)
demo_hub = ColdHubInput(
    facility_id="demo_hub",
    facility_name="[SIMULATED] Regional Pre-Cool Hub",
    latitude=13.12,
    longitude=78.10,
    chamber_temp_c=12.0,
    chamber_rh_pct=88.0,
    available_capacity_kg=2000.0,
    operational_status="active",
    ethylene_zone="compatible",
    daily_fee_inr_per_kg=0.5,
    handling_fee_inr_per_kg=0.4,
    is_verified=True,
    verification_source="illustrative_demo_only",
    verified_at=now_utc.isoformat(),
    capacity_confirmed_at=now_utc.isoformat() if sim_gate_ok else None,
    capacity_ttl_hours=24,
)
demo_segment = WeatherSegment(
    duration_hours=float(sim_transit_h),
    air_temp_c=float(sim_temp),
    relative_humidity_pct=float(sim_rh),
    crate_heat_offset_c=2.0,
    segment_kind="ambient_transit",
)
demo_costs = CostConfigInput(
    pack_cost_per_kg=1.0,
    precool_cost_per_kg=0.5,
    loading_cost_per_kg=0.3,
    unloading_cost_per_kg=0.3,
    hub_transfer_cost_per_kg=0.4,
    transport_base_inr=500.0,
    transport_rate_per_km=18.0,
)
demo_result = _run_dispatch_optimization(
    batch=demo_batch,
    profile=profile,
    params=params,
    crop_param_id=1,
    candidates=[
        DispatchCandidateInput(
            strategy_type="direct_dispatch",
            market=demo_market_near,
            explicit_transit_hours=2.0,
            transit_time_source="user_override",
            ambient_segments=[demo_segment],
        ),
        DispatchCandidateInput(
            strategy_type="direct_dispatch",
            market=demo_market_far,
            explicit_transit_hours=float(sim_transit_h),
            transit_time_source="user_override",
            ambient_segments=[demo_segment],
        ),
        DispatchCandidateInput(
            strategy_type="precool_and_hold_dispatch",
            market=demo_market_far,
            cold_hub=demo_hub,
            hold_hours=24.0,
            explicit_transit_hours=float(sim_transit_h),
            transit_time_source="user_override",
            ambient_segments=[demo_segment],
            human_threshold_exception=(
                HumanThresholdException(
                    reviewer_id="demo-judge-sandbox",
                    decision="authorize_exception",
                    reason="Illustrative demo authorization for 12C chamber above tomato chilling risk.",
                    authorized_at=now_utc.isoformat(),
                )
                if sim_threshold_auth
                else None
            ),
        ),
    ],
    cost_config=demo_costs,
    price_adj=PriceAdjustmentConfig(is_calibrated=False),
    evaluation_time=now_utc,
)

st.markdown("#### Simulated dispatch recommendations")
if demo_result.ranked_feasible_options:
    for opt in demo_result.ranked_feasible_options:
        with st.container(border=True):
            st.markdown(
                f"**Rank {opt.rank_order} · {_format_strategy_label(opt.strategy_type)}** — "
                f"{opt.target_market_name} · Hub: {opt.cold_facility_name or 'None (Direct)'} · "
                f"Arrival: **{opt.spoilage.arrival_condition_tier}**"
            )
            m1, m2, m3 = st.columns(3)
            m1.metric("Marketable (kg)", f"{opt.spoilage.est_marketable_qty_kg:.1f}")
            m2.metric("Spoilage loss (kg)", f"{opt.spoilage.est_spoilage_loss_kg:.1f}")
            m3.metric("Net return (INR)", f"₹{opt.costs.net_return_inr:,.2f}")

    with st.expander("Full comparison table (all simulated columns)", expanded=True):
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Rank": o.rank_order,
                        "Strategy": o.strategy_type,
                        "Market": o.target_market_name,
                        "Cold hub": o.cold_facility_name or "None (Direct)",
                        "Arrival tier": o.spoilage.arrival_condition_tier,
                        "Marketable (kg)": round(o.spoilage.est_marketable_qty_kg, 1),
                        "Spoilage loss (kg)": round(o.spoilage.est_spoilage_loss_kg, 1),
                        "Net return (INR)": round(o.costs.net_return_inr, 2),
                    }
                    for o in demo_result.ranked_feasible_options
                ]
            ),
            width="stretch",
            hide_index=True,
        )
else:
    st.info("No simulated dispatch options passed all safety gates for the current settings.")

if demo_result.blocked_options:
    for blocked in demo_result.blocked_options:
        st.error(
            f"Blocked by safety gate — {blocked.target_market_name} "
            f"({blocked.cold_facility_name or 'Direct'}): "
            f"{_explain_rejection_reason(blocked.rejection_reason)}"
        )

st.subheader("Suggested judge narration")
st.info(
    "HarvestShield helps produce handlers bring batch quality observations, human review, "
    "mandi prices and weather context into one transparent dispatch workflow. The AI does not "
    "make the final decision: a human reviewer is required, and the optimizer blocks incomplete "
    "or unverified inputs. This prototype is designed for evidence-led decisions; field impact "
    "and crop-specific calibration still need validation."
)

with st.expander("How the 6-step production workflow works", expanded=False):
    st.markdown("**1. Batch intake**")
    col1, col2, col3 = st.columns(3)
    col1.metric("Example crop", "Tomato · Firm Ripe")
    col2.metric("Example quantity", "500 kg")
    col3.metric("Example origin", "Kolar, Karnataka")
    st.caption(
        "Example batch reference: DEMO-TOMATO-001 · Synthetic walkthrough record only; "
        "not saved to the operational database."
    )

    st.markdown("**2. Visible-quality assessment**")
    st.write(
        "In a live workflow, the operator uploads a produce image. Gemini describes visible surface "
        "characteristics, image limitations and uncertainty. It does not certify food safety, official "
        "grade, internal quality or exact remaining shelf life."
    )
    st.caption(
        "Demo state: No AI assessment has been performed for this example. For a live test, use "
        "Quality Assessment after registering a batch and confirm Gemini access is available."
    )

    st.markdown("**3. Mandatory human review**")
    st.write(
        "A configured reviewer inspects the saved AI observations and either accepts the proposal, "
        "records a reasoned manual override, or rejects the assessment. Unreviewed and rejected batches "
        "remain ineligible for dispatch."
    )
    st.success(
        "Safety gate: the optimizer checks the persisted human-review decision. The walkthrough "
        "does not bypass reviewer authentication or create a review record."
    )

    st.markdown("**4. Market and weather evidence**")
    left, right = st.columns(2)
    with left:
        st.markdown("*Mandi price evidence*")
        st.write(
            "A live workflow shows commodity, mandi, source arrival date, modal price, original "
            "unit and provenance. AGMARKNET values are daily observations, not guaranteed sale prices."
        )
        st.caption("Demo state: No sample price is presented as a real market observation.")
    with right:
        st.markdown("*Origin weather context*")
        st.write(
            "A live workflow shows the origin location, forecast time, temperature, relative "
            "humidity, freshness and scope. Origin weather is not route-wide telemetry."
        )
        st.caption("Demo state: No weather request or forecast has been generated.")

    st.markdown("**5. Deterministic dispatch evaluation**")
    st.write(
        "When all prerequisites are present, the Python engine compares eligible direct-to-market "
        "and cold-hub options using observed prices, explicit costs, estimated distance/transit and "
        "weather context, saving an auditable recommendation snapshot."
    )

    st.markdown("**6. Reports and audit history**")
    st.write(
        "Reports & History displays registered batches, saved recommendation snapshots and actual "
        "outcomes when recorded. Historical recommendations are snapshots, not live quotes."
    )

with st.expander("Scientific limitations and live-page checklist", expanded=False):
    st.warning(
        "Dispatch requires an accepted human review, verified market, usable fresh price observation, "
        "weather evidence and explicit operating costs. If a prerequisite is missing, the optimizer "
        "must block the run rather than invent a value. Distance and origin-weather scope are estimates; "
        "crop parameters and price multipliers remain uncalibrated unless validated."
    )
    st.caption(
        "For a live demonstration, sign in via the sidebar and use Overview → Register Batch → "
        "Quality Assessment → Human Review → Market & Weather → Dispatch Optimizer → Reports & History. "
        "Live results depend on configured credentials, source availability and eligible data."
    )
