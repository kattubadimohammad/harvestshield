"""Typed RBAC models: roles, permissions, and frozen AuthorizationContext."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Role(str, Enum):
    """Supported HarvestShield RBAC roles."""

    PLATFORM_ADMIN = "platform_admin"
    ORG_ADMIN = "org_admin"
    FPO_MANAGER = "fpo_manager"
    OPERATOR = "operator"
    HUMAN_REVIEWER = "human_reviewer"
    VIEWER = "viewer"


class Permission(str, Enum):
    """Fine-grained operational and administrative permissions."""

    OVERVIEW_REPORTS_READ = "overview_reports_read"
    BATCH_REGISTER = "batch_register"
    VISION_ASSESS = "vision_assess"
    MARKET_WEATHER_FETCH = "market_weather_fetch"
    DISPATCH_RUN = "dispatch_run"
    HUMAN_REVIEW_DECIDE = "human_review_decide"
    USER_MANAGE = "user_manage"
    USER_DEACTIVATE = "user_deactivate"
    AUDIT_EVENTS_READ = "audit_events_read"


@dataclass(frozen=True, slots=True)
class AuthorizationContext:
    """Immutable authorization context resolved from DB user and org membership."""

    user_id: str
    username: str
    is_platform_admin: bool
    session_id: str | None = None
    organization_id: str | None = None
    organization_status: str | None = None
    role: Role | None = None


@dataclass(frozen=True, slots=True)
class OrganizationChoice:
    """Organization label available to a user through an active membership."""

    organization_id: str
    name: str
