"""Regression tests for fail-closed distributed rate limiting and proxy trust."""
import os

os.environ.setdefault("SECRET_KEY", "retail-mind-rate-limit-tests-only-not-production")

import pytest
from fastapi import HTTPException
from starlette.requests import Request

import rate_limiter
import security


def test_rate_limiter_fails_closed_when_redis_is_required(monkeypatch):
    monkeypatch.setenv("REQUIRE_DISTRIBUTED_RATE_LIMITING", "true")
    monkeypatch.setattr(rate_limiter, "_redis_available", lambda: False)

    limiter = rate_limiter.RateLimiter()
    with pytest.raises(rate_limiter.SharedRateLimiterUnavailable):
        limiter.is_allowed("192.0.2.10", "login", max_requests=5, window_seconds=60)

    assert limiter.requests == {}


def test_security_rate_checks_do_not_use_worker_local_fallback(monkeypatch):
    monkeypatch.setenv("REQUIRE_DISTRIBUTED_RATE_LIMITING", "true")
    monkeypatch.setattr(security, "_get_security_redis_client", lambda: None)

    request = Request({
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/auth/login",
        "raw_path": b"/api/auth/login",
        "query_string": b"",
        "headers": [],
        "client": ("192.0.2.10", 12345),
        "server": ("localhost", 8000),
    })

    with pytest.raises(HTTPException) as rate_error:
        security.check_rate_limit(request)
    assert rate_error.value.status_code == 503

    for operation in (
        security.check_login_lockout,
        security.record_login_failure,
        security.record_login_success,
    ):
        with pytest.raises(HTTPException) as error:
            operation("192.0.2.10")
        assert error.value.status_code == 503


def test_forwarded_ip_is_ignored_without_trusted_proxy_configuration(monkeypatch):
    monkeypatch.delenv("TRUSTED_PROXY_HOPS", raising=False)
    monkeypatch.delenv("TRUST_CF_CONNECTING_IP", raising=False)

    resolved = rate_limiter.extract_client_ip_from_headers(
        "203.0.113.9",
        "203.0.113.10",
        "198.51.100.5",
        trusted_hops=0,
        cf_connecting_ip="203.0.113.11",
        trust_cf_connecting_ip=False,
    )
    assert resolved == "198.51.100.5"


def test_forwarded_ip_uses_only_configured_trusted_hop():
    resolved = rate_limiter.extract_client_ip_from_headers(
        "10.0.0.5, 203.0.113.20",
        None,
        "10.0.0.9",
        trusted_hops=1,
    )
    assert resolved == "203.0.113.20"
