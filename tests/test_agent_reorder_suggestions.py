from decimal import Decimal

import pytest
from pydantic import ValidationError

from agentic.graph import available_tool_definitions
from agentic.tools import ReorderSuggestionsArgs, _rank_reorder_candidates


def _product(product_id, name, stock, minimum, price=None, unit="pcs"):
    return {
        "product_id": product_id,
        "name": name,
        "current_stock": stock,
        "min_stock": minimum,
        "purchase_price": price,
        "unit": unit,
    }


def _rank(products, sold, **kwargs):
    kwargs.setdefault("lookback_days", 30)
    kwargs.setdefault("cover_days", 14)
    kwargs.setdefault("limit", 10)
    return _rank_reorder_candidates(
        products,
        {key: Decimal(str(value)) for key, value in sold.items()},
        **kwargs,
    )


def test_ranks_out_of_stock_before_critical_before_low():
    rows = _rank(
        [
            _product(1, "Low item", 8, 10),
            _product(2, "Empty item", 0, 5),
            _product(3, "Fast mover", 6, 0),
        ],
        {3: 60},
    )
    assert [row["urgency"] for row in rows] == ["OUT_OF_STOCK", "CRITICAL", "LOW"]
    assert [row["product_id"] for row in rows] == [2, 3, 1]


def test_suggested_quantity_uses_cover_days_and_purchase_cost():
    rows = _rank(
        [_product(1, "Rice", 4, 5, price="40.00", unit="kg")],
        {1: 30},
    )
    assert rows[0]["days_of_stock_left"] == 4.0
    assert rows[0]["suggested_reorder_quantity"] == 10.0
    assert rows[0]["estimated_cost"] == 400.0


def test_healthy_stock_and_no_sales_are_not_suggested():
    rows = _rank(
        [_product(1, "Plenty", 500, 10), _product(2, "Dead stock", 50, 10)],
        {1: 30},
    )
    assert rows == []


def test_never_sold_but_below_minimum_is_flagged():
    rows = _rank([_product(1, "Seasonal", 2, 10)], {})
    assert rows[0]["urgency"] == "LOW"
    assert rows[0]["days_of_stock_left"] is None
    assert rows[0]["suggested_reorder_quantity"] == 8.0


def test_fractional_stock_is_preserved_and_limit_applied():
    rows = _rank(
        [_product(i, f"Product {i}", "0.100", "1.500", unit="kg") for i in range(1, 6)],
        {},
        limit=3,
    )
    assert len(rows) == 3
    assert rows[0]["suggested_reorder_quantity"] == 1.4


def test_zero_purchase_price_is_treated_as_unconfigured_cost():
    # The Product model defaults purchase_price to zero, so it is not a reliable
    # signal that the shop explicitly purchases this product for free.
    rows = _rank([_product(1, "Unknown cost", 0, 5, price="0.00")], {})
    assert rows[0]["estimated_cost"] is None


def test_missing_purchase_price_has_no_cost_estimate():
    rows = _rank([_product(1, "X", 0, 5)], {})
    assert rows[0]["estimated_cost"] is None


def test_reorder_arguments_are_bounded_and_tenant_cannot_be_chosen():
    assert ReorderSuggestionsArgs().lookback_days == 30
    with pytest.raises(ValidationError):
        ReorderSuggestionsArgs(limit=500)
    with pytest.raises(ValidationError):
        ReorderSuggestionsArgs(shop_id=2)


def test_reorder_tool_is_read_only_and_available_without_action_opt_in():
    names = {tool["function"]["name"] for tool in available_tool_definitions(False)}
    assert "get_reorder_suggestions" in names
