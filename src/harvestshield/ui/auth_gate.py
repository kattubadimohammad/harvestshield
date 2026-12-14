"""Centralized Streamlit authentication gate backed by Argon2id and DB sessions."""

from __future__ import annotations

import contextvars
import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import streamlit as st

from harvestshield.auth.models import AuthenticatedSession
from harvestshield.auth.service import authenticate_user, revoke_session, validate_session
from harvestshield.authz import (
    AuthorizationContext,
    Permission,
    list_active_organization_choices,
    require_organization_scope,
    require_permission,
    resolve_authorization_context,
)
from harvestshield.config import AppConfig, ProductionConfigError
from harvestshield.ui.db_session import load_ui_config, ui_db_session

SESSION_TOKEN_STATE_KEY = "auth_session_token"
ACTIVE_ORGANIZATION_REQUEST_KEY = "active_organization_request"
ACTIVE_ORGANIZATION_SESSION_KEY = "active_organization_session_id"
_TRUTHY_FLAGS: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_ACTIVE_RERUN_SESSION: contextvars.ContextVar[AuthenticatedSession | None] = (
    contextvars.ContextVar("harvestshield_active_rerun_session", default=None)
)
_ACTIVE_RERUN_ORGANIZATION: contextvars.ContextVar[
    tuple[str, str | None] | None
] = contextvars.ContextVar("harvestshield_active_rerun_organization", default=None)


def is_public_demo_enabled() -> bool:
    """Return True only when HARVESTSHIELD_PUBLIC_DEMO is explicitly enabled."""
    raw = os.environ.get("HARVESTSHIELD_PUBLIC_DEMO", "").strip().lower()
    if not raw:
        try:
            raw = str(st.secrets.get("HARVESTSHIELD_PUBLIC_DEMO", "")).strip().lower()
        except Exception:
            raw = ""
    return raw in _TRUTHY_FLAGS


def _clear_auth_session_state() -> None:
    for key in (
        SESSION_TOKEN_STATE_KEY,
        "auth_session",
        "agmarknet_catalogue",
        ACTIVE_ORGANIZATION_REQUEST_KEY,
        ACTIVE_ORGANIZATION_SESSION_KEY,
    ):
        st.session_state.pop(key, None)
    for key in list(st.session_state.keys()):
        if str(key).startswith("active_organization_widget_"):
            st.session_state.pop(key, None)


def _clear_active_organization_selection(*, clear_session_binding: bool = True) -> None:
    st.session_state.pop(ACTIVE_ORGANIZATION_REQUEST_KEY, None)
    if clear_session_binding:
        st.session_state.pop(ACTIVE_ORGANIZATION_SESSION_KEY, None)
    for key in list(st.session_state.keys()):
        if str(key).startswith("active_organization_widget_"):
            st.session_state.pop(key, None)


def _bind_organization_selection(session: AuthenticatedSession) -> None:
    bound_session_id = st.session_state.get(ACTIVE_ORGANIZATION_SESSION_KEY)
    if bound_session_id != session.session_id:
        _clear_active_organization_selection()
        st.session_state[ACTIVE_ORGANIZATION_SESSION_KEY] = session.session_id


def get_authenticated_session_if_present(
    config: AppConfig | None = None,
) -> AuthenticatedSession | None:
    """Validate the current Streamlit session token once per rerun without rendering UI."""
    scoped = _ACTIVE_RERUN_SESSION.get()
    if scoped is not None:
        return scoped

    raw_token = st.session_state.get(SESSION_TOKEN_STATE_KEY)
    if not isinstance(raw_token, str) or not raw_token.strip():
        return None

    resolved_cfg = config or load_ui_config()
    try:
        with ui_db_session(resolved_cfg) as conn:
            validation = validate_session(conn, raw_token)
    except Exception:
        _clear_auth_session_state()
        return None

    if not validation.valid or validation.session is None or validation.user is None:
        _clear_auth_session_state()
        return None
    if not validation.user.is_active:
        _clear_auth_session_state()
        return None

    return validation.session


@contextmanager
def authenticated_navigation_scope(
    session: AuthenticatedSession,
    organization_id: str | None = None,
) -> Iterator[None]:
    """Share validated session and organization selection across one navigation rerun."""
    token = _ACTIVE_RERUN_SESSION.set(session)
    organization_token = _ACTIVE_RERUN_ORGANIZATION.set(
        (session.session_id, organization_id)
    )
    try:
        yield
    finally:
        _ACTIVE_RERUN_ORGANIZATION.reset(organization_token)
        _ACTIVE_RERUN_SESSION.reset(token)


def resolve_ui_authorization_context(
    conn: Any,
    session: AuthenticatedSession,
) -> AuthorizationContext | None:
    """Resolve a fresh context using only the server-held organization selection request."""
    scoped = _ACTIVE_RERUN_ORGANIZATION.get()
    if scoped is not None and scoped[0] == session.session_id:
        organization_id = scoped[1]
    elif (
        st.session_state.get(ACTIVE_ORGANIZATION_SESSION_KEY) == session.session_id
    ):
        organization_id = st.session_state.get(ACTIVE_ORGANIZATION_REQUEST_KEY)
    else:
        organization_id = None
    return resolve_authorization_context(
        conn,
        session,
        organization_id=organization_id,
    )


def require_active_organization_context(
    session: AuthenticatedSession,
    config: AppConfig | None = None,
    *,
    allow_platform_admin: bool = False,
    allow_missing_organization: bool = False,
) -> AuthorizationContext:
    """Resolve or request an active organization, failing closed when none is available."""
    resolved_cfg = config or load_ui_config()
    scoped = _ACTIVE_RERUN_ORGANIZATION.get()
    if scoped is not None and scoped[0] == session.session_id:
        try:
            with ui_db_session(resolved_cfg) as conn:
                actor = resolve_authorization_context(
                    conn,
                    session,
                    organization_id=scoped[1],
                )
        except Exception:
            st.error("The application database is temporarily unavailable. Please try again.")
            st.stop()
        if actor is None:
            _clear_active_organization_selection(clear_session_binding=False)
            st.error("Your session or organization access is no longer active. Please sign in again.")
            st.stop()
        if actor.is_platform_admin:
            if not allow_platform_admin:
                st.error("A platform administrator has no operational organization context.")
                st.stop()
            return actor
        if actor.organization_id is None:
            _clear_active_organization_selection(clear_session_binding=False)
            st.error("Your active organization membership is no longer valid.")
            st.stop()
        return actor

    _bind_organization_selection(session)
    try:
        with ui_db_session(resolved_cfg) as conn:
            choices = list_active_organization_choices(conn, session)
            actor_without_org = resolve_authorization_context(conn, session)
    except Exception:
        st.error("The application database is temporarily unavailable. Please try again.")
        st.stop()

    if actor_without_org is None:
        _clear_auth_session_state()
        st.error("Your session is no longer active. Please sign in again.")
        st.stop()
    if actor_without_org.is_platform_admin:
        if not allow_platform_admin:
            st.error("A platform administrator has no operational organization context.")
            st.stop()
        return actor_without_org

    if not choices:
        _clear_active_organization_selection(clear_session_binding=False)
        st.warning("No active organization membership is available for this account.")
        if allow_missing_organization:
            return actor_without_org
        st.stop()

    allowed_ids = {choice.organization_id for choice in choices}
    request_id = st.session_state.get(ACTIVE_ORGANIZATION_REQUEST_KEY)
    widget_key = f"active_organization_widget_{session.session_id}"
    widget_value = st.session_state.get(widget_key)
    labels_by_id = {
        choice.organization_id: f"{choice.name} ({choice.organization_id})"
        for choice in choices
    }
    ids_by_label = {label: org_id for org_id, label in labels_by_id.items()}

    if (
        request_id is not None and request_id not in allowed_ids
    ) or (
        request_id is None and widget_value is not None and widget_value not in ids_by_label
    ):
        _clear_active_organization_selection(clear_session_binding=False)
        st.warning("Your previous organization selection is no longer active. Select again.")
        st.stop()

    if len(choices) == 1:
        selected_id = choices[0].organization_id
        st.session_state.pop(widget_key, None)
    else:
        labels = list(ids_by_label)
        selected_label = st.selectbox(
            "Active organization",
            options=labels,
            index=(
                labels.index(labels_by_id[request_id])
                if request_id in allowed_ids
                else None
            ),
            placeholder="Select an organization",
            key=widget_key,
        )
        if selected_label is None:
            st.info("Select an organization to access the workspace.")
            if allow_missing_organization:
                return actor_without_org
            st.stop()
        selected_id = ids_by_label.get(selected_label)

    if selected_id not in allowed_ids:
        _clear_active_organization_selection(clear_session_binding=False)
        st.error("The requested organization is not an active membership.")
        st.stop()

    st.session_state[ACTIVE_ORGANIZATION_REQUEST_KEY] = selected_id
    try:
        with ui_db_session(resolved_cfg) as conn:
            actor = resolve_authorization_context(
                conn,
                session,
                organization_id=selected_id,
            )
    except Exception:
        st.error("The application database is temporarily unavailable. Please try again.")
        st.stop()
    if actor is None or actor.organization_id != selected_id:
        _clear_active_organization_selection(clear_session_binding=False)
        st.error("The requested organization is no longer available to this account.")
        st.stop()
    return actor


def _sign_out_callback(config: AppConfig | None) -> None:
    raw_token = st.session_state.get(SESSION_TOKEN_STATE_KEY)
    if isinstance(raw_token, str) and raw_token.strip():
        resolved_cfg = config or load_ui_config()
        try:
            with ui_db_session(resolved_cfg) as conn:
                revoke_session(conn, raw_token)
        except Exception:
            pass
    _clear_auth_session_state()


def render_authenticated_sidebar(
    session: AuthenticatedSession,
    config: AppConfig | None = None,
    *,
    key_prefix: str = "auth_sidebar",
) -> None:
    """Render the active user identity indicator and server-revoking sign-out button."""
    with st.sidebar:
        st.caption(f"Signed in as **{session.display_name}** (`@{session.username}`)")
        st.button(
            "Sign out",
            key=f"{key_prefix}_sign_out",
            width="stretch",
            on_click=_sign_out_callback,
            args=(config,),
        )


def render_login_form(
    config: AppConfig | None = None,
    *,
    key_prefix: str = "harvestshield_login",
) -> None:
    """Render the centralized login form and handle credential verification."""
    st.subheader("Sign in to HarvestShield")
    st.write("Authentication is required to access operational batches, quality reviews, and dispatch tools.")

    with st.form(f"{key_prefix}_form"):
        username = st.text_input("Username", key=f"{key_prefix}_username")
        password = st.text_input("Password", type="password", key=f"{key_prefix}_password")
        submitted = st.form_submit_button("Sign in", type="primary", width="stretch")

    if submitted:
        resolved_cfg = config or load_ui_config()
        try:
            with ui_db_session(resolved_cfg) as conn:
                result = authenticate_user(conn, username=username, password=password)
        except Exception:
            st.error("Authentication service is temporarily unavailable.")
            return

        if result.succeeded and result.raw_token is not None and result.session is not None:
            _clear_active_organization_selection()
            st.session_state[SESSION_TOKEN_STATE_KEY] = result.raw_token
            st.session_state["auth_session"] = {
                "user_id": result.session.user_id,
                "username": result.session.username,
                "display_name": result.session.display_name,
                "is_admin": result.session.is_admin,
            }
            st.rerun()
        else:
            st.error(result.public_message or "Invalid username or password.")


def require_authenticated_session(
    config: AppConfig | None = None,
    *,
    render_sidebar: bool = False,
) -> AuthenticatedSession:
    """Enforce an active authenticated session or stop page execution with a login form."""
    resolved_cfg = config or load_ui_config()
    session = get_authenticated_session_if_present(resolved_cfg)
    if session is not None:
        if render_sidebar:
            render_authenticated_sidebar(session, resolved_cfg)
        return session

    render_login_form(resolved_cfg)
    st.stop()
    raise RuntimeError("Unreachable after st.stop()")


def safe_load_ui_config() -> AppConfig:
    """Load UI configuration, rendering a secret-safe error and stopping on failure."""
    try:
        return load_ui_config()
    except ProductionConfigError:
        st.error(
            "Production database configuration is invalid or missing. "
            "Check HARVESTSHIELD_ENV and HARVESTSHIELD_DATABASE_URL."
        )
        st.stop()
    except Exception:
        st.error("Application configuration could not be loaded.")
        st.stop()
    raise RuntimeError("Unreachable after st.stop()")


def require_page_permission(
    config: AppConfig,
    session: AuthenticatedSession,
    permission: Permission,
    *,
    require_org_scope: bool = False,
    unavailable_message: str = "The application database is temporarily unavailable. Please try again.",
) -> AuthorizationContext:
    """Authorize page access against the database, failing closed with friendly UI errors."""
    try:
        with ui_db_session(config) as auth_conn:
            actor = resolve_ui_authorization_context(auth_conn, session)
            if require_org_scope:
                return require_organization_scope(actor, permission, conn=auth_conn)
            return require_permission(actor, permission, conn=auth_conn)
    except PermissionError as exc:
        st.error(str(exc))
        st.stop()
    except Exception:
        st.error(unavailable_message)
        st.stop()
    raise RuntimeError("Unreachable after st.stop()")
