"""Regression contract for daily top-product sales quantity reporting."""

from pathlib import Path


def test_daily_top_product_uses_recognized_invoice_line_quantities():
    source = (Path(__file__).resolve().parents[1] / "report_service.py").read_text(
        encoding="utf-8"
    )

    top_product_section = source.split("# 3. Top product (by quantity sold).", 1)[1].split(
        "# Create the report", 1
    )[0]

    assert "func.sum(InvoiceLineItem.quantity)" in top_product_section
    assert "Invoice.invoice_date == report_date" in top_product_section
    assert "Invoice.user_id == user_id" in top_product_section
    assert "Invoice.status.notin_" in top_product_section
    assert "*recognized_invoice_filters()" in top_product_section
    assert "StockMovement" not in top_product_section
