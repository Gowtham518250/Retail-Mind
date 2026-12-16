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


def test_partial_receipt_uses_discounted_po_cost_before_freight():
    from purchase_orders import _landed_unit_cost, _purchase_order_line_net_unit_cost

    # A 25.00 discount applies across all 10 ordered units, even though
    # this receipt only receives 4 units.
    po_line = {
        "quantity": "10",
        "unit_cost": "40.00",
        "discount_amount": "25.00",
    }
    net_unit_cost = _purchase_order_line_net_unit_cost(po_line)
    assert net_unit_cost == Decimal("37.50")

    # The by-value freight weight and receipt valuation both use net cost:
    # 4 * 37.50 = 150.00; after 20.00 allocated freight, landed cost is 42.50/unit.
    assert Decimal("4") * net_unit_cost == Decimal("150.00")
    landed = _landed_unit_cost(net_unit_cost, "4", "20.00")
    assert landed == Decimal("42.50")


def test_purchase_cost_helpers_reject_invalid_line_discount():
    import pytest
    from fastapi import HTTPException
    from purchase_orders import _purchase_order_line_net_unit_cost

    with pytest.raises(HTTPException):
        _purchase_order_line_net_unit_cost({
            "quantity": "10",
            "unit_cost": "10",
            "discount_amount": "101",
        })


def test_purchase_cost_helpers_reject_invalid_line_discount():
    import pytest
    from fastapi import HTTPException
    from purchase_orders import _net_purchase_unit_cost

    with pytest.raises(HTTPException):
        _net_purchase_unit_cost("10", "101", "10")


def test_reviewed_purchase_invoice_contract_accepts_owner_corrections():
    from retail_enhancements import PurchaseInvoiceConfirmRequest

    request = PurchaseInvoiceConfirmRequest(
        import_id=1,
        idempotency_key="purchase-review-0001",
        supplier_name="Supplier",
        reviewed_items=[{
            "product_name": "Rice",
            "quantity": 10,
            "unit_cost": 40,
            "discount_amount": 25,
            "hsn_code": "1006",
        }],
        freight_cost=50,
        other_charges=5,
    )
    assert request.reviewed_items[0]["discount_amount"] == 25
    assert request.freight_cost == Decimal("50")


def test_refund_endpoint_requires_idempotency_and_positive_amount():
    import pytest
    from pydantic import ValidationError
    from retail_enhancements import RefundRecordedRequest

    with pytest.raises(ValidationError):
        RefundRecordedRequest(amount=0, method="CASH")
    request = RefundRecordedRequest(
        idempotency_key="refund-review-0001",
        amount=10,
        method="UPI",
    )
    assert request.amount == Decimal("10")
