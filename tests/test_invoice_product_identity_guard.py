"""Invoice line product IDs must match exact catalog identity, including pack size."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from invoices_billing import (
    InvoiceLineItemCreate,
    _assert_invoice_product_identity,
    _normalize_invoice_product_identity_name,
    _resolve_invoice_stock_product,
)


def test_identity_normalization_preserves_pack_size():
    assert _normalize_invoice_product_identity_name("  Milk   500 ml ") == "milk 500 ml"
    assert _normalize_invoice_product_identity_name("Milk 500 ml") != _normalize_invoice_product_identity_name("Milk 1 L")


def test_matching_catalog_identity_is_accepted():
    _assert_invoice_product_identity(SimpleNamespace(product_name="Milk 500 ml"), " milk 500 ML ")


@pytest.mark.parametrize("submitted", ["Milk 1 L", "Milk", "Other product", ""])
def test_wrong_candidate_or_pack_size_is_rejected(submitted):
    with pytest.raises(HTTPException) as exc:
        _assert_invoice_product_identity(SimpleNamespace(product_name="Milk 500 ml"), submitted)
    assert exc.value.status_code == 409



class _Query:
    def __init__(self, product):
        self.product = product
    def filter(self, *conditions):
        return self
    def with_for_update(self):
        return self
    def first(self):
        return self.product


class _Db:
    def __init__(self, product):
        self.product = product
        self.query_calls = 0
    def query(self, _model):
        self.query_calls += 1
        return _Query(self.product)


def test_explicit_product_id_is_resolved_only_once_and_mismatch_never_falls_back():
    product = SimpleNamespace(id=25, product_name="Milk 500 ml")
    db = _Db(product)
    item = InvoiceLineItemCreate(
        product_id=25,
        product_name="Milk 1 L",
        quantity="1",
        unit_price="30",
    )
    with pytest.raises(HTTPException) as exc:
        _resolve_invoice_stock_product(db, 9, item)
    assert exc.value.status_code == 409
    assert db.query_calls == 1


def test_foreign_or_missing_explicit_product_id_is_rejected_without_name_fallback():
    db = _Db(None)
    item = InvoiceLineItemCreate(
        product_id=900,
        product_name="Milk 500 ml",
        quantity="1",
        unit_price="30",
    )
    with pytest.raises(HTTPException) as exc:
        _resolve_invoice_stock_product(db, 9, item)
    assert exc.value.status_code == 409
    assert db.query_calls == 1


def test_matching_explicit_product_id_is_allowed():
    product = SimpleNamespace(id=25, product_name="Milk 500 ml")
    db = _Db(product)
    item = InvoiceLineItemCreate(
        product_id=25,
        product_name=" milk  500 ML ",
        quantity="1",
        unit_price="30",
    )
    assert _resolve_invoice_stock_product(db, 9, item) is product
    assert db.query_calls == 1
