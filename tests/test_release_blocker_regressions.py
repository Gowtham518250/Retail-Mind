"""Release-blocker regressions: guest checkout, error hygiene, and auth compatibility."""
import inspect
import pathlib
import re
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

ROOT = pathlib.Path(__file__).resolve().parents[1]

HARDENED_MODULES = (
    "attendance.py",
    "auth_routes.py",
    "credit_score_service.py",
    "customers.py",
    "idempotency_manager.py",
    "inventory.py",
    "inventory_reconciliation_service.py",
    "inventory_sync_service.py",
    "invoices_billing.py",
    "khata_ledger.py",
    "khata_router.py",
    "new_feature_routers.py",
    "online_store.py",
    "operations_routes.py",
    "report_service.py",
    "retail_intelligence.py",
    "sales_restore_service.py",
    "shop_management.py",
    "shop_settings.py",
)

RAW_500_EXCEPTION_DETAIL = re.compile(
    r"HTTPException\s*\(\s*status_code\s*=\s*500\s*,\s*"
    r"detail\s*=\s*(?:str\(\s*(?:e|exc)\s*\)|"
    r"f[\"'][^\"'\n]*\{\s*(?:str\(\s*)?(?:e|exc)\s*\)?\s*\}"
    r"[^\"'\n]*[\"'])",
    re.MULTILINE,
)


def _source(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def test_guest_checkout_payment_policy_allows_only_shop_enabled_methods():
    from online_store import _validate_guest_checkout_payment_method

    cod_enabled = SimpleNamespace(online_accept_cod=True, online_accept_online=False)
    upi_enabled = SimpleNamespace(online_accept_cod=False, online_accept_online=True)

    assert _validate_guest_checkout_payment_method(cod_enabled, "COD") == "COD"
    assert _validate_guest_checkout_payment_method(upi_enabled, "UPI") == "UPI"

    with pytest.raises(HTTPException) as cod_error:
        _validate_guest_checkout_payment_method(upi_enabled, "COD")
    assert cod_error.value.status_code == 400

    with pytest.raises(HTTPException) as upi_error:
        _validate_guest_checkout_payment_method(cod_enabled, "UPI")
    assert upi_error.value.status_code == 400

    with pytest.raises(HTTPException) as no_methods_error:
        _validate_guest_checkout_payment_method(
            SimpleNamespace(online_accept_cod=False, online_accept_online=False),
            "COD",
        )
    assert no_methods_error.value.status_code == 400

    with pytest.raises(HTTPException) as invalid_error:
        _validate_guest_checkout_payment_method(cod_enabled, "CARD")
    assert invalid_error.value.status_code == 400


def test_guest_checkout_checks_payment_policy_before_customer_or_stock_mutation():
    from online_store import place_guest_order

    source = inspect.getsource(place_guest_order)
    policy_check = source.index(
        "_validate_guest_checkout_payment_method(profile, data.payment_method)"
    )
    # The earlier idempotency lookup may read an existing customer before
    # policy validation; only inserting a new guest account is a mutation.
    customer_creation = source.index("db.add(customer)")
    stock_mutation = source.index("product.current_stock -= item.quantity")

    assert policy_check < customer_creation < stock_mutation
    assert "payment_method=selected_payment_method" in source


def test_subscription_money_helper_converts_paise_to_rupees():
    from admin_subscription_finance import money

    assert money(12345) == 123.45
    assert money(None) == 0.0
    assert money(0) == 0.0


def test_credit_score_module_has_explicit_http_exception_import():
    import credit_score_service

    assert credit_score_service.HTTPException is HTTPException


def test_inventory_logger_is_defined_at_module_scope():
    import inventory

    assert inventory.logger.name == "inventory"


@pytest.mark.parametrize("module", HARDENED_MODULES)
def test_500_responses_do_not_return_raw_exception_text(module):
    source = _source(module)
    assert RAW_500_EXCEPTION_DETAIL.search(source) is None, (
        f"{module} contains a 500 response that may disclose exception details"
    )


def test_errors_are_logged_server_side_in_hardened_modules():
    for module in HARDENED_MODULES:
        source = _source(module)
        assert RAW_500_EXCEPTION_DETAIL.search(source) is None, (
            f"{module} still returns raw exception details"
        )
        assert "logging.getLogger(__name__).exception" in source, (
            f"{module} must log server-side exception diagnostics"
        )


def test_authentication_uses_supported_session_routes_not_legacy_stub():
    app_source = _source("app.py")
    auth_source = _source("auth_routes.py")

    assert "from session_routes import router as session_router" in app_source
    assert "from jwt_session_service import" in auth_source
    assert not (ROOT / "session_management.py").exists()

    for path in ROOT.rglob("*.py"):
        if any(part in {"tests", ".venv", "venv"} for part in path.parts):
            continue
        source = path.read_text(encoding="utf-8")
        assert "from session_management import" not in source
        assert "import session_management" not in source


def test_fastapi_openapi_docs_are_disabled_unless_explicitly_enabled():
    source = _source("app.py")

    assert 'os.getenv("ENABLE_API_DOCS", "false")' in source
    assert 'docs_url="/docs" if _API_DOCS_ENABLED else None' in source
    assert 'openapi_url="/openapi.json" if _API_DOCS_ENABLED else None' in source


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
    source = _source("online_store.py")
    customer_order = source.split('@router.post("/order")', 1)[1].split('@router.post("/guest-order")', 1)[0]
    guest_order = source.split('@router.post("/guest-order")', 1)[1]

    assert customer_order.index("_require_active_online_order_entitlement(db, data.shop_id)") < customer_order.index("product.current_stock -= item.quantity")
    assert guest_order.index("_require_active_online_order_entitlement(db, data.shop_id)") < guest_order.index("db.add(customer)")
    assert guest_order.index("_require_active_online_order_entitlement(db, data.shop_id)") < guest_order.index("product.current_stock -= item.quantity")
