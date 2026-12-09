"""Invoice line product IDs must match exact catalog identity, including pack size."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from invoices_billing import _assert_invoice_product_identity, _normalize_invoice_product_identity_name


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
