"""Regression tests for trusted client-IP extraction behind the AWS ALB ingress."""

from rate_limiter import extract_client_ip_from_headers


def test_aws_alb_uses_rightmost_appended_client_ip():
    # ALB appends the connecting client address to X-Forwarded-For.
    assert extract_client_ip_from_headers(
        "6.6.6.6, 198.51.100.17, 203.0.113.9",
        None,
        "10.0.0.1",
        trusted_hops=1,
        trust_cf_connecting_ip=False,
    ) == "203.0.113.9"


def test_direct_peer_is_used_when_no_proxy_hop_is_trusted():
    assert extract_client_ip_from_headers(
        "203.0.113.9",
        "198.51.100.17",
        "10.0.0.1",
        trusted_hops=0,
        trust_cf_connecting_ip=False,
    ) == "10.0.0.1"


def test_cloudflare_header_is_ignored_without_explicit_opt_in():
    assert extract_client_ip_from_headers(
        None,
        None,
        "10.0.0.1",
        trusted_hops=0,
        cf_connecting_ip="203.0.113.9",
        trust_cf_connecting_ip=False,
    ) == "10.0.0.1"


def test_cloudflare_header_is_used_only_with_explicit_opt_in():
    assert extract_client_ip_from_headers(
        "6.6.6.6, 198.51.100.17",
        "7.7.7.7",
        "10.0.0.1",
        trusted_hops=0,
        cf_connecting_ip="203.0.113.9",
        trust_cf_connecting_ip=True,
    ) == "203.0.113.9"


def test_invalid_forwarded_headers_fall_back_to_socket_peer():
    assert extract_client_ip_from_headers(
        "not-an-ip",
        "also-not-an-ip",
        "10.0.0.1",
        trusted_hops=1,
        trust_cf_connecting_ip=False,
    ) == "10.0.0.1"


def test_missing_trusted_proxy_hop_falls_back_to_socket_peer():
    assert extract_client_ip_from_headers(
        "6.6.6.6",
        None,
        "10.0.0.1",
        trusted_hops=2,
        trust_cf_connecting_ip=False,
    ) == "10.0.0.1"
