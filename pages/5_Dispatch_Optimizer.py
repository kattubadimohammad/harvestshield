"""Validated dispatch comparison using the existing deterministic engine."""
from __future__ import annotations

from datetime import datetime, timezone

import pandas as pd
import streamlit as st

from harvestshield.config import AppConfig
from harvestshield.db.schema import initialize_database
from harvestshield.domain.crop_registry import CropRegistry
from harvestshield.engine import (
    CostConfigInput, DispatchCandidateInput, PriceAdjustmentConfig,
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

st.title("Dispatch Optimizer")
st.write("Compare eligible dispatch options using the deterministic HarvestShield engine.")
st.warning(
    "Dispatch estimates depend on validated inputs and illustrative crop parameters. "
    "They are not guaranteed prices, returns, or food-safety outcomes."
)
st.caption(
    "This dashboard integration evaluates direct-to-market options. Cold-hub routes are "
    "excluded until verified facility identity and current capacity workflows are available."
)

config = AppConfig.from_env()
conn = None
try:
    conn = initialize_database(config.db_path)
    batch_rows = conn.execute(
        """
        SELECT batch_id, batch_label, crop_id, initial_weight_kg,
               origin_label, origin_lat, origin_lon, effective_quality_factor,
               ai_defect_severity, human_review_status
        FROM harvest_batches
        ORDER BY harvest_timestamp DESC, batch_label ASC
        """
    ).fetchall()
    market_rows = conn.execute(
        """
        SELECT market_id, market_name, latitude, longitude,
               default_commission_pct, default_cess_pct, is_verified
        FROM market_locations
        WHERE is_verified = 1
        ORDER BY state, district, market_name
        """
    ).fetchall()
finally:
    if conn is not None:
        conn.close()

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

obs_conn = None
try:
    obs_conn = initialize_database(config.db_path)
    obs_service = MandiPriceService(
        obs_conn,
        fresh_ttl_hours=config.price_fresh_ttl_days * 24,
        stale_ttl_hours=config.price_stale_ttl_days * 24,
    )
    stored_obs = obs_service.list_crop_market_observations(
        crop_id=batch_row["crop_id"],
        market_ids=[str(m["market_id"]) for m in market_rows],
        now_utc=datetime.now(timezone.utc),
    )
finally:
    if obs_conn is not None:
        obs_conn.close()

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
    action_conn = None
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
        action_conn = initialize_database(config.db_path)
        now_utc = datetime.now(timezone.utc)
        crop_entry = CropRegistry.get_active_entry(action_conn, batch_row["crop_id"])
        # Reuse the authoritative persisted-batch eligibility adapter; do not
        # reconstruct trusted quality fields independently in the page.
        batch_input = build_batch_input_from_stored_batch(
            action_conn, str(batch_row["batch_id"])
        )

        price_service = MandiPriceService(
            action_conn,
            fresh_ttl_hours=config.price_fresh_ttl_days * 24,
            stale_ttl_hours=config.price_stale_ttl_days * 24,
        )
        market_candidates = []
        excluded_markets = []
        for market_row in market_rows:
            try:
                quote = price_service.get_market_quote_input_for_optimizer(
                    market_id=market_row["market_id"],
                    crop_id=batch_row["crop_id"],
                    variety=selected_variety,
                    now_utc=now_utc,
                )
                market_candidates.append((dict(market_row), quote))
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

        price_adj = PriceAdjustmentConfig(
            tier2_multiplier=config.uncalibrated_tier2_multiplier,
            tier3_multiplier=config.uncalibrated_tier3_multiplier,
            is_calibrated=False,
        )
        result = run_dispatch_optimization(
            batch=batch_input,
            profile=crop_entry.profile,
            params=crop_entry.parameters,
            crop_param_id=crop_entry.param_id,
            candidates=candidates,
            cost_config=cost_config,
            price_adj=price_adj,
            evaluation_time=now_utc,
        )
        saved_ids = save_recommendation_run(action_conn, result)
        st.success(
            f"Optimization completed and saved. Run ID: {result.run_id} · "
            f"Saved option records: {len(saved_ids)}"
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
                    "Market": option.target_market_name,
                    "Price date": option.price_observed_at,
                    "Distance estimate (km)": round(option.est_road_distance_km, 2),
                    "Transit estimate (hours)": round(option.est_transit_hours, 2),
                    "Market price (INR/kg)": round(option.observed_base_price_inr_per_kg, 2),
                    "Arrival condition": option.spoilage.arrival_condition_tier,
                    "Marketable quantity (kg)": round(option.spoilage.est_marketable_qty_kg, 2),
                    "Estimated spoilage loss (kg)": round(option.spoilage.est_spoilage_loss_kg, 2),
                    "Estimated net return (INR)": round(option.costs.net_return_inr, 2),
                }
                for option in feasible
            ]
            st.dataframe(pd.DataFrame(display_rows), width="stretch", hide_index=True)
            if len(feasible) >= 2:
                st.markdown("#### Multi-market net return comparison (INR)")
                chart_df = pd.DataFrame(
                    {
                        "Market": [o.target_market_name for o in feasible],
                        "Estimated net return (INR)": [round(o.costs.net_return_inr, 2) for o in feasible],
                    }
                ).set_index("Market")
                st.bar_chart(chart_df)
            for option in feasible:
                with st.expander(f"Rank {option.rank_order}: {option.target_market_name} — audit and warnings"):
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
    except (ValueError, MarketPriceError, WeatherError) as exc:
        st.error(f"Optimization was not run or saved: {exc}")
    except Exception:
        st.error(
            "Optimization could not be completed. No success is claimed; check protected app logs "
            "for diagnostics."
        )
    finally:
        if action_conn is not None:
            action_conn.close()

st.caption(
    "Direct routes only in this integration. Cold-hub dispatch requires verified facility "
    "identity, current capacity, and the engine's cold-storage eligibility gates."
)
