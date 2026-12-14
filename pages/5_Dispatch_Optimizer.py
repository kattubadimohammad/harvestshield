"""Validated dispatch comparison using the existing deterministic engine."""
from __future__ import annotations

from datetime import datetime, timezone

import pandas as pd
import streamlit as st

from harvestshield.authz import Permission, require_permission
from harvestshield.domain.crop_registry import CropRegistry
from harvestshield.domain.threshold_safety import HumanThresholdException
from harvestshield.engine import (
    ColdHubInput, CostConfigInput, DispatchCandidateInput, PriceAdjustmentConfig,
    estimate_road_distance_km, estimate_transit_hours,
    run_dispatch_optimization, save_recommendation_run,
)
from harvestshield.integrations.vision.repository import build_batch_input_from_stored_batch
from harvestshield.integrations.market_prices import MandiPriceService
from harvestshield.integrations.market_prices.exceptions import MarketPriceError
from harvestshield.integrations.weather import (
    OpenMeteoClient, WeatherError, build_transit_weather_segments,
    get_weather_for_origin,
)
from harvestshield.ui.auth_gate import (
    require_active_organization_context,
    require_authenticated_session,
    require_page_permission,
    resolve_ui_authorization_context,
    safe_load_ui_config,
)
from harvestshield.ui.db_session import load_ui_config, ui_db_session
from harvestshield.ui.batches import list_batches
from harvestshield.ui.workflow_stepper import render_workflow_stepper

st.title("Dispatch Optimizer")
config = safe_load_ui_config()
session = require_authenticated_session(config)
require_active_organization_context(session, config)
require_page_permission(
    config,
    session,
    Permission.DISPATCH_RUN,
    unavailable_message="Dispatch inputs could not be loaded from the application database. Please try again.",
)
render_workflow_stepper("optimizer")
st.write("Compare eligible direct-to-market and cold-hub dispatch options using the deterministic HarvestShield engine.")
st.warning(
    "Dispatch estimates depend on validated inputs and illustrative crop parameters. "
    "They are not guaranteed prices, returns, or food-safety outcomes."
)

try:
    with ui_db_session(config) as conn:
        actor = resolve_ui_authorization_context(conn, session)
        batch_rows = list_batches(conn, actor=actor)
        market_rows = conn.execute(
            """
            SELECT market_id, market_name, latitude, longitude,
                   default_commission_pct, default_cess_pct, is_verified
            FROM market_locations
            WHERE is_verified = 1
            ORDER BY state, district, market_name
            """
        ).fetchall()
        cold_hub_rows = conn.execute(
            """
            SELECT facility_id, facility_name, district, state, latitude, longitude,
                   chamber_temp_c, chamber_rh_pct, available_capacity_kg,
                   operational_status, ethylene_zone, daily_fee_inr_per_kg,
                   handling_fee_inr_per_kg, verification_source, is_verified,
                   verified_at, capacity_confirmed_at, capacity_ttl_hours
            FROM cold_storage_facilities
            WHERE is_verified = 1
            ORDER BY state, district, facility_name
            """
        ).fetchall()
except Exception:
    st.error("Dispatch inputs could not be loaded from the application database. Please try again.")
    st.stop()

if not batch_rows:
    st.info("Register a harvest batch before running dispatch optimization.")
    st.stop()

batch_labels = {
    f"{row['batch_label']} · {row['crop_id']} · {row['batch_id'][:8]}": dict(row)
    for row in batch_rows
}
selected_batch_label = st.selectbox("Select registered batch", list(batch_labels))
batch_row = batch_labels[selected_batch_label]
st.subheader(batch_row["batch_label"])
st.caption(
    f"Origin: {batch_row['origin_label']} · "
    f"Quantity: {batch_row['initial_weight_kg']:.2f} kg · "
    f"Human review: {batch_row['human_review_status']}"
)
q1, q2, q3, q4 = st.columns(4)
q1.metric("AI confidence", "N/A" if batch_row["ai_confidence"] is None else f"{batch_row['ai_confidence']:.0%}")
q2.metric("AI proposed Q_eff", "N/A" if batch_row["ai_quality_factor"] is None else f"{batch_row['ai_quality_factor']:.2f}")
q3.metric("Approved Q_eff", f"{batch_row['effective_quality_factor']:.2f}")
q4.metric("Defect severity", str(batch_row["ai_defect_severity"] or "unknown"))

review_status = batch_row["human_review_status"]
if review_status == "pending_review":
    st.error("Dispatch blocked: this batch is awaiting human quality review.")
    st.info("Complete the Human Review workflow before optimizing this batch.")
    st.stop()
if review_status == "rejected_mismatch_or_invalid":
    st.error("Dispatch blocked: the quality assessment was rejected.")
    st.stop()
if review_status not in {"accepted_unmodified", "manually_overridden"}:
    st.error("Dispatch blocked: no accepted human quality decision is recorded.")
    st.stop()

defect = batch_row["ai_defect_severity"]
if defect not in {"none", "low", "moderate", "severe"}:
    st.error("Dispatch blocked: reviewer-confirmed defect severity is unavailable.")
    st.stop()
if not market_rows:
    st.error("Dispatch blocked: no verified target mandi is configured.")
    st.stop()

with ui_db_session(config) as obs_conn:
    obs_service = MandiPriceService(
        obs_conn,
        actor=resolve_ui_authorization_context(obs_conn, session),
        fresh_ttl_hours=config.price_fresh_ttl_days * 24,
        stale_ttl_hours=config.price_stale_ttl_days * 24,
    )
    stored_obs = obs_service.list_crop_market_observations(
        crop_id=batch_row["crop_id"],
        market_ids=[str(m["market_id"]) for m in market_rows],
        now_utc=datetime.now(timezone.utc),
    )

available_varieties = sorted(
    {str(row["variety"]) for row in stored_obs if row.get("variety")}
)
auto_variety_label = "Auto (require single unambiguous variety on latest date)"
variety_options = [auto_variety_label] + available_varieties
selected_variety_option = st.selectbox(
    "Crop variety filter for mandi price lookup",
    variety_options,
    key="dispatch_variety_filter",
    help=(
        "AGMARKNET often publishes multiple varieties on the same arrival date. "
        "Select a specific variety or leave on Auto to block ambiguous multi-variety quotes."
    ),
)
selected_variety = (
    None if selected_variety_option == auto_variety_label else selected_variety_option
)

if stored_obs:
    with st.expander("Observed mandi price provenance for this crop", expanded=False):
        st.caption(
            "Fresh/usable records are eligible for dispatch; stale records are historical only and excluded."
        )
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Market": row["market_name"],
                        "Variety": row["variety"],
                        "Grade": row["grade"],
                        "Arrival date": row["arrival_date"],
                        "Freshness": row["freshness_status"],
                        "Status": "Historical (stale)" if row["is_historical"] else "Current / Usable",
                        "Modal (Rs./Quintal)": row["modal_price_inr_per_quintal"],
                        "Modal (INR/kg)": row["modal_price_inr_per_kg"],
                        "Source": row["source_name"],
                    }
                    for row in stored_obs
                ]
            ),
            width="stretch",
            hide_index=True,
        )
else:
    st.info(
        "No stored AGMARKNET observations found for this crop yet. "
        "Fetch prices on Market & Weather before running optimization."
    )

st.markdown("### Cold-hub comparison (5-gate safety check)")
if cold_hub_rows:
    st.info(f"{len(cold_hub_rows)} verified cold-storage facility/facilities found in database.")
    include_verified_hubs = st.checkbox(
        "Include verified cold-storage facilities in optimization & audit snapshot",
        value=True,
        key="include_verified_cold_hubs",
    )
    verified_hold_hours = st.slider(
        "Cold-hub holding duration (hours)",
        min_value=4,
        max_value=72,
        value=24,
        step=4,
        key="verified_cold_hub_hold_hours",
    )
else:
    st.caption(
        "No verified cold-storage facilities are registered in the database yet. "
        "You can still run an explicitly labelled illustrative cold-hub comparison below."
    )
    include_verified_hubs = False
    verified_hold_hours = 24

use_illustrative_hub = st.checkbox(
    "Compare against an illustrative cold-hub scenario (SIMULATED facility — not saved to database)",
    value=False,
    key="use_illustrative_cold_hub",
)
authorize_threshold_exception = st.checkbox(
    "Authorize human threshold exception when crop freezing/chilling threshold is unknown (Gate 4)",
    value=False,
    key="cold_hub_threshold_exception",
    help="Required by Gate 4 when crop parameters have unknown freezing/chilling thresholds.",
)
illustrative_hub_cfg: dict[str, object] | None = None
if use_illustrative_hub:
    with st.container(border=True):
        st.warning(
            "SIMULATED COLD-HUB SCENARIO: Values below are illustrative scenario inputs only, "
            "not a live facility quote or confirmed chamber reservation. Simulated results are not saved."
        )
        hc1, hc2 = st.columns(2)
        sim_name = hc1.text_input(
            "Illustrative facility name",
            value="Illustrative Regional Cold Hub",
            key="sim_hub_name",
        )
        sim_status_mode = hc2.selectbox(
            "Verification & capacity gate mode",
            [
                "Verified & capacity confirmed",
                "Capacity unconfirmed (tests Gate 2 block)",
                "Insufficient capacity (tests Gate 3 block)",
            ],
            key="sim_hub_gate_mode",
        )
        sim_temp = hc1.number_input("Chamber temperature (°C)", value=13.0, min_value=-10.0, max_value=30.0, step=0.5, key="sim_hub_temp")
        sim_rh = hc2.number_input("Chamber relative humidity (%)", value=88.0, min_value=0.0, max_value=100.0, step=1.0, key="sim_hub_rh")
        sim_cap = hc1.number_input("Available capacity (kg)", value=2000.0, min_value=0.0, step=50.0, key="sim_hub_cap")
        sim_hold_h = hc2.number_input("Hold duration (hours)", value=24.0, min_value=1.0, max_value=120.0, step=4.0, key="sim_hub_hold")
        sim_daily_fee = hc1.number_input("Daily storage fee (INR/kg/day)", value=0.50, min_value=0.0, step=0.1, key="sim_hub_daily_fee")
        sim_handle_fee = hc2.number_input("Handling fee (INR/kg)", value=0.40, min_value=0.0, step=0.1, key="sim_hub_handle_fee")
        sim_ethylene = hc1.selectbox("Ethylene zone", ["compatible", "isolated", "mixed_warning"], key="sim_hub_ethylene")
        sim_lat = hc2.number_input("Facility latitude", value=float(batch_row["origin_lat"]), min_value=-90.0, max_value=90.0, format="%.4f", key="sim_hub_lat")
        sim_lon = hc1.number_input("Facility longitude", value=float(batch_row["origin_lon"]), min_value=-180.0, max_value=180.0, format="%.4f", key="sim_hub_lon")
        illustrative_hub_cfg = {
            "name": sim_name,
            "gate_mode": sim_status_mode,
            "temp": float(sim_temp),
            "rh": float(sim_rh),
            "cap": float(sim_cap),
            "hold_hours": float(sim_hold_h),
            "daily_fee": float(sim_daily_fee),
            "handle_fee": float(sim_handle_fee),
            "ethylene": sim_ethylene,
            "lat": float(sim_lat),
            "lon": float(sim_lon),
        }

if st.button("Load illustrative operating-cost assumptions (editable)", key="load_cost_preset"):
    st.session_state["dispatch_pack_cost"] = "1.00"
    st.session_state["dispatch_precool_cost"] = "0.50"
    st.session_state["dispatch_loading_cost"] = "0.30"
    st.session_state["dispatch_unloading_cost"] = "0.30"
    st.session_state["dispatch_hub_transfer_cost"] = "0.40"
    st.session_state["dispatch_transport_base"] = "500.00"
    st.session_state["dispatch_transport_rate"] = "18.00"
    st.info("Loaded editable illustrative cost assumptions below. Review or adjust before running.")

with st.form("dispatch_optimizer_form"):
    st.markdown("### Explicit operating-cost inputs")
    st.caption(
        "Enter actual or scenario assumptions. Blank fields are not replaced with zero. "
        "Per-kg fields are INR/kg; transport base is INR per trip."
    )
    c1, c2 = st.columns(2)
    pack_cost = c1.text_input("Packaging cost (INR/kg)", key="dispatch_pack_cost")
    precool_cost = c2.text_input("Pre-cooling cost (INR/kg)", key="dispatch_precool_cost")
    loading_cost = c1.text_input("Loading cost (INR/kg)", key="dispatch_loading_cost")
    unloading_cost = c2.text_input("Unloading cost (INR/kg)", key="dispatch_unloading_cost")
    hub_transfer_cost = c1.text_input("Hub transfer cost (INR/kg)", key="dispatch_hub_transfer_cost")
    transport_base = c2.text_input("Transport base cost (INR/trip)", key="dispatch_transport_base")
    transport_rate = c1.text_input("Transport rate (INR/km)", key="dispatch_transport_rate")
    submitted = st.form_submit_button("Run dispatch optimization", type="primary", width="stretch")


def required_cost(raw: str, label: str) -> float:
    if not raw.strip():
        raise ValueError(f"Enter {label}; missing costs cannot be assumed to be zero.")
    value = float(raw)
    if value < 0:
        raise ValueError(f"{label} cannot be negative.")
    return value


if submitted:
    optimization_saved = False
    result = None
    saved_ids: list[int] = []
    excluded_markets: list[str] = []
    price_dates_by_market: dict[str, str] = {}
    weather_result = None
    try:
        cost_config = CostConfigInput(
            pack_cost_per_kg=required_cost(pack_cost, "packaging cost"),
            precool_cost_per_kg=required_cost(precool_cost, "pre-cooling cost"),
            loading_cost_per_kg=required_cost(loading_cost, "loading cost"),
            unloading_cost_per_kg=required_cost(unloading_cost, "unloading cost"),
            hub_transfer_cost_per_kg=required_cost(hub_transfer_cost, "hub transfer cost"),
            transport_base_inr=required_cost(transport_base, "transport base cost"),
            transport_rate_per_km=required_cost(transport_rate, "transport rate"),
            road_tortuosity_factor=config.default_road_tortuosity_factor,
            avg_speed_kmh=config.default_avg_speed_kmh,
            transit_buffer_hours=config.default_transit_buffer_hours,
        )
        with ui_db_session(config) as action_conn:
            now_utc = datetime.now(timezone.utc)
            crop_entry = CropRegistry.get_active_entry(action_conn, batch_row["crop_id"])
            # Reuse the authoritative persisted-batch eligibility adapter; do not
            # reconstruct trusted quality fields independently in the page.
            batch_input = build_batch_input_from_stored_batch(
                action_conn,
                str(batch_row["batch_id"]),
                actor=resolve_ui_authorization_context(action_conn, session),
            )

            price_service = MandiPriceService(
                action_conn,
                actor=resolve_ui_authorization_context(action_conn, session),
                fresh_ttl_hours=config.price_fresh_ttl_days * 24,
                stale_ttl_hours=config.price_stale_ttl_days * 24,
            )
            market_candidates = []
            for market_row in market_rows:
                try:
                    quote = price_service.get_market_quote_input_for_optimizer(
                        market_id=market_row["market_id"],
                        crop_id=batch_row["crop_id"],
                        variety=selected_variety,
                        now_utc=now_utc,
                    )
                    market_candidates.append((dict(market_row), quote))
                    price_dates_by_market[quote.market_id] = quote.price_observed_at
                except MarketPriceError as exc:
                    excluded_markets.append(f"{market_row['market_name']}: {exc}")

            if not market_candidates:
                raise ValueError(
                    "No verified market has a usable, non-stale observed price for this crop. "
                    "Fetch current AGMARKNET observations on Market & Weather, then retry."
                )

            estimated_transits = []
            for market_row, _quote in market_candidates:
                distance = estimate_road_distance_km(
                    lat1=batch_input.origin_lat,
                    lon1=batch_input.origin_lon,
                    lat2=float(market_row["latitude"]),
                    lon2=float(market_row["longitude"]),
                    road_tortuosity_factor=cost_config.road_tortuosity_factor,
                )
                estimated_transits.append(
                    estimate_transit_hours(
                        est_road_distance_km=distance,
                        avg_speed_kmh=cost_config.avg_speed_kmh,
                        transit_buffer_hours=cost_config.transit_buffer_hours,
                    )
                )

            weather_result, weather_warnings = get_weather_for_origin(
                conn=action_conn,
                client=OpenMeteoClient(),
                actor=resolve_ui_authorization_context(action_conn, session),
                latitude=batch_input.origin_lat,
                longitude=batch_input.origin_lon,
                now_utc=now_utc,
                batch_id=batch_input.batch_id,
                fresh_ttl_hours=config.weather_fresh_ttl_hours,
                stale_ttl_hours=config.weather_stale_ttl_hours,
                required_start_utc=now_utc,
                required_duration_hours=max(estimated_transits),
                allow_nulls_outside_window=True,
            )
            if weather_result.freshness_status == "cached_stale":
                raise ValueError(
                    "Dispatch blocked: only stale cached origin weather is available. "
                    "Refresh origin weather on Market & Weather and retry."
                )

            candidates = []
            for (_market_row, quote), transit_hours in zip(market_candidates, estimated_transits):
                weather_bundle = build_transit_weather_segments(
                    fetch_result=weather_result,
                    transit_start_utc=now_utc,
                    transit_hours=transit_hours,
                    extra_warnings=weather_warnings,
                )
                candidates.append(
                    DispatchCandidateInput(
                        strategy_type="direct_dispatch",
                        market=quote,
                        ambient_segments=list(weather_bundle.segments),
                        weather_audit=weather_bundle.audit_snapshot,
                    )
                )
                if include_verified_hubs and cold_hub_rows:
                    for hub_row in cold_hub_rows:
                        hub_input = ColdHubInput(
                            facility_id=str(hub_row["facility_id"]),
                            facility_name=str(hub_row["facility_name"]),
                            latitude=float(hub_row["latitude"]),
                            longitude=float(hub_row["longitude"]),
                            chamber_temp_c=float(hub_row["chamber_temp_c"]),
                            chamber_rh_pct=float(hub_row["chamber_rh_pct"]),
                            available_capacity_kg=float(hub_row["available_capacity_kg"]),
                            operational_status=str(hub_row["operational_status"]),
                            ethylene_zone=str(hub_row["ethylene_zone"]),
                            daily_fee_inr_per_kg=float(hub_row["daily_fee_inr_per_kg"]),
                            handling_fee_inr_per_kg=float(hub_row["handling_fee_inr_per_kg"]),
                            is_verified=bool(hub_row["is_verified"]),
                            verification_source=hub_row["verification_source"],
                            verified_at=hub_row["verified_at"],
                            capacity_confirmed_at=hub_row["capacity_confirmed_at"],
                            capacity_ttl_hours=int(hub_row["capacity_ttl_hours"]),
                        )
                        candidates.append(
                            DispatchCandidateInput(
                                strategy_type="precool_and_hold_dispatch",
                                market=quote,
                                cold_hub=hub_input,
                                hold_hours=float(verified_hold_hours),
                                ambient_segments=list(weather_bundle.segments),
                                weather_audit=weather_bundle.audit_snapshot,
                                human_threshold_exception=(
                                    HumanThresholdException(
                                        reviewer_id="operator-ui",
                                        decision="authorize_exception",
                                        reason="Operator-authorized Gate 4 exception for verified cold-hub evaluation.",
                                        authorized_at=now_utc.isoformat(),
                                    )
                                    if authorize_threshold_exception
                                    else None
                                ),
                            )
                        )

            price_adj = PriceAdjustmentConfig(
                tier2_multiplier=config.uncalibrated_tier2_multiplier,
                tier3_multiplier=config.uncalibrated_tier3_multiplier,
                is_calibrated=False,
            )
            result = run_dispatch_optimization(
                actor=resolve_ui_authorization_context(action_conn, session),
                conn=action_conn,
                batch=batch_input,
                profile=crop_entry.profile,
                params=crop_entry.parameters,
                crop_param_id=crop_entry.param_id,
                candidates=candidates,
                cost_config=cost_config,
                price_adj=price_adj,
                evaluation_time=now_utc,
            )
            saved_ids = save_recommendation_run(
                action_conn,
                result,
                actor=resolve_ui_authorization_context(action_conn, session),
            )
            optimization_saved = True
    except (ValueError, MarketPriceError, WeatherError) as exc:
        st.error(f"Optimization was not run or saved: {exc}")
    except Exception:
        st.error(
            "Optimization could not be completed. No success is claimed; check protected app logs "
            "for diagnostics."
        )

    if optimization_saved and result is not None and weather_result is not None:
        try:
            st.success(
                f"Optimization completed and saved. Run ID: {result.run_id} · "
                f"Saved option records: {len(saved_ids)}"
            )

            # Optional in-memory simulated cold-hub comparison (never persisted to SQLite).
            if illustrative_hub_cfg is not None:
                gate_mode = str(illustrative_hub_cfg["gate_mode"])
                sim_cap_kg = float(illustrative_hub_cfg["cap"])
                sim_confirmed_at = now_utc.isoformat()
                if gate_mode == "Capacity unconfirmed (tests Gate 2 block)":
                    sim_confirmed_at = None
                elif gate_mode == "Insufficient capacity (tests Gate 3 block)":
                    sim_cap_kg = max(0.0, float(batch_input.initial_weight_kg) - 10.0)

                sim_hub = ColdHubInput(
                    facility_id="sim_illustrative_hub",
                    facility_name=f"[SIMULATED] {illustrative_hub_cfg['name']}",
                    latitude=float(illustrative_hub_cfg["lat"]),
                    longitude=float(illustrative_hub_cfg["lon"]),
                    chamber_temp_c=float(illustrative_hub_cfg["temp"]),
                    chamber_rh_pct=float(illustrative_hub_cfg["rh"]),
                    available_capacity_kg=sim_cap_kg,
                    operational_status="active",
                    ethylene_zone=str(illustrative_hub_cfg["ethylene"]),
                    daily_fee_inr_per_kg=float(illustrative_hub_cfg["daily_fee"]),
                    handling_fee_inr_per_kg=float(illustrative_hub_cfg["handle_fee"]),
                    is_verified=True,
                    verification_source="illustrative_simulation_not_verified",
                    verified_at=now_utc.isoformat(),
                    capacity_confirmed_at=sim_confirmed_at,
                    capacity_ttl_hours=24,
                )
                sim_candidates = list(candidates)
                for (_market_row, quote), transit_hours in zip(market_candidates, estimated_transits):
                    weather_bundle = build_transit_weather_segments(
                        fetch_result=weather_result,
                        transit_start_utc=now_utc,
                        transit_hours=transit_hours,
                        extra_warnings=weather_warnings,
                    )
                    sim_candidates.append(
                        DispatchCandidateInput(
                            strategy_type="precool_and_hold_dispatch",
                            market=quote,
                            cold_hub=sim_hub,
                            hold_hours=float(illustrative_hub_cfg["hold_hours"]),
                            ambient_segments=list(weather_bundle.segments),
                            weather_audit=weather_bundle.audit_snapshot,
                            human_threshold_exception=(
                                HumanThresholdException(
                                    reviewer_id="operator-sim-ui",
                                    decision="authorize_exception",
                                    reason="Simulated cold-hub Gate 4 threshold exception.",
                                    authorized_at=now_utc.isoformat(),
                                )
                                if authorize_threshold_exception
                                else None
                            ),
                        )
                    )
                result = run_dispatch_optimization(
                    actor=resolve_ui_authorization_context(action_conn, session),
                    conn=action_conn,
                    batch=batch_input,
                    profile=crop_entry.profile,
                    params=crop_entry.parameters,
                    crop_param_id=crop_entry.param_id,
                    candidates=sim_candidates,
                    cost_config=cost_config,
                    price_adj=price_adj,
                    evaluation_time=now_utc,
                )
                st.warning(
                    "Displaying in-memory comparison with a SIMULATED cold hub. "
                    "Only verified direct/cold-hub options were saved to the operational database."
                )
            st.caption(
                f"Engine: {result.engine_version} · Evaluated: {result.evaluated_at} · "
                f"Weather: {weather_result.freshness_status} "
                "(origin-anchored proxy, not route-wide)"
            )
            if excluded_markets:
                st.warning("Markets excluded because price data was missing, stale, or ambiguous:")
                for reason in excluded_markets:
                    st.write(f"- {reason}")

            feasible = list(result.ranked_feasible_options)
            blocked = list(result.blocked_options)
            if feasible:
                st.markdown("### Eligible dispatch rankings")
                display_rows = [
                    {
                        "Rank": option.rank_order,
                        "Strategy": option.strategy_type,
                        "Market": option.target_market_name,
                        "Cold facility": option.cold_facility_name or "Direct (none)",
                        "Hold (h)": round(option.hold_hours, 1),
                        "Price date": price_dates_by_market.get(option.target_market_id) or "Unavailable",
                        "Distance (km)": round(option.est_road_distance_km, 2),
                        "Transit (h)": round(option.est_transit_hours, 2),
                        "Price (INR/kg)": round(option.observed_base_price_inr_per_kg, 2),
                        "Arrival tier": option.spoilage.arrival_condition_tier,
                        "Marketable (kg)": round(option.spoilage.est_marketable_qty_kg, 2),
                        "Spoilage loss (kg)": round(option.spoilage.est_spoilage_loss_kg, 2),
                        "Net return (INR)": round(option.costs.net_return_inr, 2),
                    }
                    for option in feasible
                ]
                st.dataframe(pd.DataFrame(display_rows), width="stretch", hide_index=True)
                if any(o.cold_hub_phone_confirmation_notice for o in feasible):
                    st.info(
                        next(o.cold_hub_phone_confirmation_notice for o in feasible if o.cold_hub_phone_confirmation_notice)
                    )
                if len(feasible) >= 2:
                    st.markdown("#### Net return comparison across routes (INR)")
                    chart_df = pd.DataFrame(
                        {
                            "Option": [
                                f"{o.target_market_name} ({'Cold Hub' if o.cold_facility_name else 'Direct'})"
                                for o in feasible
                            ],
                            "Estimated net return (INR)": [round(o.costs.net_return_inr, 2) for o in feasible],
                        }
                    ).set_index("Option")
                    st.bar_chart(chart_df)
                for option in feasible:
                    route_label = f"{option.target_market_name} ({option.cold_facility_name or 'Direct'})"
                    with st.expander(f"Rank {option.rank_order}: {route_label} — audit and warnings"):
                        st.write(f"**Distance basis:** {option.distance_basis}")
                        st.write(f"**Price basis:** {option.price_basis_type}")
                        st.write(f"**Price multiplier status:** {option.price_multiplier_status}")
                        st.write(f"**Scientific safety status:** {option.scientific_safety_status}")
                        st.write(f"**Crop calibration:** {option.calibration_status}")
                        st.write("**Safety badges:** " + "; ".join(option.safety_badges))
                        if option.warnings:
                            st.warning("; ".join(option.warnings))
                        st.json(option.weather_audit or {})
            else:
                st.warning("No dispatch option passed the engine feasibility checks.")

            if blocked:
                st.markdown("### Blocked options")
                for option in blocked:
                    st.error(
                        f"{option.target_market_name}: "
                        f"{option.rejection_reason or 'Blocked by engine feasibility checks.'}"
                    )
            st.caption(
                "The deterministic engine calculates spoilage, costs, and ranking. Distance is a "
                "proxy; weather is origin-anchored. Crop parameters and condition-price multipliers "
                "remain explicitly uncalibrated unless supported by reviewed evidence."
            )
        except Exception as render_exc:
            st.error(
                f"Optimization was saved (Run ID: {result.run_id}), but results could not be "
                f"rendered ({type(render_exc).__name__}). Check Reports & History."
            )

st.caption(
    "Direct routes only in this integration. Cold-hub dispatch requires verified facility "
    "identity, current capacity, and the engine's cold-storage eligibility gates."
)
