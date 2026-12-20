"""Regression tests for validation and error handling in the legacy sales sync route."""

import math

import pytest
from fastapi import HTTPException

from auth_routes import create_sale_legacy


@pytest.mark.parametrize(
    "field,value",
    [
        ("quantity", 0),
        ("quantity", -1),
        ("price", -1.0),
        ("price", math.nan),
        ("price", math.inf),
        ("total", -1.0),
        ("total", math.nan),
        ("total", math.inf),
    ],
)
def test_legacy_sale_rejects_invalid_financial_or_quantity_values(field, value):
    values = {
        "user_id": 123,
        "product_name": "Test product",
        "price": 10.0,
        "quantity": 1,
        "total": 10.0,
        "db": None,
    }
    values[field] = value

    with pytest.raises(HTTPException) as exc:
        create_sale_legacy(**values)

    assert exc.value.status_code == 422


def test_legacy_sale_preserves_http_business_errors():
    class RejectingDB:
        def query(self, *_args, **_kwargs):
            raise HTTPException(status_code=409, detail="Business conflict")

        def rollback(self):
            pass

    with pytest.raises(HTTPException) as exc:
        create_sale_legacy(
            user_id=123,
            product_name="Test product",
            price=10.0,
            quantity=1,
            total=10.0,
            db=RejectingDB(),
        )

    assert exc.value.status_code == 409
    assert exc.value.detail == "Business conflict"
