"""Regression coverage for the pre-production blocker fixes."""
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from invoices_billing import InvoiceUpdate, _validate_invoice_update_status
from online_store import (
    GuestOrder,
    _compute_online_order_pricing,
    _decrypt_delivery_otp,
    _encrypt_delivery_otp,
)


ROOT = Path(__file__).resolve().parents[1]


def source(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def test_guest_checkout_requires_verified_phone_token():
    assert GuestOrder.model_fields["firebase_id_token"].is_required()
    order_source = source("online_store.py")
    guest = order_source.split("def place_guest_order", 1)[1].split("def _guest_phone_matches_verified", 1)[0]
    assert "auth.verify_id_token(data.firebase_id_token)" in guest
    assert "_guest_phone_matches_verified(data.phone, verified_phone)" in guest
    assert "tracking_token" in guest


def test_guest_duplicate_replay_returns_tracking_token():
    text = source("online_store.py")
    guest = text.split("def place_guest_order", 1)[1].split("def _guest_phone_matches_verified", 1)[0]
    initial_replay = guest.split("if existing_order:", 1)[1].split("# 2. Validate shop", 1)[0]
    assert "_tracking_token(existing_order.id, data.phone.strip())" in initial_replay
    assert '"tracking_token"' in initial_replay


def test_legacy_guest_tracking_tokens_are_revoked():
    text = source("production_hardening_middleware.py")
    assert 'guest-order:v2:{order_id}:{phone.strip()}' in text


def test_delivery_otp_is_encrypted_and_round_trips():
    ciphertext = _encrypt_delivery_otp("482913")
    assert ciphertext != "482913"
    assert _decrypt_delivery_otp(ciphertext) == "482913"
    text = source("models.py")
    otp_model = text.split("class OnlineOrderDeliveryOtp", 1)[1].split("class CustomerPasswordReset", 1)[0]
    assert "otp_ciphertext" in otp_model
    assert "otp_display" not in otp_model


def test_guest_tracking_exposes_otp_only_after_hmac_and_phone_checks():
    text = source("online_store.py")
    guest = text.split("def guest_track_order", 1)[1].split('@router.post("/order/{order_id}/rating")', 1)[0]
    assert "customer.phone != phone.strip()" in guest
    assert "hmac.compare_digest" in guest
    assert "_decrypt_delivery_otp(active_otp.otp_ciphertext)" in guest


def test_pickup_is_allowed_without_delivery_fee_when_pickup_is_enabled():
    profile = SimpleNamespace(
        online_setup_fee=0,
        online_min_order=0,
        online_delivery_fee=75,
        online_offer_delivery=False,
        online_offer_pickup=True,
        online_accept_cod=True,
        online_accept_online=False,
    )
    result = _compute_online_order_pricing(
        db=None,
        shop_id=1,
        profile=profile,
        items_subtotal=100,
        payment_method="COD",
        raw_coupon_code=None,
        fulfillment_method="PICKUP",
    )
    assert result["fulfillment_method"] == "PICKUP"
    assert result["delivery_charge"] == 0
    assert result["total_amount"] == 100


def test_checkout_rejects_unavailable_selected_fulfillment():
    profile = SimpleNamespace(
        online_setup_fee=0,
        online_min_order=0,
        online_delivery_fee=25,
        online_offer_delivery=False,
        online_offer_pickup=True,
        online_accept_cod=True,
        online_accept_online=False,
    )
    with pytest.raises(HTTPException) as exc:
        _compute_online_order_pricing(
            db=None,
            shop_id=1,
            profile=profile,
            items_subtotal=100,
            payment_method="COD",
            raw_coupon_code=None,
            fulfillment_method="DELIVERY",
        )
    assert exc.value.status_code == 400


def test_invoice_payment_derived_statuses_cannot_be_set_manually():
    for status in ("PAID", "PARTIAL"):
        with pytest.raises(HTTPException) as exc:
            _validate_invoice_update_status(status)
        assert exc.value.status_code == 422


def test_invoice_update_rejects_removed_payment_fields():
    with pytest.raises(ValidationError):
        InvoiceUpdate.model_validate({"paid_amount": 100, "payment_status": "PAID"})


def test_invoice_delete_uses_stock_movements_and_blocks_online_order_invoices():
    text = source("invoices_billing.py")
    delete = text.split('@router.delete("/{invoice_id}")', 1)[1]
    assert 'str(invoice.source or "").upper() == "ONLINE_ORDER"' in delete
    assert 'StockMovement.movement_type == "OUT"' in delete
    assert 'movement_type="IN"' in delete
    assert "idempotency_key=reversal_key" in delete
    assert "Payment.invoice_id == invoice.id" in delete


def test_sale_loss_expense_is_linked_to_invoice():
    text = source("invoices_billing.py")
    block = text.split("def _record_below_cost_sale_loss", 1)[1].split("def _apply_payment_write", 1)[0]
    assert "reference_id=invoice_number" in block


def test_operations_migration_downgrade_never_drops_preexisting_tables():
    text = source("alembic/versions/062_missing_ops_audit_tables.py")
    downgrade = text.split("def downgrade", 1)[1]
    assert "op.drop_table" not in downgrade
    assert "preserve all data-bearing objects" in downgrade


def test_audit_failure_does_not_rollback_the_callers_session():
    text = source("audit_logging.py")
    method = text.split("def log_action", 1)[1].split("def get_user_audit_history", 1)[0]
    assert "Session(bind=db.get_bind()" in method
    assert "audit_db.rollback()" in method
    assert "\n            db.rollback()" not in method



def test_guest_pickup_mode_is_persisted_for_owner_and_customer_views():
    text = source("online_store.py")
    guest = text.split("def place_guest_order", 1)[1].split("def _guest_phone_matches_verified", 1)[0]
    assert 'fulfillment_method=pricing["fulfillment_method"]' in guest
    assert '"fulfillment_method": order.fulfillment_method or "DELIVERY"' in text
    assert '"fulfillment_method": o.fulfillment_method or "DELIVERY"' in text


def test_welcome_email_is_persisted_against_customer_identity():
    online = source("online_store.py")
    register = online.split("def register_customer", 1)[1].split('@router.post("/customer/login")', 1)[0]
    assert "EmailNotificationService.create_notification" in register
    assert "customer_id=customer.id" in register
    email = source("email_notifications.py")
    model = email.split("class EmailNotification(Base)", 1)[1].split("class EmailNotificationService", 1)[0]
    assert "customer_id = Column" in model
    assert "user_id = Column" in model and "nullable=True" in model


def test_email_customer_reference_and_order_fields_are_migrated():
    migration = source("alembic/versions/063_preproduction_integrity_hardening.py")
    assert '"customer_id" not in columns' in migration
    assert '"fulfillment_method" not in columns' in migration
    assert '"otp_ciphertext" not in columns' in migration
    assert '"otp_display" in columns' in migration

def test_retired_qr_bill_routes_return_gone():
    text = source("legacy_bill_routes.py")
    assert "status_code=410" in text
    app = source("app.py")
    assert 'api.include_router(legacy_bill_router, prefix="/bill"' in app
