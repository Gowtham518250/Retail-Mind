"""Regression tests for trusted client-IP extraction behind Render and AWS ingress."""

from rate_limiter import extract_client_ip_from_headers


def test_render_uses_cloudflare_client_ip_only_with_explicit_opt_in(monkeypatch):
    monkeypatch.setenv("TRUST_CF_CONNECTING_IP", "true")

    assert extract_client_ip_from_headers(
        "6.6.6.6, 198.51.100.17",
        "7.7.7.7",
        "10.0.0.1",
        cf_connecting_ip="203.0.113.9",
    ) == "203.0.113.9"


def test_cloudflare_header_is_ignored_without_opt_in(monkeypatch):
    monkeypatch.delenv("TRUST_CF_CONNECTING_IP", raising=False)
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "0")

    assert extract_client_ip_from_headers(
        "6.6.6.6",
        "7.7.7.7",
        "10.0.0.1",
        cf_connecting_ip="203.0.113.9",
    ) == "10.0.0.1"


def test_aws_alb_uses_last_appended_client_ip(monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "1")
    monkeypatch.delenv("TRUST_CF_CONNECTING_IP", raising=False)

    # ALB appends the address of the connecting client to X-Forwarded-For.
    assert extract_client_ip_from_headers(
        "6.6.6.6, 198.51.100.17, 203.0.113.9",
        None,
        "10.0.0.1",
    ) == "203.0.113.9"


def test_invalid_proxy_headers_fall_back_to_socket_peer():
    assert extract_client_ip_from_headers(
        "not-an-ip",
        "also-not-an-ip",
        "10.0.0.1",
        trusted_hops=1,
        trust_cf_connecting_ip=False,
    ) == "10.0.0.1"


def test_first_client_supplied_forwarded_address_is_not_trusted_by_default():
    assert extract_client_ip_from_headers(
        "203.0.113.9",
        "198.51.100.17",
        "10.0.0.1",
        trusted_hops=0,
        trust_cf_connecting_ip=False,
    ) == "10.0.0.1"
