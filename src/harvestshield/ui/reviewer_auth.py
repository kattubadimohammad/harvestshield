"""Local reviewer credential verification for the Streamlit demo workflow."""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping


def verify_reviewer_credentials(
    reviewer_id: str,
    passphrase: str,
    credential_hashes: Mapping[str, str],
) -> bool:
    """Verify a reviewer ID and passphrase against configured SHA-256 hex digests.

    The raw passphrase is never persisted. This is a lightweight demo gate, not SSO.
    """
    reviewer = reviewer_id.strip()
    if len(reviewer) < 2 or not passphrase or not credential_hashes:
        return False
    expected = credential_hashes.get(reviewer)
    if not isinstance(expected, str) or len(expected) != 64:
        return False
    try:
        int(expected, 16)
    except ValueError:
        return False
    actual = hashlib.sha256(passphrase.encode("utf-8")).hexdigest()
    return hmac.compare_digest(actual, expected.lower())
