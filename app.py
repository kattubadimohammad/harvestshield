"""HarvestShield Streamlit entry point — M6 dashboard application shell."""

from __future__ import annotations

import sys
from pathlib import Path

_SRC_DIR = str(Path(__file__).resolve().parent / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

import streamlit as st

from harvestshield.authz import Permission, has_permission
from harvestshield.ui.auth_gate import (
    authenticated_navigation_scope,
    get_authenticated_session_if_present,
    is_public_demo_enabled,
    require_active_organization_context,
    render_authenticated_sidebar,
    render_login_form,
    require_authenticated_session,
    safe_load_ui_config,
)
from harvestshield.ui.db_session import load_ui_config

st.set_page_config(
    page_title="HarvestShield",
    page_icon="🌾",
    layout="wide",
    initial_sidebar_state="expanded",
)

overview = st.Page("pages/1_Overview.py", title="Overview", icon=":material/dashboard:", default=True)
register = st.Page("pages/2_Register_Batch.py", title="Register Batch", icon=":material/add_box:")
quality = st.Page("pages/3_Quality_Assessment.py", title="Quality Assessment", icon=":material/health_and_safety:")
review = st.Page("pages/7_Human_Review.py", title="Human Review", icon=":material/fact_check:")
market = st.Page("pages/4_Market_Weather.py", title="Market & Weather", icon=":material/cloud:")
optimizer = st.Page("pages/5_Dispatch_Optimizer.py", title="Dispatch Optimizer", icon=":material/route:")
history = st.Page("pages/6_Reports_History.py", title="Reports & History", icon=":material/assessment:")
demo = st.Page("pages/8_Demo_Walkthrough.py", title="Demo Walkthrough", icon=":material/slideshow:")
user_administration = st.Page(
    "pages/9_User_Administration.py",
    title="User Administration",
    icon=":material/manage_accounts:",
)

st.title("🌾 HarvestShield")
st.caption("Save More of Every Harvest. Make Smarter Market Decisions. Reduce Food Loss.")

config = safe_load_ui_config()
session = get_authenticated_session_if_present(config)

if session is None:
    if is_public_demo_enabled():
        with st.sidebar:
            render_login_form(config, key_prefix="sidebar_login")
        demo_nav = st.navigation({"Demo": [demo]})
        demo_nav.run()
    else:
        require_authenticated_session(config)
else:
    render_authenticated_sidebar(session, config)
    actor = require_active_organization_context(
        session,
        config,
        allow_platform_admin=True,
        allow_missing_organization=True,
    )
    administration_pages = (
        [user_administration]
        if has_permission(actor, Permission.USER_MANAGE)
        else []
    )
    if actor.organization_id is not None:
        navigation_pages = {
            "Workspace": [overview, register, quality, review],
            "Intelligence": [market, optimizer],
            "Records": [history],
            "Demo": [demo],
        }
    else:
        navigation_pages = {"Demo": [demo]}
    if administration_pages:
        navigation_pages["Administration"] = administration_pages
    navigation = st.navigation(navigation_pages)
    with authenticated_navigation_scope(session, actor.organization_id):
        navigation.run()
