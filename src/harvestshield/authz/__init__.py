"""HarvestShield Role-Based Access Control (RBAC) foundation."""

from harvestshield.authz.models import (
    AuthorizationContext,
    OrganizationChoice,
    Permission,
    Role,
)
from harvestshield.authz.permissions import (
    ORGANIZATION_ROLES,
    ROLE_PERMISSIONS,
    effective_permissions,
    has_permission,
    parse_role,
)
from harvestshield.authz.service import (
    DEFAULT_PILOT_ORG_ID,
    assign_organization_role,
    list_memberships_for_management,
    list_active_organization_choices,
    list_organizations_for_management,
    list_users_for_management,
    record_authorization_denial,
    require_batch_scope,
    require_organization_scope,
    require_permission,
    resolve_authorization_context,
    revoke_organization_role,
)

__all__ = [
    "AuthorizationContext",
    "DEFAULT_PILOT_ORG_ID",
    "OrganizationChoice",
    "ORGANIZATION_ROLES",
    "Permission",
    "ROLE_PERMISSIONS",
    "Role",
    "assign_organization_role",
    "effective_permissions",
    "has_permission",
    "list_memberships_for_management",
    "list_active_organization_choices",
    "list_organizations_for_management",
    "list_users_for_management",
    "parse_role",
    "record_authorization_denial",
    "require_batch_scope",
    "require_organization_scope",
    "require_permission",
    "resolve_authorization_context",
    "revoke_organization_role",
]
