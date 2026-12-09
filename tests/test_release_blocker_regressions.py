"""Regression tests for pre-release crash bugs (undefined names / leaked errors)."""
import ast
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _source(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def _function_source(module_text: str, func_name: str) -> str:
    tree = ast.parse(module_text)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func_name:
            return ast.get_source_segment(module_text, node)
    raise AssertionError(f"{func_name} not found")


def test_guest_order_defines_payment_method_before_use():
    body = _function_source(_source("online_store.py"), "place_guest_order")
    first_use = body.index("payment_method=selected_payment_method")
    assignment = body.index("selected_payment_method = data.payment_method.upper()")
    assert assignment < first_use


def test_guest_order_enforces_shop_payment_settings_before_stock_changes():
    body = _function_source(_source("online_store.py"), "place_guest_order")
    assert "Cash on delivery is disabled for this shop." in body
    assert "Online UPI payment is not enabled for this shop." in body
    # Settings are validated before stock is deducted.
    assert body.index("Cash on delivery is disabled") < body.index("customer = db.query(OnlineCustomerAuth")
    assert body.index("Online UPI payment is not enabled") < body.index("customer = db.query(OnlineCustomerAuth")
    assert body.index("Cash on delivery is disabled") < body.index("product.current_stock -= item.quantity")


def test_subscription_payment_ledger_can_resolve_money_helper():
    import admin_subscription_finance as mod

    assert mod.money(12345) == 123.45
    assert mod.money(None) == 0.0


def test_credit_score_service_imports_http_exception():
    import credit_score_service as mod
    from fastapi import HTTPException

    assert mod.HTTPException is HTTPException


def test_inventory_module_defines_logger():
    import inventory

    assert inventory.logger.name == "inventory"


@pytest.mark.parametrize(
    "module",
    ["online_store.py", "inventory.py", "admin_subscription_finance.py", "credit_score_service.py"],
)
def test_no_500_response_leaks_exception_text(module):
    text = _source(module)
    leaked = re.findall(r"status_code=500,\s*detail=(?:f\"[^\"]*\{(?:str\()?(?:e|exc)\)?\}|str\((?:e|exc)\))", text)
    assert not leaked, f"{module} returns raw exception text to clients: {leaked}"


def test_unfinished_session_auth_stub_is_removed():
    assert not (ROOT / "session_management.py").exists()
