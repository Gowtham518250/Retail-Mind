"""Focused regression tests for the AWS staging review patch."""
import os
from pathlib import Path

import pytest
from fastapi import HTTPException

os.environ.setdefault("SECRET_KEY", "aws-staging-review-secret-key-1234567890abcdef")
os.environ.setdefault("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/retail_mind_test")


def test_persistent_multi_action_steps_convert_fields_to_values():
    from agentic.drafts import _steps_for_submission

    stored = [{
        "step_index": 1,
        "workflow": "create_product",
        "fields": [{"key": "product_name", "value": "Mango"}, {"key": "unit_price", "value": "80"}],
        "items": None,
    }]
    result = _steps_for_submission(stored)
    assert result[0]["workflow"] == "create_product"
    assert result[0]["values"] == {"product_name": "Mango", "unit_price": "80"}
    already = [{"workflow": "create_expense", "values": {"category": "Fuel", "amount": "5"}}]
    assert _steps_for_submission(already) == already


def test_client_ip_uses_configured_proxy_suffix_not_forged_leftmost():
    from rate_limiter import extract_client_ip_from_headers

    assert extract_client_ip_from_headers(
        "6.6.6.6, 203.0.113.9, 10.0.1.5",
        None, "10.0.0.1", trusted_hops=2
    ) == "203.0.113.9"


def test_client_ip_falls_back_when_proxy_chain_is_short_or_disabled():
    from rate_limiter import extract_client_ip_from_headers

    assert extract_client_ip_from_headers("203.0.113.9", None, "10.0.0.1", trusted_hops=2) == "10.0.0.1"
    assert extract_client_ip_from_headers("6.6.6.6", "7.7.7.7", "10.0.0.1", trusted_hops=0) == "10.0.0.1"



def test_eb_single_instance_uses_one_trusted_proxy_hop_from_app_startup():
    source = Path("production_app.py").read_text(encoding="utf-8")
    assert 'Path("/opt/elasticbeanstalk").exists()' in source
    assert 'os.environ.setdefault("TRUSTED_PROXY_HOPS", "1")' in source

def test_customer_login_uses_proxy_aware_client_ip():
    source = Path("online_store.py").read_text(encoding="utf-8")
    assert "request.client.host" not in source
    assert source.count("ip = get_client_ip(request)") >= 2


def test_only_static_liveness_probe_is_host_exempt():
    from app import _HealthExemptTrustedHostMiddleware

    assert _HealthExemptTrustedHostMiddleware._EXEMPT_PATHS == {"/health/live"}


def test_predeploy_bootstrap_has_cross_instance_advisory_lock():
    source = Path("predeploy_db.py").read_text(encoding="utf-8")
    assert "pg_advisory_lock" in source and "pg_advisory_unlock" in source


def test_load_balanced_template_sets_timeout_rolling_and_proxy_hops():
    source = Path("infrastructure/aws/retailmind-load-balanced-eb.yaml").read_text(encoding="utf-8")
    assert "OptionName: IdleTimeout\n          Value: '120'" in source
    assert "OptionName: DeploymentPolicy\n          Value: RollingWithAdditionalBatch" in source
    assert "OptionName: TRUSTED_PROXY_HOPS\n          Value: '1'" in source


def test_alb_one_hop_uses_rightmost_appended_client_address():
    from rate_limiter import extract_client_ip_from_headers

    # ALB appends the connecting client address after any caller-supplied XFF.
    assert extract_client_ip_from_headers(
        "6.6.6.6, 198.51.100.17, 203.0.113.9",
        None,
        "10.0.0.1",
        trusted_hops=1,
    ) == "203.0.113.9"


def test_cloudflare_client_ip_is_used_only_when_explicitly_trusted():
    from rate_limiter import extract_client_ip_from_headers

    assert extract_client_ip_from_headers(
        "6.6.6.6, 198.51.100.17",
        None,
        "10.0.0.1",
        trusted_hops=0,
        cf_connecting_ip="203.0.113.9",
        trust_cf_connecting_ip=True,
    ) == "203.0.113.9"


def test_untrusted_cloudflare_header_is_ignored():
    from rate_limiter import extract_client_ip_from_headers

    assert extract_client_ip_from_headers(
        "6.6.6.6",
        None,
        "10.0.0.1",
        trusted_hops=0,
        cf_connecting_ip="203.0.113.9",
        trust_cf_connecting_ip=False,
    ) == "10.0.0.1"


def test_subscription_write_guard_covers_owner_and_worker_shop_tokens():
    from app import _subscription_guard_shop_id

    assert _subscription_guard_shop_id({"sub": "42", "role": "OWNER"}) == 42
    assert _subscription_guard_shop_id({"sub": "42", "role": "WORKER"}) == 42
    assert _subscription_guard_shop_id({"sub": "42", "role": "CUSTOMER"}) is None
    assert _subscription_guard_shop_id({"sub": "42", "role": "OWNER", "type": "refresh"}) is None
    assert _subscription_guard_shop_id({"sub": "0", "role": "WORKER"}) == 0
    assert _subscription_guard_shop_id({"sub": "not-an-id", "role": "OWNER"}) == 0


def test_new_online_orders_require_active_shop_entitlement(monkeypatch):
    import subscription_entitlements
    import online_store

    current = {
        "status": "FREE_TRIAL",
        "features": {"online_orders": True},
    }
    monkeypatch.setattr(
        subscription_entitlements,
        "get_shop_entitlements",
        lambda db, shop_id: current,
    )

    # Trials and paid plans with online_orders enabled may accept new orders.
    online_store._require_active_online_order_entitlement(object(), 42)

    for blocked_status in ("EXPIRED", "PAYMENT_PENDING"):
        current.update(status=blocked_status)
        with pytest.raises(HTTPException) as error:
            online_store._require_active_online_order_entitlement(object(), 42)
        assert error.value.status_code == 403
        assert error.value.detail["code"] == "SUBSCRIPTION_REQUIRED"

    current.update(status="ACTIVE", features={"online_orders": False})
    with pytest.raises(HTTPException) as feature_error:
        online_store._require_active_online_order_entitlement(object(), 42)
    assert feature_error.value.status_code == 403


def test_customer_and_guest_checkout_check_entitlement_before_mutation():
    source = Path("online_store.py").read_text(encoding="utf-8")
    customer_order = source.split('@router.post("/order")', 1)[1].split('@router.post("/guest-order")', 1)[0]
    guest_order = source.split('@router.post("/guest-order")', 1)[1]

    customer_guard = customer_order.index("_require_active_online_order_entitlement(db, data.shop_id)")
    guest_guard = guest_order.index("_require_active_online_order_entitlement(db, data.shop_id)")
    assert customer_order.index("if existing_order:") < customer_guard
    assert customer_guard < customer_order.index("product.current_stock -= item.quantity")
    assert guest_order.index("if existing_order:") < guest_guard
    guest_profile_query = guest_order.split("# 2. Validate shop", 1)[1].split("except HTTPException", 1)[0]
    assert "(ShopProfile.is_active == True) | (ShopProfile.is_active.is_(None))" in guest_profile_query
    assert guest_guard < guest_order.index("db.add(customer)")
    assert guest_guard < guest_order.index("product.current_stock -= item.quantity")
