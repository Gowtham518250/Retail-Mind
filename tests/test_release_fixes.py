"""Stock restock and expired-plan access rules."""
from pathlib import Path

import pytest

from app import _allowed_when_expired


@pytest.mark.parametrize("method,path,allowed", [
    ("POST", "/api/invoices/sync", True),
    ("POST", "/khata/credit", True),
    ("POST", "/khata/repayment", True),
    ("POST", "/api/khata/record-payment", True),
    ("POST", "/api/customers", True),
    ("POST", "/auth/verify-worker-pin", True),
    ("POST", "/askquery/translate-batch", True),
    ("PUT", "/api/inventory/products/7", False),
    ("POST", "/api/inventory/products", False),
    ("DELETE", "/api/customers/7", False),
    ("POST", "/api/inventory/bulk-import/customers", False),
])
def test_expired_plan_write_access(method, path, allowed):
    assert bool(_allowed_when_expired(method, path)) is allowed


def test_stock_key_is_not_derived_from_the_stock_value():
    source = (Path(__file__).parents[1] / "inventory.py").read_text(encoding="utf-8")
    assert '"desired_stock": str(requested_stock)' not in source


def test_billing_interval_accepts_lowercase():
    from subscription_billing import CreateSubscriptionBody

    assert CreateSubscriptionBody(plan_code="PRO", billing_interval="yearly").billing_interval == "YEARLY"
