"""Market and origin-weather intelligence for a registered harvest batch.

External requests run only after an explicit button click. Source observations
and their limitations are displayed without imputing missing values.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pandas as pd
import streamlit as st

from harvestshield.config import AppConfig
from harvestshield.db.schema import initialize_database
from harvestshield.integrations.market_prices import AgmarknetV2Client, MandiPriceService
from harvestshield.integrations.market_prices.exceptions import MarketPriceError
from harvestshield.integrations.market_prices.market_registry import (
    verify_and_configure_kolar_market,
)
from harvestshield.integrations.weather import (
    OpenMeteoClient,
    WeatherError,
    get_weather_for_origin,
)

st.title("Market & Weather")
st.write("Review mandi price observations and origin-anchored weather for a registered batch.")
st.caption(
    "Mandi modal prices are dated market observations, not guaranteed sale prices. "
    "Origin weather is a proxy for the harvest location, not route-wide weather telemetry."
)

config = AppConfig.from_env()
conn = None
try:
    conn = initialize_database(config.db_path)
    batches = conn.execute(
        """
        SELECT batch_id, batch_label, crop_id, origin_label, origin_lat, origin_lon,
               harvest_timestamp, initial_weight_kg
        FROM harvest_batches
        ORDER BY harvest_timestamp DESC
        """
    ).fetchall()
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
finally:
    if conn is not None:
        conn.close()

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
    weather_conn = None
    try:
        weather_conn = initialize_database(config.db_path)
        result, warnings = get_weather_for_origin(
            conn=weather_conn,
            client=OpenMeteoClient(),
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
    finally:
        if weather_conn is not None:
            weather_conn.close()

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
        market_conn = None
        try:
            market_conn = initialize_database(config.db_path)
            configured = verify_and_configure_kolar_market(
                market_conn, AgmarknetV2Client()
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
        finally:
            if market_conn is not None:
                market_conn.close()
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
    if st.button("Fetch last-week mandi prices", width="stretch"):
        price_conn = None
        try:
            price_conn = initialize_database(config.db_path)
            service = MandiPriceService(
                price_conn,
                agmarknet_v2_client=AgmarknetV2Client(),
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
        finally:
            if price_conn is not None:
                price_conn.close()

st.caption(
    "These observations provide decision context only. The dispatch optimizer must still "
    "validate source freshness, market verification, quality review and all required safety gates."
)
