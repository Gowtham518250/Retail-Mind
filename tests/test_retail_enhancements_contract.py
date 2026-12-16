from decimal import Decimal

from retail_enhancements import _money, _number


def test_money_uses_decimal_rounding():
    assert _money("12.345") == Decimal("12.35")


def test_number_rejects_non_finite_or_negative():
    import pytest
    from fastapi import HTTPException

    with pytest.raises(HTTPException):
        _number("NaN", "quantity")
    with pytest.raises(HTTPException):
        _number("-1", "quantity")


def test_review_feature_routes_are_registered():
    from retail_enhancements import router

    paths = {route.path for route in router.routes}
    assert "/api/retail/inventory/valuation" in paths
    assert "/api/retail/products/bulk-prices" in paths
    assert "/api/retail/returns" in paths
    assert "/api/retail/purchase-invoices/preview" in paths
    assert "/api/retail/products/photo-identify" in paths
    assert "/api/retail/zakat/estimate" in paths
