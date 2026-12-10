"""Helpers for service tests that exercise persisted authorization contexts."""

from __future__ import annotations

from typing import Any

from argon2 import PasswordHasher, Type

from harvestshield.auth import (
    authenticate_user,
    bootstrap_initial_admin,
    create_user,
    get_user_by_username,
)
from harvestshield.authz import (
    DEFAULT_PILOT_ORG_ID,
    AuthorizationContext,
    Role,
    assign_organization_role,
    resolve_authorization_context,
)

_HASHER = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1, type=Type.ID)
_ADMIN_USERNAME = "authorization_test_admin"
_ADMIN_PASSWORD = "AuthorizationTestAdmin#2026"
_USER_PASSWORD = "AuthorizationTestUser#2026"


def create_test_admin_context(conn: Any) -> AuthorizationContext:
    """Create or resolve a persisted platform-admin context in a test database."""
    admin = get_user_by_username(conn, _ADMIN_USERNAME)
    if admin is None:
        bootstrap_initial_admin(
            conn,
            username=_ADMIN_USERNAME,
            display_name="Authorization Test Admin",
            password=_ADMIN_PASSWORD,
            hasher=_HASHER,
        )
    auth = authenticate_user(
        conn,
        username=_ADMIN_USERNAME,
        password=_ADMIN_PASSWORD,
        hasher=_HASHER,
    )
    assert auth.session is not None
    context = resolve_authorization_context(conn, auth.session)
    assert context is not None and context.is_platform_admin
    return context


def create_test_context(
    conn: Any,
    *,
    username: str,
    role: Role,
) -> AuthorizationContext:
    """Create a test user, assign a role, and return its persisted context."""
    admin_context = create_test_admin_context(conn)
    user = get_user_by_username(conn, username)
    if user is None:
        user = create_user(
            conn,
            actor=admin_context,
            username=username,
            display_name=username.replace("_", " ").title(),
            password=_USER_PASSWORD,
            hasher=_HASHER,
        )
    auth = authenticate_user(
        conn,
        username=username,
        password=_USER_PASSWORD,
        hasher=_HASHER,
    )
    assert auth.session is not None
    assign_organization_role(
        conn,
        actor=admin_context,
        target_user_id=user.user_id,
        organization_id=DEFAULT_PILOT_ORG_ID,
        role=role,
    )
    context = resolve_authorization_context(conn, auth.session)
    assert context is not None and context.role == role
    return context


def create_synthetic_context(role: Role) -> AuthorizationContext:
    """Return a context for pure-function tests with no database access."""
    return AuthorizationContext(
        user_id=f"synthetic-{role.value}",
        username=f"synthetic-{role.value}",
        is_platform_admin=False,
        organization_id=DEFAULT_PILOT_ORG_ID,
        organization_status="active",
        role=role,
    )
