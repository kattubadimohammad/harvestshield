"""HarvestShield authentication foundation (Argon2id, sessions, and admin bootstrap)."""

from harvestshield.auth.bootstrap_admin import bootstrap_initial_admin
from harvestshield.auth.models import (
    AuthenticatedSession,
    AuthenticationResult,
    PasswordResetTokenResult,
    SessionValidationResult,
    User,
)
from harvestshield.auth.passwords import hash_password, needs_rehash, verify_password
from harvestshield.auth.service import (
    GENERIC_LOGIN_ERROR,
    AuthServiceConfig,
    activate_user,
    authenticate_user,
    consume_password_reset_token,
    create_user,
    deactivate_user,
    get_user_by_id,
    get_user_by_username,
    hash_token,
    issue_password_reset_token,
    revoke_session,
    validate_session,
)

__all__ = [
    "AuthServiceConfig",
    "AuthenticatedSession",
    "AuthenticationResult",
    "GENERIC_LOGIN_ERROR",
    "PasswordResetTokenResult",
    "SessionValidationResult",
    "User",
    "activate_user",
    "authenticate_user",
    "bootstrap_initial_admin",
    "consume_password_reset_token",
    "create_user",
    "deactivate_user",
    "get_user_by_id",
    "get_user_by_username",
    "hash_password",
    "hash_token",
    "issue_password_reset_token",
    "needs_rehash",
    "revoke_session",
    "validate_session",
    "verify_password",
]
