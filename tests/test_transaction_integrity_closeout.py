"""Regression tests for Retail Mind's transaction-integrity roadmap."""

from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
import inspect

import pytest
from fastapi import HTTPException

from models import DailyReport, Payment, PaymentMethod
from invoices_billing import (
    _apply_payment_write,
    _build_initial_invoice_payment,
    _validate_invoice_update_status,
    create_invoice,
    delete_invoice,
    sync_offline_invoice,
    verified_payment_provider_webhook,
)
from report_service import ReportService


ROOT = Path(__file__).resolve().parents[1]


def read_source(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def test_initial_invoice_payment_is_idempotent_and_owner_reported():
    invoice = SimpleNamespace(id=901, invoice_number="BILL-0901")
    first = _build_initial_invoice_payment(
        invoice=invoice,
        shop_id=27,
        amount=Decimal("125.50"),
        payment_method="UPI",
        happened_at=datetime(2026, 12, 16, 10, 30),
        source="OFFLINE_SYNC",
    )
    retry = _build_initial_invoice_payment(
        invoice=invoice,
        shop_id=27,
        amount=Decimal("125.50"),
        payment_method="UPI",
        happened_at=datetime(2026, 12, 16, 10, 30),
        source="OFFLINE_SYNC",
    )

    assert isinstance(first, Payment)
    assert first.amount == Decimal("125.50")
    assert first.payment_method == PaymentMethod.ONLINE
    assert first.source == "OFFLINE_SYNC"
    assert first.verification_status == "OWNER_RECORDED"
    assert first.idempotency_key == retry.idempotency_key
    assert first.idempotency_payload_hash == retry.idempotency_payload_hash
    assert _build_initial_invoice_payment(
        invoice=invoice,
        shop_id=27,
        amount=Decimal("0"),
        payment_method="CASH",
        happened_at=None,
        source="MANUAL_ENTRY",
    ) is None


def test_manual_and_offline_invoice_routes_write_initial_receipt_rows():
    manual_source = inspect.getsource(create_invoice)
    offline_source = inspect.getsource(sync_offline_invoice)
    assert "_build_initial_invoice_payment(" in manual_source
    assert "_build_initial_invoice_payment(" in offline_source
    assert "initial_payment = _build_initial_invoice_payment(" in offline_source
    assert "db.add(initial_payment)" in offline_source


def test_only_internal_signed_webhook_can_mark_payment_provider_verified():
    writer = inspect.getsource(_apply_payment_write)
    webhook = inspect.getsource(verified_payment_provider_webhook)

    assert "verified_provider: bool = False" in writer
    assert 'verification_status="PROVIDER_VERIFIED" if verified_provider else "OWNER_RECORDED"' in writer
    assert "verified_provider=True" in webhook
    assert "verified_provider=True" not in inspect.getsource(create_invoice)
    assert "verified_provider=True" not in inspect.getsource(sync_offline_invoice)


def test_payment_and_daily_report_models_have_provenance_and_close_fields():
    assert {"source", "verification_status"} <= set(Payment.__table__.columns.keys())
    assert {
        "transfer_collected",
        "cheque_collected",
        "upi_verified_collected",
        "upi_unverified_collected",
        "credit_outstanding",
        "unmatched_receipts",
        "payment_ledger_overage",
    } <= set(DailyReport.__table__.columns.keys())


def test_daily_close_message_displays_verified_and_unverified_upi_separately():
    message = ReportService.format_whatsapp_message(
        {
            "report_date": "2026-12-16",
            "total_revenue": 1000,
            "total_expenses": 150,
            "total_profit": 850,
            "bill_count": 5,
            "top_product": "Rice",
            "top_product_qty": 3,
            "cash": 100,
            "upi": 200,
            "upi_provider_verified": 125,
            "upi_owner_reported": 75,
            "card": 50,
            "bank_transfer": 25,
            "cheque": 10,
            "credit_outstanding": 400,
            "unmatched_receipts": 20,
            "payment_ledger_overage": 0,
        },
        "Test Shop",
    )

    assert "provider verified: ₹125.00" in message
    assert "owner reported: ₹75.00" in message
    assert "Bank transfer: ₹25.00" in message
    assert "Cheque: ₹10.00" in message
    assert "Unmatched receipts: ₹20.00" in message


def test_daily_close_endpoint_and_date_filter_are_exposed():
    source = read_source("new_feature_routers.py")
    assert '@router.get("/reports/daily-close")' in source
    assert 'report_date: Optional[date] = Query(default=None)' in source
    assert '"is_finalized": False' in source


def test_cancelled_invoice_status_must_use_void_flow():
    with pytest.raises(HTTPException) as exc:
        _validate_invoice_update_status("CANCELLED")
    assert exc.value.status_code == 422


def test_void_flow_retains_invoice_and_financial_history():
    source = inspect.getsource(delete_invoice)

    assert "invoice.status = InvoiceStatus.CANCELLED" in source
    assert "invoice.voided_at = now" in source
    assert "invoice.voided_by_user_id = shop_id" in source
    assert "AuditService.log_action(" in source
    assert "financial_history_retained" in source
    assert "db.delete(invoice)" not in source
    assert "ShopExpense).filter" not in source
    assert "UniversalTransaction).filter" not in source


def test_invoice_update_audit_captures_old_and_new_values():
    source = read_source("invoices_billing.py")
    update = source.split('@router.put("/{invoice_id}")', 1)[1].split('@router.delete("/{invoice_id}")', 1)[0]
    assert "old_values = {" in update
    assert "new_values={" in update
    assert "AuditService.log_action(" in update


def test_forward_migration_is_additive_and_keeps_financial_evidence():
    migration = read_source("alembic/versions/069_transaction_integrity_closeout.py")
    assert 'revision = "069_transaction_integrity_closeout"' in migration
    assert 'down_revision = "068_legacy_postgres_enum_name_repair"' in migration
    for column in (
        "voided_at",
        "void_reason",
        "verification_status",
        "upi_verified_collected",
        "upi_unverified_collected",
        "credit_outstanding",
        "unmatched_receipts",
        "payment_ledger_overage",
    ):
        assert f'"{column}"' in migration
    assert "pass" in migration.split("def downgrade():", 1)[1]
