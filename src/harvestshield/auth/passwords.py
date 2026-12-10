"""Argon2id password hashing, verification, and safe rehash helpers."""

from __future__ import annotations

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

DEFAULT_MIN_PASSWORD_LENGTH = 10

_DEFAULT_HASHER = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=4,
    hash_len=32,
    salt_len=16,
    type=Type.ID,
)


def hash_password(
    password: str,
    *,
    hasher: PasswordHasher | None = None,
    min_length: int = DEFAULT_MIN_PASSWORD_LENGTH,
) -> str:
    """Hash a plaintext password using Argon2id without logging or echoing secrets."""
    if not isinstance(password, str) or not password.strip():
        raise ValueError("Password cannot be empty.")
    if len(password) < min_length:
        raise ValueError(f"Password must be at least {min_length} characters long.")
    active_hasher = hasher or _DEFAULT_HASHER
    return active_hasher.hash(password)


def verify_password(
    password_hash: str,
    password: str,
    *,
    hasher: PasswordHasher | None = None,
) -> bool:
    """Verify a password against an Argon2id hash; malformed hashes fail closed."""
    if (
        not isinstance(password_hash, str)
        or not password_hash
        or not isinstance(password, str)
        or not password
    ):
        return False
    active_hasher = hasher or _DEFAULT_HASHER
    try:
        return bool(active_hasher.verify(password_hash, password))
    except (VerifyMismatchError, InvalidHashError, VerificationError):
        return False


def needs_rehash(
    password_hash: str,
    *,
    hasher: PasswordHasher | None = None,
) -> bool:
    """Return True when a valid Argon2id hash should be upgraded to current parameters."""
    if not isinstance(password_hash, str) or not password_hash:
        return False
    active_hasher = hasher or _DEFAULT_HASHER
    try:
        return bool(active_hasher.check_needs_rehash(password_hash))
    except (InvalidHashError, VerificationError):
        return False
