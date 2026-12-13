"""Administrative user and organization membership management."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from harvestshield.auth import activate_user, create_user, deactivate_user
from harvestshield.authz import (
    ORGANIZATION_ROLES,
    ROLE_PERMISSIONS,
    Permission,
    Role,
    assign_organization_role,
    has_permission,
    list_memberships_for_management,
    list_organizations_for_management,
    list_users_for_management,
    require_permission,
    revoke_organization_role,
)
from harvestshield.ui.auth_gate import (
    require_active_organization_context,
    require_authenticated_session,
    resolve_ui_authorization_context,
)
from harvestshield.ui.db_session import load_ui_config, ui_db_session

st.title("User Administration")
st.caption("Manage user accounts and organization roles. Authentication secrets are never displayed.")

config = load_ui_config()
session = require_authenticated_session(config)
require_active_organization_context(
    session,
    config,
    allow_platform_admin=True,
)
try:
    with ui_db_session(config) as auth_conn:
        actor = resolve_ui_authorization_context(auth_conn, session)
        actor = require_permission(actor, Permission.USER_MANAGE, conn=auth_conn)
except PermissionError:
    st.error("You are not authorized to manage users and organization roles.")
    st.stop()

notice = st.session_state.pop("user_admin_notice", None)
if notice:
    st.success(notice)

try:
    with ui_db_session(config) as read_conn:
        users = list_users_for_management(read_conn, actor=actor)
        organizations = list_organizations_for_management(read_conn, actor=actor)
except Exception:
    st.error("Administration data is temporarily unavailable.")
    st.stop()

if not organizations:
    st.info("No organization is available for this account.")
    st.stop()

org_by_id = {str(org["org_id"]): org for org in organizations}
org_ids = list(org_by_id)
if actor.is_platform_admin:
    selected_org_id = st.selectbox(
        "Organization",
        options=org_ids,
        format_func=lambda org_id: str(org_by_id[org_id]["name"]),
        key="user_admin_org",
    )
else:
    selected_org_id = org_ids[0]
    st.markdown(f"**Organization:** {org_by_id[selected_org_id]['name']}")

try:
    with ui_db_session(config) as membership_conn:
        memberships = list_memberships_for_management(
            membership_conn, actor=actor, organization_id=selected_org_id
        )
except Exception:
    st.error("Organization memberships are temporarily unavailable.")
    st.stop()

org_frame = pd.DataFrame(
    [
        {
            "Organization": org["name"],
            "Slug": org["slug"],
            "Status": org["status"].title(),
            "Created": org["created_at"],
        }
        for org in organizations
    ],
    columns=["Organization", "Slug", "Status", "Created"],
)

membership_frame = pd.DataFrame(
    [
        {
            "Username": membership["username"],
            "Organization": membership["organization_name"],
            "Role": Role(str(membership["role"])).name.replace("_", " ").title(),
            "Status": str(membership["status"]).title(),
            "Granted by": membership["granted_by"] or "—",
            "Created": membership["created_at"],
        }
        for membership in memberships
    ],
    columns=["Username", "Organization", "Role", "Status", "Granted by", "Created"],
)

st.subheader("Organizations")
st.dataframe(org_frame, hide_index=True, width="stretch")
st.caption("Organization creation and suspension are not available in this interface.")

st.subheader("Organization memberships")
st.dataframe(membership_frame, hide_index=True, width="stretch")

with st.expander("Organization roles and permissions"):
    descriptions = {
        Role.ORG_ADMIN: "Manages users and memberships for this organization.",
        Role.FPO_MANAGER: "Coordinates operational workflows and dispatch.",
        Role.OPERATOR: "Registers batches, assesses quality, and runs dispatch.",
        Role.HUMAN_REVIEWER: "Reviews and decides on AI quality assessments.",
        Role.VIEWER: "Reads overview reports and audit events.",
    }
    for role in sorted(ORGANIZATION_ROLES, key=lambda value: value.value):
        grants = ", ".join(
            permission.value.replace("_", " ") for permission in sorted(
                ROLE_PERMISSIONS[role], key=lambda value: value.value
            )
        )
        st.markdown(f"**{role.name.replace('_', ' ').title()}** — {descriptions[role]}")
        st.caption(f"Permissions: {grants}")

st.divider()
left, right = st.columns(2)

with left:
    st.subheader("Create user")
    with st.form("create_user_form", clear_on_submit=True):
        display_name = st.text_input("Display name")
        username = st.text_input("Username")
        password = st.text_input("Temporary password", type="password")
        password_confirm = st.text_input("Confirm password", type="password")
        create_submitted = st.form_submit_button("Create user", type="primary")
    if create_submitted:
        if password != password_confirm:
            st.error("The password entries do not match.")
        else:
            try:
                with ui_db_session(config) as write_conn:
                    fresh_actor = resolve_ui_authorization_context(write_conn, session)
                    create_user(
                        write_conn,
                        actor=fresh_actor,
                        username=username,
                        display_name=display_name,
                        password=password,
                    )
                st.session_state["user_admin_notice"] = "User created."
                st.rerun()
            except PermissionError:
                st.error("You are not authorized to create users.")
            except ValueError as exc:
                if "Username" in str(exc) or "Display name" in str(exc) or "password" in str(exc).lower():
                    st.error(str(exc))
                else:
                    st.error("The user could not be created.")
            except Exception:
                st.error("The user could not be created. Check whether the username is already in use.")

    st.subheader("Assign or change an organization role")
    assignable_users = [
        user for user in users
        if user["is_active"] and not user["is_admin"] and user["user_id"] != actor.user_id
    ]
    if not assignable_users:
        st.info("No eligible active users are available for role assignment.")
    else:
        users_by_id = {str(user["user_id"]): user for user in assignable_users}
        with st.form("assign_role_form"):
            target_user_id = st.selectbox(
                "User",
                options=list(users_by_id),
                format_func=lambda user_id: (
                    f"{users_by_id[user_id]['display_name']} (@{users_by_id[user_id]['username']})"
                ),
            )
            chosen_role = st.selectbox(
                "Role",
                options=sorted(ORGANIZATION_ROLES, key=lambda value: value.value),
                format_func=lambda role: role.name.replace("_", " ").title(),
            )
            assign_submitted = st.form_submit_button("Save role")
        if assign_submitted:
            try:
                with ui_db_session(config) as write_conn:
                    fresh_actor = resolve_ui_authorization_context(write_conn, session)
                    assign_organization_role(
                        write_conn,
                        actor=fresh_actor,
                        target_user_id=target_user_id,
                        organization_id=selected_org_id,
                        role=chosen_role,
                    )
                st.session_state["user_admin_notice"] = "Organization role saved."
                st.rerun()
            except PermissionError:
                st.error("The role change is not authorized or would remove the last organization administrator.")
            except Exception:
                st.error("The organization role could not be saved.")

with right:
    st.subheader("User accounts")
    if not actor.is_platform_admin:
        st.caption(
            "Showing accounts belonging to this organization only. "
            "New users created here start with Viewer access in this organization."
        )
    users_frame = pd.DataFrame(
        [
            {
                "Username": user["username"],
                "Display name": user["display_name"],
                "Account": "Platform administrator" if user["is_admin"] else "User",
                "Status": "Active" if user["is_active"] else "Inactive",
                "Created": user["created_at"],
            }
            for user in users
        ],
        columns=["Username", "Display name", "Account", "Status", "Created"],
    )
    st.dataframe(users_frame, hide_index=True, width="stretch")

    inactive_users = [user for user in users if not user["is_active"]]
    if inactive_users:
        inactive_by_id = {str(user["user_id"]): user for user in inactive_users}
        with st.form("activate_user_form"):
            activate_id = st.selectbox(
                "Inactive user",
                options=list(inactive_by_id),
                format_func=lambda user_id: f"@{inactive_by_id[user_id]['username']}",
            )
            activate_submitted = st.form_submit_button("Activate user")
        if activate_submitted:
            try:
                with ui_db_session(config) as write_conn:
                    fresh_actor = resolve_ui_authorization_context(write_conn, session)
                    activate_user(write_conn, activate_id, actor=fresh_actor)
                st.session_state["user_admin_notice"] = "User activated. They must sign in again."
                st.rerun()
            except PermissionError:
                st.error("You are not authorized to activate this account.")
            except Exception:
                st.error("The user could not be activated.")

    can_deactivate = has_permission(actor, Permission.USER_DEACTIVATE)
    if can_deactivate:
        deactivatable = [
            user for user in users
            if user["is_active"]
            and user["user_id"] != actor.user_id
            and (not user["is_admin"] or actor.is_platform_admin)
        ]
        if deactivatable:
            deactivate_by_id = {str(user["user_id"]): user for user in deactivatable}
            with st.form("deactivate_user_form"):
                deactivate_id = st.selectbox(
                    "Active user",
                    options=list(deactivate_by_id),
                    format_func=lambda user_id: f"@{deactivate_by_id[user_id]['username']}",
                )
                confirm_deactivate = st.checkbox("I confirm this user should be deactivated.")
                deactivate_submitted = st.form_submit_button("Deactivate user")
            if deactivate_submitted:
                if not confirm_deactivate:
                    st.error("Confirm the deactivation before continuing.")
                else:
                    try:
                        with ui_db_session(config) as write_conn:
                            fresh_actor = resolve_ui_authorization_context(write_conn, session)
                            deactivate_user(write_conn, deactivate_id, actor=fresh_actor)
                        st.session_state["user_admin_notice"] = "User deactivated; active sessions were revoked."
                        st.rerun()
                    except PermissionError:
                        st.error("The deactivation is not authorized or would remove the last organization administrator.")
                    except Exception:
                        st.error("The user could not be deactivated.")

    revocable = [
        membership for membership in memberships
        if membership["status"] == "active" and membership["user_id"] != actor.user_id
    ]
    if revocable:
        st.subheader("Revoke an organization membership")
        membership_by_id = {
            str(index): membership for index, membership in enumerate(revocable)
        }
        with st.form("revoke_membership_form"):
            revoke_id = st.selectbox(
                "Membership",
                options=list(membership_by_id),
                format_func=lambda membership_id: (
                    f"@{membership_by_id[membership_id]['username']} · "
                    f"{str(membership_by_id[membership_id]['role']).replace('_', ' ').title()}"
                ),
            )
            confirm_revoke = st.checkbox("I confirm this membership should be revoked.")
            revoke_submitted = st.form_submit_button("Revoke membership")
        if revoke_submitted:
            if not confirm_revoke:
                st.error("Confirm the membership revocation before continuing.")
            else:
                membership = membership_by_id[revoke_id]
                try:
                    with ui_db_session(config) as write_conn:
                        fresh_actor = resolve_ui_authorization_context(write_conn, session)
                        revoke_organization_role(
                            write_conn,
                            actor=fresh_actor,
                            target_user_id=str(membership["user_id"]),
                            organization_id=selected_org_id,
                        )
                    st.session_state["user_admin_notice"] = "Organization membership revoked."
                    st.rerun()
                except PermissionError:
                    st.error("The revocation is not authorized or would remove the last organization administrator.")
                except Exception:
                    st.error("The organization membership could not be revoked.")
