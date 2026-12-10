"""Typed authentication and session models (no RBAC or multi-tenancy)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True, slots=True)
class User:
    """Authenticated user account metadata (never holds raw or hashed passwords)."""

    user_id: str
    username: str
    display_name: str
    is_active: bool
    is_admin: bool
    failed_login_attempts: int
    locked_until: datetime | None
    deactivated_at: datetime | None
    last_login_at: datetime | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class AuthenticatedSession:
    """Validated server-side session metadata."""

    session_id: str
    user_id: str
    username: str
    display_name: str
    is_admin: bool
    issued_at: datetime
    last_active_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class AuthenticationResult:
    """Outcome of a username/password authentication attempt."""

    succeeded: bool
    user: User | None = None
    session: AuthenticatedSession | None = None
    raw_token: str | None = field(default=None, repr=False)
    failure_reason: str | None = None
    locked_until: datetime | None = None
    public_message: str | None = None


@dataclass(frozen=True, slots=True)
class SessionValidationResult:
    """Outcome of validating an opaque session token."""

    valid: bool
    session: AuthenticatedSession | None = None
    user: User | None = None
    failure_reason: str | None = None


@dataclass(frozen=True, slots=True)
class PasswordResetTokenResult:
    """Outcome of issuing a single-use password reset token."""

    issued: bool
    reset_id: str | None = None
    raw_token: str | None = field(default=None, repr=False)
    expires_at: datetime | None = None
