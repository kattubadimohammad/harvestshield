"""Tests for local reviewer credential verification."""

import hashlib

from harvestshield.ui.reviewer_auth import verify_reviewer_credentials


def test_accepts_matching_reviewer_and_passphrase():
    digest = hashlib.sha256(b"local-demo-passphrase").hexdigest()
    assert verify_reviewer_credentials("reviewer-01", "local-demo-passphrase", {"reviewer-01": digest})


def test_rejects_wrong_passphrase():
    digest = hashlib.sha256(b"local-demo-passphrase").hexdigest()
    assert not verify_reviewer_credentials("reviewer-01", "wrong-passphrase", {"reviewer-01": digest})


def test_rejects_unknown_reviewer_and_empty_configuration():
    digest = hashlib.sha256(b"local-demo-passphrase").hexdigest()
    assert not verify_reviewer_credentials("reviewer-02", "local-demo-passphrase", {"reviewer-01": digest})
    assert not verify_reviewer_credentials("reviewer-01", "local-demo-passphrase", {})


def test_rejects_malformed_digest():
    assert not verify_reviewer_credentials("reviewer-01", "pass", {"reviewer-01": "not-a-digest"})
