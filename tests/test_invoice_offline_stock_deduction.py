from decimal import Decimal

import pytest

from invoices_billing import _calculate_offline_stock_deduction


@pytest.mark.parametrize(
    "current, requested, expected",
    [
        ("10.000", "2.500", ("10.000", "2.500", "0.000")),
        ("1.250", "2.000", ("1.250", "1.250", "0.750")),
        ("0.000", "1.000", ("0.000", "0.000", "1.000")),
        ("-0.500", "1.000", ("0.000", "0.000", "1.000")),
    ],
)
def test_offline_sale_separates_actual_stock_delta_from_shortage(current, requested, expected):
    available, deducted, shortage = _calculate_offline_stock_deduction(
        Decimal(current), Decimal(requested)
    )

    assert (available, deducted, shortage) == tuple(Decimal(value) for value in expected)
    assert available - deducted == max(Decimal("0"), Decimal(current)) - deducted
    assert deducted + shortage == Decimal(requested)


def test_offline_stock_deduction_rejects_non_positive_or_non_finite_quantity():
    for requested in (Decimal("0"), Decimal("-1"), Decimal("NaN"), Decimal("Infinity")):
        with pytest.raises(ValueError):
            _calculate_offline_stock_deduction(Decimal("5.000"), requested)


def test_offline_invoice_stock_movement_records_only_actual_deduction():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "invoices_billing.py").read_text()
    sync_block = source.split('@router.post("/sync")', 1)[1].split('@router.get("",', 1)[0]
    assert "quantity=deducted" in sync_block
    assert 'if deducted > Decimal("0"):' in sync_block
    assert '"shortage_quantity": float(shortage)' in sync_block
