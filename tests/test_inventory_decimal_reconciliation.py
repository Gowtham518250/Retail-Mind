from decimal import Decimal

import pytest

from inventory_sync_service import _stock_decimal as sync_stock_decimal
from inventory_reconciliation_service import _stock_decimal as full_stock_decimal


@pytest.mark.parametrize("value, expected", [
    (0.1, Decimal("0.100")),
    ("0.100", Decimal("0.100")),
    ("1.2346", Decimal("1.235")),
    (None, Decimal("0.000")),
    ("", Decimal("0.000")),
])
def test_stock_values_are_normalized_to_three_decimal_places(value, expected):
    assert sync_stock_decimal(value) == expected
    assert full_stock_decimal(value) == expected


@pytest.mark.parametrize("value", ["not-a-number", "NaN", "Infinity", "-Infinity", True])
def test_invalid_stock_values_are_rejected_not_silently_converted_to_zero(value):
    with pytest.raises(ValueError):
        sync_stock_decimal(value)
    with pytest.raises(ValueError):
        full_stock_decimal(value)
