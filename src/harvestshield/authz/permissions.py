"""Immutable role-to-permission mappings and default-deny evaluation."""

from __future__ import annotations

from types import MappingProxyType

from harvestshield.authz.models import AuthorizationContext, Permission, Role

ORGANIZATION_ROLES: frozenset[Role] = frozenset(
    {
        Role.ORG_ADMIN,
        Role.FPO_MANAGER,
        Role.OPERATOR,
        Role.HUMAN_REVIEWER,
        Role.VIEWER,
    }
)

ROLE_PERMISSIONS: MappingProxyType[Role, frozenset[Permission]] = MappingProxyType(
    {
        # Platform Admin is global and separated from FPO operational workflows.
        Role.PLATFORM_ADMIN: frozenset(
            {
                Permission.OVERVIEW_REPORTS_READ,
                Permission.USER_MANAGE,
                Permission.USER_DEACTIVATE,
                Permission.AUDIT_EVENTS_READ,
            }
        ),
        Role.ORG_ADMIN: frozenset(
            {
                Permission.OVERVIEW_REPORTS_READ,
                Permission.BATCH_REGISTER,
                Permission.VISION_ASSESS,
                Permission.MARKET_WEATHER_FETCH,
                Permission.DISPATCH_RUN,
                Permission.USER_MANAGE,
                Permission.USER_DEACTIVATE,
                Permission.AUDIT_EVENTS_READ,
            }
        ),
        Role.FPO_MANAGER: frozenset(
            {
                Permission.OVERVIEW_REPORTS_READ,
                Permission.BATCH_REGISTER,
                Permission.VISION_ASSESS,
                Permission.MARKET_WEATHER_FETCH,
                Permission.DISPATCH_RUN,
                Permission.AUDIT_EVENTS_READ,
            }
        ),
        Role.OPERATOR: frozenset(
            {
                Permission.OVERVIEW_REPORTS_READ,
                Permission.BATCH_REGISTER,
                Permission.VISION_ASSESS,
                Permission.MARKET_WEATHER_FETCH,
                Permission.DISPATCH_RUN,
            }
        ),
        Role.HUMAN_REVIEWER: frozenset(
            {
                Permission.OVERVIEW_REPORTS_READ,
                Permission.HUMAN_REVIEW_DECIDE,
            }
        ),
        Role.VIEWER: frozenset(
            {
                Permission.OVERVIEW_REPORTS_READ,
                Permission.AUDIT_EVENTS_READ,
            }
        ),
    }
)


def parse_role(raw_role: object) -> Role | None:
    """Safely parse a persisted role string; unknown values return None (default deny)."""
    if not isinstance(raw_role, str):
        return None
    normalized = raw_role.strip().lower()
    for role in Role:
        if role.value == normalized:
            return role
    return None


def effective_permissions(ctx: AuthorizationContext | None) -> frozenset[Permission]:
    """Compute effective permissions for an AuthorizationContext (default deny)."""
    if ctx is None:
        return frozenset()

    perms: set[Permission] = set()
    if ctx.is_platform_admin:
        perms.update(ROLE_PERMISSIONS[Role.PLATFORM_ADMIN])

    if (
        ctx.role is not None
        and ctx.role in ORGANIZATION_ROLES
        and ctx.organization_id is not None
        and ctx.organization_status == "active"
    ):
        perms.update(ROLE_PERMISSIONS.get(ctx.role, frozenset()))

    return frozenset(perms)


def has_permission(ctx: AuthorizationContext | None, permission: Permission) -> bool:
    """Return True only when permission is explicitly granted to ctx."""
    if not isinstance(permission, Permission):
        return False
    return permission in effective_permissions(ctx)
