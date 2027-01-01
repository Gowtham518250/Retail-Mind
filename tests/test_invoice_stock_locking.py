"""Invoice stock rows are locked before deduction and stale offline IDs fail safely."""
from types import SimpleNamespace
from unittest.mock import MagicMock

from invoices_billing import (
    InvoiceLineItemCreate,
    _resolve_invoice_stock_product,
    _resolve_synced_sale_product,
)


def test_product_found_by_id_is_locked_on_first_read():
    product = SimpleNamespace(id=5, product_name="Rice")
    db = MagicMock()
    query = db.query.return_value.filter.return_value
    query.with_for_update.return_value.first.return_value = product
    item = InvoiceLineItemCreate(product_id=5, product_name="Rice", quantity=1, unit_price=50)

    assert _resolve_invoice_stock_product(db, 7, item) is product
    query.with_for_update.assert_called_once()


def test_product_found_by_name_is_locked_on_first_read():
    product = SimpleNamespace(id=5, product_name="Rice")
    db = MagicMock()
    query = db.query.return_value.filter.return_value
    query.with_for_update.return_value.first.return_value = product
    item = InvoiceLineItemCreate(product_name="Rice", quantity=1, unit_price=50)

    assert _resolve_invoice_stock_product(db, 7, item) is product
    query.with_for_update.assert_called_once()


def test_synced_sale_recovers_unique_same_shop_product_after_stale_id():
    product = SimpleNamespace(id=9, product_name="Rice")
    db = MagicMock()
    first_query = db.query.return_value.filter.return_value
    first_query.with_for_update.return_value.first.return_value = None
    fallback_query = db.query.return_value.filter.return_value
    fallback_query.with_for_update.return_value.limit.return_value.all.return_value = [product]
    item = InvoiceLineItemCreate(product_id=5, product_name="Rice", quantity=1, unit_price=50)

    resolved = _resolve_synced_sale_product(db, 7, item)

    assert resolved is product
    assert item.product_id == 9
    assert item.stock_tracked is True


def test_synced_sale_does_not_deduct_stock_when_name_is_ambiguous():
    first = SimpleNamespace(id=9, product_name="Rice")
    second = SimpleNamespace(id=10, product_name="Rice")
    db = MagicMock()
    query = db.query.return_value.filter.return_value
    query.with_for_update.return_value.first.return_value = None
    query.with_for_update.return_value.limit.return_value.all.return_value = [first, second]
    item = InvoiceLineItemCreate(product_id=5, product_name="Rice", quantity=1, unit_price=50)

    resolved = _resolve_synced_sale_product(db, 7, item)

    assert resolved is None
    assert item.product_id is None
    assert item.stock_tracked is False
