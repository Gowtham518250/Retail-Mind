"""Security regression tests for keyed OTP fingerprints."""
import hashlib
import hmac

import pytest

from otp_security import otp_fingerprint, otp_fingerprint_matches


def test_otp_fingerprint_is_keyed_and_not_plain_sha256(monkeypatch):
    key = "test-otp-pepper-which-is-at-least-32-characters"
    monkeypatch.setenv("OTP_HASH_SECRET", key)
    monkeypatch.setenv("SECRET_KEY", "fallback-secret-which-is-at-least-32-chars")

    result = otp_fingerprint("123456", purpose="owner-verification")
    expected_message = b"retail-mind:otp:v1:owner-verification:123456"
    expected = hmac.new(key.encode(), expected_message, hashlib.sha256).hexdigest()

    assert result == expected
    assert result != hashlib.sha256(b"123456").hexdigest()


def test_otp_fingerprints_are_domain_separated(monkeypatch):
    monkeypatch.setenv("OTP_HASH_SECRET", "test-otp-pepper-which-is-at-least-32-characters")
    assert otp_fingerprint("123456", purpose="owner") != otp_fingerprint(
        "123456", purpose="customer-password-reset"
    )


def test_otp_fingerprint_rejects_missing_or_weak_server_secret(monkeypatch):
    monkeypatch.delenv("OTP_HASH_SECRET", raising=False)
    monkeypatch.setenv("SECRET_KEY", "too-short")
    with pytest.raises(RuntimeError):
        otp_fingerprint("123456", purpose="owner")


def test_otp_fingerprint_match_uses_the_same_server_secret_and_purpose(monkeypatch):
    monkeypatch.setenv("OTP_HASH_SECRET", "test-otp-pepper-which-is-at-least-32-characters")
    fingerprint = otp_fingerprint("654321", purpose="email-verification")
    assert otp_fingerprint_matches(
        fingerprint, "654321", purpose="email-verification"
    )
    assert not otp_fingerprint_matches(
        fingerprint, "654321", purpose="different-purpose"
    )
    assert not otp_fingerprint_matches(
        fingerprint, "111111", purpose="email-verification"
    )
