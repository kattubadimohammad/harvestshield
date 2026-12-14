"""HarvestShield overview page — problem, architecture, and live readiness."""

from __future__ import annotations

import os

import streamlit as st

from harvestshield.authz import Permission, require_permission
from harvestshield.domain.crop_registry import CropRegistry
from harvestshield.db.connection import execute_backend_sql
from harvestshield.ui.batches import list_batches
from harvestshield.ui.auth_gate import (
    require_active_organization_context,
    require_authenticated_session,
    require_page_permission,
    resolve_ui_authorization_context,
    safe_load_ui_config,
)
from harvestshield.ui.db_session import (
    format_backend_label,
    load_ui_config,
    ui_db_session,
)

st.title("Overview")
config = safe_load_ui_config()
session = require_authenticated_session(config)
require_active_organization_context(session, config)
require_page_permission(
    config,
    session,
    Permission.OVERVIEW_REPORTS_READ,
    unavailable_message="The workspace database is temporarily unavailable. Please try again.",
)
st.write(
    "**HarvestShield** is an AI- and weather-aware post-harvest dispatch decision-support "
    "system built to help farmers and aggregators reduce perishable spoilage and choose "
    "higher-net-return markets."
)

st.markdown("### 1. The Agricultural Problem")
st.write(
    "Fresh produce loses value rapidly after harvest under high ambient heat and humidity. "
    "Smallholder farmers and FPOs often dispatch blindly to the nearest mandi without "
    "knowing whether transit heat will degrade quality, whether another verified mandi "
    "offers a better net return after transport and commission, or whether pre-cooling "
    "in a cold hub is justified."
)

st.markdown("### 2. How HarvestShield Solves It")
col_a, col_b = st.columns(2)
with col_a:
    st.markdown(
        "- **Surface AI + Human Gate:** Gemini Vision extracts structured visible observations, "
        "limitations, and uncertainty flags—never auto-applying scores without human approval.\n"
        "- **Live Context:** Fetches origin-anchored Open-Meteo hourly temperature/humidity "
        "and verified AGMARKNET 2.0 mandi modal prices with strict unit & freshness checks."
    )
with col_b:
    st.markdown(
        "- **Deterministic Spoilage & Cost Engine:** Computes VPD moisture loss, Q10 decay, "
        "and cost waterfalls in Python—never delegating math or prices to an LLM.\n"
        "- **5-Gate Cold-Hub Safety:** Evaluates facility verification, fresh capacity, "
        "chilling/freezing thresholds, humidity, and ethylene compatibility before recommending cold storage."
    )

stats = {
    "batches": 0,
    "approved": 0,
    "markets": 0,
    "runs": 0,
}
try:
    with ui_db_session(config) as conn:
        CropRegistry.seed_defaults(conn)
        scoped_actor = resolve_ui_authorization_context(conn, session)
        scoped_batches = list_batches(conn, actor=scoped_actor)
        stats["batches"] = len(scoped_batches)
        stats["approved"] = sum(
            1
            for batch in scoped_batches
            if batch["human_review_status"] in {
                "accepted_unmodified",
                "manually_overridden",
            }
        )
        stats["markets"] = int(
            conn.execute("SELECT COUNT(*) AS cnt FROM market_locations WHERE is_verified = 1").fetchone()["cnt"]
        )
        runs_row = execute_backend_sql(
            conn,
            sqlite_sql="""
            SELECT COUNT(DISTINCT run_id) AS cnt
            FROM dispatch_recommendations
            WHERE organization_id = ?
            """,
            postgres_sql="""
            SELECT COUNT(DISTINCT run_id) AS cnt
            FROM dispatch_recommendations
            WHERE organization_id = %s
            """,
            params=(scoped_actor.organization_id,),
        ).fetchone()
        stats["runs"] = int(runs_row["cnt"])
except PermissionError as exc:
    st.error(str(exc))
    st.stop()
except Exception as exc:
    st.warning(f"Workspace metrics are temporarily unavailable ({type(exc).__name__}).")

st.markdown("### 3. Live Workspace Readiness")
m1, m2, m3, m4 = st.columns(4)
m1.metric("Registered batches", stats["batches"])
m2.metric("Human-approved batches", stats["approved"])
m3.metric("Verified mandis", stats["markets"])
m4.metric("Saved dispatch runs", stats["runs"])

gemini_configured = bool(getattr(config, "gemini_api_key", None))
if not gemini_configured:
    try:
        gemini_configured = bool(str(st.secrets.get("GEMINI_API_KEY", "")).strip())
    except Exception:
        gemini_configured = False

gemini_model = getattr(config, "gemini_model_name", None)
if not gemini_model:
    gemini_model = os.environ.get("HARVESTSHIELD_GEMINI_MODEL", "").strip() or None
model_label = f"`{gemini_model}`" if gemini_model else "`default / unavailable`"

st.caption(
    f"Database: `{format_backend_label(config)}` · "
    f"Vision model: {model_label} · "
    f"Gemini key configured: `{'Yes' if gemini_configured else 'No'}` · "
    "Public page load does not invoke external APIs."
)

st.info(
    "Start with **Register Batch** in the sidebar, or open **Demo Walkthrough** for an "
    "interactive, zero-API simulation using clearly labelled fictional inputs."
)

st.markdown("### 4. Recommended Live Workflow")
st.markdown(
    "1. **Register Batch** — record crop, harvest time, quantity, and origin.\n"
    "2. **Quality Assessment** — upload a produce image for Gemini surface inspection.\n"
    "3. **Human Review** — authenticated reviewer accepts, overrides, or rejects the AI proposal.\n"
    "4. **Market & Weather** — verify AGMARKNET mandis and fetch origin weather & mandi prices.\n"
    "5. **Dispatch Optimizer** — compare direct dispatch vs. cold-hub routing when all gates pass.\n"
    "6. **Reports & History** — inspect audit trails, AI vs. human diffs, and export CSVs."
)
