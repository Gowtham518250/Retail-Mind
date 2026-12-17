"""Regression tests for shared account/IP rate limits on OTP password resets."""

import os
from collections import defaultdict

os.environ.setdefault("SECRET_KEY", "password-reset-rate-limit-test-secret-123456789")
os.environ.setdefault("OTP_HASH_SECRET", "password-reset-rate-limit-otp-secret-123456789")

import pytest
from fastapi import HTTPException

import rate_limiter


class FakeRedis:
    def __init__(self):
        self.values = {}
        self.expiries = {}

    def eval(self, _script, _numkeys, key, window_seconds):
        self.values[key] = int(self.values.get(key, 0)) + 1
        self.expiries.setdefault(key, int(window_seconds))
        return self.values[key]

    def ttl(self, key):
        return self.expiries.get(key, -1)

    def get(self, key):
        value = self.values.get(key)
        return str(value) if value is not None else None

    def delete(self, key):
        self.values.pop(key, None)
        self.expiries.pop(key, None)
        return 1


def _use_local_counters(monkeypatch):
    monkeypatch.setattr(rate_limiter, "_redis_available", lambda: False)
    monkeypatch.setattr(rate_limiter, "_distributed_rate_limits_required", lambda: False)
    monkeypatch.setattr(rate_limiter, "_keyed_local_counters", defaultdict(list))


def test_account_rate_limit_uses_opaque_identifier_and_returns_retry_after(monkeypatch):
    _use_local_counters(monkeypatch)
    email = "customer@example.com"

    rate_limiter.enforce_keyed_rate_limit(
        "test-password-reset",
        email,
        max_requests=1,
        window_seconds=60,
    )

    with pytest.raises(HTTPException) as error:
        rate_limiter.enforce_keyed_rate_limit(
            "test-password-reset",
            email,
            max_requests=1,
            window_seconds=60,
        )

    assert error.value.status_code == 429
    assert int(error.value.headers["Retry-After"]) > 0
    assert all(email not in key for key in rate_limiter._keyed_local_counters)


def test_otp_failure_budget_survives_new_challenges_until_success(monkeypatch):
    _use_local_counters(monkeypatch)
    scope = "test-password-reset-otp"
    subject = "owner@example.com"

    for _ in range(5):
        rate_limiter.record_keyed_failure(
            scope,
            subject,
            window_seconds=900,
        )

    with pytest.raises(HTTPException) as error:
        rate_limiter.check_keyed_failure_limit(
            scope,
            subject,
            max_failures=5,
            window_seconds=900,
        )
    assert error.value.status_code == 429

    rate_limiter.clear_keyed_failures(scope, subject)
    rate_limiter.check_keyed_failure_limit(
        scope,
        subject,
        max_failures=5,
        window_seconds=900,
    )


def test_keyed_rate_limit_uses_atomic_redis_counter(monkeypatch):
    fake_redis = FakeRedis()
    monkeypatch.setenv("SECRET_KEY", "password-reset-rate-limit-test-secret-123456789")
    monkeypatch.setattr(rate_limiter, "_redis_available", lambda: True)
    monkeypatch.setattr(rate_limiter, "_distributed_rate_limits_required", lambda: True)
    monkeypatch.setattr(rate_limiter, "redis_client", fake_redis)

    rate_limiter.enforce_keyed_rate_limit(
        "test-redis-password-reset",
        "192.0.2.15",
        max_requests=2,
        window_seconds=120,
    )
    rate_limiter.enforce_keyed_rate_limit(
        "test-redis-password-reset",
        "192.0.2.15",
        max_requests=2,
        window_seconds=120,
    )
    with pytest.raises(HTTPException) as error:
        rate_limiter.enforce_keyed_rate_limit(
            "test-redis-password-reset",
            "192.0.2.15",
            max_requests=2,
            window_seconds=120,
        )

    assert error.value.status_code == 429
    assert error.value.headers["Retry-After"] == "120"


def test_global_password_reset_delivery_budget_is_shared_and_configurable(monkeypatch):
    _use_local_counters(monkeypatch)
    monkeypatch.setenv("PASSWORD_RESET_GLOBAL_EMAILS_PER_HOUR", "2")
    monkeypatch.setenv("PASSWORD_RESET_GLOBAL_EMAILS_PER_DAY", "5")

    rate_limiter.enforce_password_reset_delivery_budget()
    rate_limiter.enforce_password_reset_delivery_budget()

    with pytest.raises(HTTPException) as error:
        rate_limiter.enforce_password_reset_delivery_budget()

    assert error.value.status_code == 429


def test_required_shared_limiter_fails_closed_when_redis_is_unavailable(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "password-reset-rate-limit-test-secret-123456789")
    monkeypatch.setattr(rate_limiter, "_redis_available", lambda: False)
    monkeypatch.setattr(rate_limiter, "_distributed_rate_limits_required", lambda: True)

    with pytest.raises(HTTPException) as error:
        rate_limiter.enforce_keyed_rate_limit(
            "test-fail-closed",
            "person@example.com",
            max_requests=1,
            window_seconds=60,
        )

    assert error.value.status_code == 503


def test_owner_and_customer_password_reset_routes_use_shared_account_controls():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    auth_source = (root / "auth_routes.py").read_text(encoding="utf-8")
    customer_source = (root / "online_store.py").read_text(encoding="utf-8")

    owner_request = auth_source.split(
        '@router.post("/request-password-reset-otp")', 1
    )[1].split("class CheckResetOTPRequest", 1)[0]
    owner_check = auth_source.split(
        '@router.post("/check-reset-otp")', 1
    )[1].split('@router.post("/store-reset-otp")', 1)[0]
    owner_verify = auth_source.split(
        '@router.post("/verify-reset-otp")', 1
    )[1].split("class ResetPasswordRequest", 1)[0]

    customer_request = customer_source.split(
        '@router.post("/customer/request-password-reset-otp")', 1
    )[1].split('@router.post("/customer/verify-password-reset-otp")', 1)[0]
    customer_verify = customer_source.split(
        '@router.post("/customer/verify-password-reset-otp")', 1
    )[1].split('@router.post("/customer/reset-password")', 1)[0]

    assert "enforce_keyed_rate_limit(" in owner_request
    assert "enforce_password_reset_delivery_budget()" in owner_request
    assert "check_keyed_failure_limit(" in owner_check
    assert "record_keyed_failure(" in owner_check
    assert "check_keyed_failure_limit(" in owner_verify
    assert "record_keyed_failure(" in owner_verify
    assert "enforce_keyed_rate_limit(" in customer_request
    assert "enforce_password_reset_delivery_budget()" in customer_request
    assert "check_keyed_failure_limit(" in customer_verify
    assert "record_keyed_failure(" in customer_verify
