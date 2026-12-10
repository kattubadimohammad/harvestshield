"""Market and origin-weather intelligence for a registered harvest batch.

External requests run only after an explicit button click. Source observations
and their limitations are displayed without imputing missing values.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pandas as pd
import streamlit as st

from harvestshield.authz import Permission, require_permission
from harvestshield.integrations.market_prices import AgmarknetV2Client, MandiPriceService
from harvestshield.integrations.market_prices.exceptions import MarketPriceError
from harvestshield.integrations.market_prices.market_registry import (
    verify_and_configure_kolar_market,
    verify_and_register_market,
)
from harvestshield.integrations.weather import (
    OpenMeteoClient,
    WeatherError,
    get_weather_for_origin,
)
from harvestshield.ui.auth_gate import (
    require_active_organization_context,
    require_authenticated_session,
    resolve_ui_authorization_context,
)
from harvestshield.ui.db_session import load_ui_config, ui_db_session
from harvestshield.ui.batches import list_batches
from harvestshield.ui.workflow_stepper import render_workflow_stepper

st.title("Market & Weather")
config = load_ui_config()
session = require_authenticated_session(config)
require_active_organization_context(session, config)
try:
    with ui_db_session(config) as auth_conn:
        actor = resolve_ui_authorization_context(auth_conn, session)
        require_permission(actor, Permission.MARKET_WEATHER_FETCH, conn=auth_conn)
except PermissionError as exc:
    st.error(str(exc))
    st.stop()
render_workflow_stepper("market")
st.write("Review mandi price observations and origin-anchored weather for a registered batch.")
st.caption(
    "Mandi modal prices are dated market observations, not guaranteed sale prices. "
    "Origin weather is a proxy for the harvest location, not route-wide weather telemetry."
)

try:
    with ui_db_session(config) as conn:
        actor = resolve_ui_authorization_context(conn, session)
        batches = [
            {
                "batch_id": row["batch_id"],
                "batch_label": row["batch_label"],
                "crop_id": row["crop_id"],
                "origin_label": row["origin_label"],
                "origin_lat": row["origin_lat"],
                "origin_lon": row["origin_lon"],
                "harvest_timestamp": row["harvest_timestamp"],
                "initial_weight_kg": row["initial_weight_kg"],
            }
            for row in list_batches(conn, actor=actor)
        ]
        markets = conn.execute(
            """
            SELECT market_id, market_name, agmarknet_market_name, district, state,
                   latitude, longitude
            FROM market_locations
            WHERE is_verified = 1
            ORDER BY state, district, market_name
            """
        ).fetchall()
except Exception:
    st.error("Market and weather records could not be loaded. Please refresh and try again.")
    batches = []
    markets = []

if not batches:
    st.info("Register a harvest batch first to retrieve weather for its recorded origin.")
    st.stop()

batch_labels = {
    f"{row['batch_label']} · {row['crop_id']} · {row['batch_id'][:8]}": row
    for row in batches
}
selected_label = st.selectbox("Select registered batch", list(batch_labels))
batch = batch_labels[selected_label]

st.markdown("### Origin weather")
st.write(
    f"**Origin:** {batch['origin_label']}  ·  "
    f"**Coordinates:** {batch['origin_lat']:.4f}, {batch['origin_lon']:.4f}"
)
st.write("Fetch an hourly temperature and relative-humidity forecast for this origin.")
if st.button("Fetch origin weather", type="primary", width="stretch"):
    try:
        with ui_db_session(config) as weather_conn:
            result, warnings = get_weather_for_origin(
                conn=weather_conn,
                client=OpenMeteoClient(),
                actor=resolve_ui_authorization_context(weather_conn, session),
                latitude=float(batch["origin_lat"]),
                longitude=float(batch["origin_lon"]),
                now_utc=datetime.now(timezone.utc),
                batch_id=batch["batch_id"],
                fresh_ttl_hours=config.weather_fresh_ttl_hours,
                stale_ttl_hours=config.weather_stale_ttl_hours,
            )
        st.success(
            "Weather loaded from Open-Meteo."
            if result.freshness_status == "live"
            else f"Weather loaded from cache ({result.freshness_status})."
        )
        st.caption(
            f"Source: Open-Meteo · Fetched: {result.fetched_at.isoformat()} · "
            f"Status: {result.freshness_status} · "
            "Scope: origin-anchored proxy, not route-wide."
        )
        if warnings:
            st.warning("Weather warnings: " + ", ".join(warnings))
        weather_rows = [
            {
                "Forecast hour (UTC)": point.forecast_hour_utc.isoformat(),
                "Temperature (°C)": point.temperature_2m_c,
                "Relative humidity (%)": point.relative_humidity_pct,
            }
            for point in result.observations
        ]
        st.dataframe(pd.DataFrame(weather_rows), width="stretch", hide_index=True)
    except WeatherError as exc:
        st.warning(f"Weather is unavailable: {exc}")
    except Exception:
        st.error("Weather could not be retrieved. No weather values have been assumed.")

st.divider()
st.markdown("### Mandi price observations")
if not markets:
    st.info(
        "No verified mandi markets are configured in this database yet. "
        "You can verify Kolar APMC against the live AGMARKNET state/market/commodity "
        "catalogue before adding it to this database."
    )
    st.caption(
        "Kolar APMC is the initial configured market. Its map point is an approximate "
        "Kolar market-area reference used for distance estimates, not a surveyed gate coordinate."
    )
    if st.button("Verify and configure Kolar APMC", type="primary"):
        try:
            with ui_db_session(config) as market_conn:
                configured = verify_and_configure_kolar_market(
                    market_conn, AgmarknetV2Client(),
                    actor=resolve_ui_authorization_context(market_conn, session),
                )
            st.success(
                f"{configured.market_name} verified in the live AGMARKNET catalogue "
                f"(market ID {configured.agmarknet_market_id}) and saved."
            )
            st.rerun()
        except MarketPriceError as exc:
            st.warning(f"AGMARKNET market verification is unavailable: {exc}")
        except ValueError as exc:
            st.error(f"Market configuration was rejected: {exc}")
        except Exception:
            st.error(
                "Kolar APMC could not be configured. No unverified market was saved."
            )
else:
    market_labels = {
        f"{row['market_name']} · {row['district']}, {row['state']}": row
        for row in markets
    }
    market_label = st.selectbox("Select verified mandi market", list(market_labels))
    market = market_labels[market_label]
    st.caption(
        "AGMARKNET 2.0 public last-week endpoint. Values marked NR or missing by the "
        "source are omitted, never replaced. Grade is reported as 'Not reported' by this endpoint."
    )
    if market["market_id"] == "kolar_apmc":
        st.caption(
            "Location accuracy: approximate Kolar market-area reference point; "
            "do not interpret optimizer distance as surveyed gate-to-gate distance."
        )
    if st.button("Fetch last-week mandi prices (selected market)", width="stretch"):
        try:
            with ui_db_session(config) as price_conn:
                ag_client = AgmarknetV2Client()
                service = MandiPriceService(
                    price_conn,
                    actor=resolve_ui_authorization_context(price_conn, session),
                    agmarknet_v2_client=ag_client,
                    fresh_ttl_hours=config.price_fresh_ttl_days * 24,
                    stale_ttl_hours=config.price_stale_ttl_days * 24,
                )
                prices = service.fetch_and_store_agmarknet_v2_prices(
                    crop_id=batch["crop_id"],
                    market_id=market["market_id"],
                )
            if not prices:
                st.warning(
                    "AGMARKNET returned no usable numeric observations for this crop and market. "
                    "No price has been imputed."
                )
                for note in ag_client.last_fetch_notes:
                    st.caption(note)
            else:
                st.success(f"Retrieved and saved {len(prices)} source observation(s).")
                st.caption(
                    "Source: AGMARKNET 2.0 · Original unit: Rs./Quintal · "
                    "Normalized unit: INR/kg · Grade: Not reported."
                )
                price_rows = [
                    {
                        "Arrival date": item.arrival_date_iso,
                        "Variety": item.variety,
                        "Modal price (Rs./Quintal)": item.modal_price_inr_per_quintal,
                        "Modal price (INR/kg)": item.modal_price_inr_per_kg,
                        "Fetched at (UTC)": item.fetch_timestamp_utc.astimezone(timezone.utc).isoformat(),
                    }
                    for item in prices
                ]
                st.dataframe(pd.DataFrame(price_rows), width="stretch", hide_index=True)
        except MarketPriceError as exc:
            st.warning(f"Mandi prices are unavailable: {exc}")
        except Exception:
            st.error("Mandi prices could not be retrieved. No price has been assumed.")

    if len(markets) > 1 and st.button("Fetch last-week prices for ALL verified markets", width="stretch"):
        try:
            with ui_db_session(config) as all_conn:
                ag_client = AgmarknetV2Client()
                service = MandiPriceService(
                    all_conn,
                    actor=resolve_ui_authorization_context(all_conn, session),
                    agmarknet_v2_client=ag_client,
                    fresh_ttl_hours=config.price_fresh_ttl_days * 24,
                    stale_ttl_hours=config.price_stale_ttl_days * 24,
                )
                total_saved = 0
                for m_row in markets:
                    try:
                        fetched = service.fetch_and_store_agmarknet_v2_prices(
                            crop_id=batch["crop_id"],
                            market_id=m_row["market_id"],
                        )
                        total_saved += len(fetched)
                        if fetched:
                            st.write(f"• {m_row['market_name']}: {len(fetched)} observation(s) saved.")
                        else:
                            detail = "; ".join(ag_client.last_fetch_notes) or "no usable prices reported"
                            st.info(f"• {m_row['market_name']}: 0 observations saved ({detail}).")
                    except MarketPriceError as exc:
                        st.warning(f"• {m_row['market_name']}: unavailable ({exc})")
                if total_saved:
                    st.success(f"Saved {total_saved} total observation(s) across verified markets.")
        except Exception:
            st.error("Multi-market price fetch could not be completed.")

    # Stored multi-market comparison for the selected crop
    with ui_db_session(config) as obs_conn:
        obs_service = MandiPriceService(
            obs_conn,
            fresh_ttl_hours=config.price_fresh_ttl_days * 24,
            stale_ttl_hours=config.price_stale_ttl_days * 24,
        )
        stored_obs = obs_service.list_crop_market_observations(
            crop_id=batch["crop_id"],
            now_utc=datetime.now(timezone.utc),
        )

    if stored_obs:
        st.markdown("#### Stored multi-market price comparison")
        st.caption(
            "Latest persisted AGMARKNET observation per verified market and variety. "
            "Fresh/usable records are eligible for dispatch; stale records are historical only."
        )
        comp_df = pd.DataFrame(
            [
                {
                    "Market": row["market_name"],
                    "District / State": f"{row['district']}, {row['state']}",
                    "Variety": row["variety"],
                    "Grade": row["grade"],
                    "Arrival date": row["arrival_date"],
                    "Freshness": row["freshness_status"],
                    "Price status": "Historical (stale)" if row["is_historical"] else "Current / Usable",
                    "Modal (Rs./Quintal)": row["modal_price_inr_per_quintal"],
                    "Modal (INR/kg)": row["modal_price_inr_per_kg"],
                    "Source": row["source_name"],
                }
                for row in stored_obs
            ]
        )
        st.dataframe(comp_df, width="stretch", hide_index=True)

with st.expander("Verify & add another AGMARKNET market"):
    st.caption(
        "Every market must match the live AGMARKNET 2.0 catalogue exactly. "
        "Coordinates are never invented—enter verified market-area coordinates."
    )
    if st.button("Load live AGMARKNET market catalogue"):
        try:
            catalogue = AgmarknetV2Client().fetch_filter_catalogue()
            st.session_state["agmarknet_catalogue"] = catalogue
            st.success(
                f"Loaded {len(catalogue.get('market_data', []))} markets across "
                f"{len(catalogue.get('state_data', []))} states."
            )
        except MarketPriceError as exc:
            st.warning(f"AGMARKNET catalogue unavailable: {exc}")

    catalogue = st.session_state.get("agmarknet_catalogue")
    default_state = "Karnataka"
    default_market = ""
    default_district = ""
    if isinstance(catalogue, dict):
        states = sorted(
            {str(r.get("state_name", "")).strip() for r in catalogue.get("state_data", []) if r.get("state_name")}
        )
        if states:
            default_state = st.selectbox(
                "AGMARKNET State",
                states,
                index=states.index("Karnataka") if "Karnataka" in states else 0,
                key="add_mkt_state_select",
            )
            state_row = next(
                (r for r in catalogue.get("state_data", []) if str(r.get("state_name", "")).strip() == default_state),
                None,
            )
            state_id = str(state_row.get("state_id")) if state_row else None
            mkt_rows = [
                r for r in catalogue.get("market_data", [])
                if str(r.get("state_id")) == state_id
                and str(r.get("mkt_name", "")).casefold() != "all markets"
            ]
            mkt_names = sorted({str(r.get("mkt_name", "")).strip() for r in mkt_rows if r.get("mkt_name")})
            if mkt_names:
                default_market = st.selectbox("AGMARKNET Market", mkt_names, key="add_mkt_name_select")
                chosen_mkt = next((r for r in mkt_rows if str(r.get("mkt_name", "")).strip() == default_market), None)
                if chosen_mkt:
                    dist_row = next(
                        (d for d in catalogue.get("district_data", []) if str(d.get("id")) == str(chosen_mkt.get("district_id"))),
                        None,
                    )
                    if dist_row:
                        default_district = str(dist_row.get("district_name") or "").strip()

    with st.form("add_verified_market_form"):
        m_state = st.text_input("State (exact AGMARKNET name)", value=default_state)
        m_name = st.text_input("Market name (exact AGMARKNET name)", value=default_market)
        m_district = st.text_input("District", value=default_district)
        m_id = st.text_input(
            "Local market ID slug",
            value=default_market.lower().replace(" ", "_").replace("(", "").replace(")", "") if default_market else "",
            placeholder="e.g. bengaluru_apmc",
        )
        c_lat, c_lon = st.columns(2)
        m_lat = c_lat.number_input("Verified latitude", min_value=-90.0, max_value=90.0, value=12.9716, format="%.6f")
        m_lon = c_lon.number_input("Verified longitude", min_value=-180.0, max_value=180.0, value=77.5946, format="%.6f")
        c_comm, c_cess = st.columns(2)
        m_comm = c_comm.number_input("Commission (%)", min_value=0.0, max_value=100.0, value=0.0, step=0.5)
        m_cess = c_cess.number_input("Cess (%)", min_value=0.0, max_value=100.0, value=0.0, step=0.5)
        add_submitted = st.form_submit_button("Verify & save market")

    if add_submitted:
        try:
            with ui_db_session(config) as add_conn:
                res = verify_and_register_market(
                    add_conn,
                    AgmarknetV2Client(),
                    actor=resolve_ui_authorization_context(add_conn, session),
                    market_id=m_id,
                    market_name=m_name,
                    state_name=m_state,
                    district_name=m_district,
                    latitude=float(m_lat),
                    longitude=float(m_lon),
                    default_commission_pct=float(m_comm),
                    default_cess_pct=float(m_cess),
                )
            st.success(
                f"{res.market_name} verified in live AGMARKNET catalogue "
                f"(ID {res.agmarknet_market_id}) and saved."
            )
            st.rerun()
        except (MarketPriceError, ValueError) as exc:
            st.error(f"Market verification failed: {exc}")
        except Exception:
            st.error("Market could not be saved. No unverified market was added.")

st.caption(
    "These observations provide decision context only. The dispatch optimizer must still "
    "validate source freshness, market verification, quality review and all required safety gates."
)
