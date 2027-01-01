"""
🧾 INVOICES & BILLING API — AI Shop Pro Enterprise Backend
Covers:
  - Generate invoices
  - Accept offline-synced invoices from app (`/sync` endpoints)
  - Auto-deduct inventory
  - Auto-log in Universal Transactions
  - GST extraction and filtering
"""

from typing import Optional, List, Any
import re
import hashlib
import hmac
import json
import os
import secrets
from datetime import datetime, date, timedelta, timezone
from datetime_utils import utc_now_naive
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, BackgroundTasks, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, validator
from sqlalchemy import or_, and_, desc, func, cast, Integer, text
from sqlalchemy.orm import Session, joinedload
from sqlalchemy.orm.attributes import set_committed_value
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import logging
from sqlalchemy.exc import IntegrityError

from db import get_db
from models import (
    Invoice, InvoiceLineItem, Product, Customer, FlashSale,
    UniversalTransaction, StockMovement, ShopExpense, Payment, PaymentMethod,
    PaymentStatus, InvoiceStatus, OnlineOrder, ShopProfile, VerifiedPaymentIntent,
    Worker, WorkerIdentityArchive,
)
from security import owner_only, worker_or_owner, sanitize_input, resolve_shop_id
from staff_sales import get_billing_actor
from realtime import publish_realtime_event
from durable_sync import append_sync_event
from audit_logging import AuditAction, AuditService

router = APIRouter(prefix="/api/invoices", tags=["invoices & billing"])
logger = logging.getLogger(__name__)


def _resolve_invoice_seller_identity(db: Session, actor: dict, shop_id: int):
    """Resolve seller identity from validated auth, never client-supplied data."""
    worker_id = actor.get("worker_id")
    if not worker_id:
        return "OWNER", None, None
    try:
        worker_id = int(worker_id)
    except (TypeError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid worker billing identity.")

    worker = db.query(Worker).filter(
        Worker.id == worker_id,
        Worker.shopkeeper_id == int(shop_id),
    ).with_for_update().first()
    if worker is not None:
        if str(worker.status or "active").strip().casefold() != "active":
            raise HTTPException(status_code=401, detail="Worker billing access is no longer active.")
        if not actor.get("offline_attribution") and not worker.billing_pin_hash:
            raise HTTPException(status_code=401, detail="Worker billing access is no longer active.")
        return "AUTHENTICATED_WORKER", worker_id, str(worker.name or actor.get("worker_name") or "Worker")[:100]

    # Only the sync-only offline proof flow may write after a worker is deleted.
    if not actor.get("offline_attribution"):
        raise HTTPException(status_code=401, detail="Worker billing access is no longer active.")
    archived = db.query(WorkerIdentityArchive).filter(
        WorkerIdentityArchive.worker_id == worker_id,
        WorkerIdentityArchive.shop_id == int(shop_id),
    ).first()
    if archived is None:
        raise HTTPException(status_code=401, detail="Archived worker identity is unavailable.")
    return "AUTHENTICATED_WORKER", worker_id, str(archived.worker_name or actor.get("worker_name") or "Worker")[:100]


def _invoice_seller_matches(existing: Invoice, seller_source: str, worker_id: int | None) -> bool:
    stored_source = str(existing.seller_attribution_source or "OWNER").upper()
    stored_worker_id = existing.sold_by_worker_id_snapshot or existing.sold_by_worker_id
    return stored_source == seller_source and stored_worker_id == worker_id


def _invoice_replay_matches(existing: Invoice, data: "InvoiceSyncCreate", invoice_number: str) -> bool:
    """Treat an offline retry as idempotent only when immutable sale facts match.

    Paid state is intentionally excluded because a later payment may legitimately
    update an invoice after the original offline sale has synced.
    """
    def _money(value) -> Decimal:
        return Decimal(str(value or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    def _name(value) -> str:
        return re.sub(r"\s+", " ", str(value or "")).strip().casefold()

    try:
        if not data.invoice_date:
            return False
        if str(existing.invoice_number or "").strip() != invoice_number:
            return False
        if _money(existing.total_amount) != _money(data.total_amount):
            return False
        if _money(existing.tax) != _money(data.tax):
            return False
        parsed_date = datetime.strptime(data.invoice_date, "%Y-%m-%d").date()
        if existing.invoice_date != parsed_date:
            return False
        if data.customer_phone and _name(existing.customer_phone) != _name(data.customer_phone):
            return False
        if data.customer_name and _name(existing.customer_name) != _name(data.customer_name):
            return False

        stored_lines = list(getattr(existing, "line_items", []) or [])
        # A replay without line items cannot prove that an invoice with
        # persisted lines is the same sale. Treat incomplete retry payloads as
        # conflicts rather than silently acknowledging a potentially different
        # transaction as already synced.
        if data.line_items is None:
            return len(stored_lines) == 0
        if len(stored_lines) != len(data.line_items):
            return False
        incoming = sorted(
            (_name(line.product_name),
             Decimal(str(line.quantity)).quantize(Decimal("0.001")),
             _money(line.unit_price))
            for line in data.line_items
        )
        persisted = sorted(
            (_name(line.description),
             Decimal(str(line.quantity)).quantize(Decimal("0.001")),
             _money(line.unit_price))
            for line in stored_lines
        )
        return incoming == persisted
    except (ArithmeticError, TypeError, ValueError):
        return False


def _already_synced_invoice(existing: Invoice) -> dict:
    return {
        "message": "Invoice already synced; canonical server record returned.",
        "invoice_id": existing.id,
        "invoice_number": existing.invoice_number,
        "offline_id": existing.offline_id,
        "status": "ALREADY_SYNCED",
        "total_amount": float(existing.total_amount or 0),
        "paid_amount": float(existing.paid_amount or 0),
        "payment_status": (
            existing.payment_status.value
            if hasattr(existing.payment_status, "value")
            else str(existing.payment_status or "")
        ),
        "line_items": [
            {
                "id": line.id,
                "invoice_line_item_id": line.id,
                "invoice_id": line.invoice_id,
                "product_id": line.product_id,
                "product_name": line.description,
                "quantity": float(line.quantity),
                "unit_price": float(line.unit_price),
                "discount_amount": float(line.discount_amount or 0),
                "total": float(line.line_total),
            }
            for line in (getattr(existing, "line_items", []) or [])
        ],
    }


def _parse_client_timestamp(raw: Optional[str]) -> Optional[datetime]:
    """Normalize an ISO-8601 phone timestamp to naive UTC for DateTime columns."""
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed
    except (TypeError, ValueError, OverflowError):
        return None


def _invoice_event_timestamp(invoice: Invoice) -> datetime:
    """Return the sale event time in naive UTC for DateTime database columns."""
    timestamp = getattr(invoice, "created_at", None)
    if timestamp is None:
        return utc_now_naive()
    if timestamp.tzinfo is not None:
        return timestamp.astimezone(timezone.utc).replace(tzinfo=None)
    return timestamp


def _initial_invoice_payment_sync_event(
    *,
    shop_id: int,
    invoice: Invoice,
    payment: Payment,
) -> dict:
    """Build a complete payment.updated event for the invoice's initial receipt."""
    payment_status = (
        invoice.payment_status.value
        if hasattr(invoice.payment_status, "value")
        else str(invoice.payment_status)
    )
    payment_method = (
        payment.payment_method.value
        if hasattr(payment.payment_method, "value")
        else str(payment.payment_method)
    )
    return {
        "event_id": str(uuid.uuid4()),
        "type": "payment.updated",
        "shop_id": int(shop_id),
        "invoice_id": int(invoice.id),
        "invoice_number": str(invoice.invoice_number),
        "amount": float(payment.amount or 0),
        "paid_amount": float(invoice.paid_amount or 0),
        "payment_status": payment_status,
        "payment_method": payment_method,
        "source": payment.source,
        "verification_status": payment.verification_status,
    }


def _resolve_invoice_sync_payment_state(
    total_amount,
    paid_amount,
    is_borrow: Optional[bool],
    notes: Optional[str],
    payment_method: Optional[str],
):
    """Return canonical paid amount, document status, and payment status.

    Only a checkout explicitly marked CASH can default zero received to a full
    cash receipt. Older clients are repaired only when invoice notes explicitly
    identify both cash and a regular (not borrow) sale. Online/unlabelled records
    with no receipt are never assumed to be paid.
    """
    total = Decimal(str(total_amount or 0)).quantize(Decimal("0.01"))
    paid = Decimal(str(paid_amount or 0)).quantize(Decimal("0.01"))
    note_text = str(notes or "").casefold()
    method_text = str(payment_method or "").strip().casefold().replace("_", " ").replace("-", " ")
    explicit_cash_method = method_text in {"cash", "cod", "cash on delivery"}
    cash_in_legacy_note = "payment via cash" in note_text
    legacy_regular_cash_sale = (
        "regular sale" in note_text
        and "borrow invoice" not in note_text
        and cash_in_legacy_note
    )

    if paid == Decimal("0.00") and (
        (is_borrow is False and (explicit_cash_method or cash_in_legacy_note))
        or (is_borrow is None and legacy_regular_cash_sale)
    ):
        paid = total

    paid = min(max(paid, Decimal("0.00")), total)
    if total > Decimal("0.00") and paid > Decimal("0.00") and paid >= total - Decimal("0.01"):
        return float(total), "PAID", "PAID"
    if paid > Decimal("0.00"):
        return float(paid), "PARTIAL", "PARTIAL"
    return 0.0, "SENT", "UNPAID"


# =====================
# SCHEMAS
# =====================
class InvoiceLineItemCreate(BaseModel):
    product_id: Optional[int] = Field(default=None, gt=0)
    product_name: str
    # False marks a cashier-reviewed custom line that must never affect stock.
    # Default true preserves behaviour for clients that do not send this field.
    stock_tracked: bool = True
    # Decimal is intentional: Product.current_stock is PostgreSQL NUMERIC,
    # so quantities must use the same numeric type during inventory arithmetic.
    quantity: Decimal = Field(..., gt=0)
    unit_price: Decimal = Field(..., ge=0)
    discount_amount: Decimal = Field(Decimal("0"), ge=0)
    discount_reason: Optional[str] = Field(default=None, max_length=120)
    discount_source: Optional[str] = Field(default=None, max_length=50)


def _normalize_invoice_product_identity_name(value: Any) -> str:
    """Normalize case and whitespace only; retain pack-size identity tokens."""
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def _assert_invoice_product_identity(product: Product, submitted_name: str) -> None:
    canonical = _normalize_invoice_product_identity_name(product.product_name)
    submitted = _normalize_invoice_product_identity_name(submitted_name)
    if not canonical or canonical != submitted:
        raise HTTPException(
            status_code=409,
            detail=(
                "The selected product ID does not match the product name on this invoice line. "
                "Choose the exact catalog item again; stock was not changed."
            ),
        )


def _calculate_offline_stock_deduction(current_stock: Any, requested_quantity: Any) -> tuple[Decimal, Decimal, Decimal]:
    """Return (available, actually deducted, shortage) for a completed offline sale.

    The sale remains recorded even when the server's stock snapshot is stale,
    but the stock movement ledger must record only the quantity actually
    removed from the persisted on-hand balance.
    """
    available = max(Decimal("0"), Decimal(str(current_stock or 0)))
    requested = Decimal(str(requested_quantity))
    if not requested.is_finite() or requested <= Decimal("0"):
        raise ValueError("Requested stock quantity must be a finite positive number.")
    deducted = min(available, requested)
    shortage = requested - deducted
    return available, deducted, shortage


def _resolve_invoice_stock_product(
    db: Session,
    shop_id: int,
    item: InvoiceLineItemCreate,
    *,
    allow_name_fallback: bool = True,
) -> Optional[Product]:
    """Resolve shop-owned stock and reject explicit product-ID/name mismatches."""
    if item.product_id is not None:
        product = (
            db.query(Product)
            .filter(Product.id == item.product_id, Product.user_id == shop_id)
            # Lock at first read; a later lock would not refresh this object.
            .with_for_update()
            .first()
        )
        if product is None:
            raise HTTPException(
                status_code=409,
                detail="The selected product is not available in this shop. Stock was not changed.",
            )
        _assert_invoice_product_identity(product, item.product_name)
        return product
    if not allow_name_fallback:
        return None
    return (
        db.query(Product)
        .filter(
            func.lower(Product.product_name) == item.product_name.lower().strip(),
            Product.user_id == shop_id,
        )
        .with_for_update()
        .first()
    )


def _resolve_synced_sale_product(
    db: Session, shop_id: int, item: InvoiceLineItemCreate
) -> Optional[Product]:
    """Resolve stock for a sale that already happened at the counter.

    If the original product ID is stale or its name changed, use a unique
    same-shop product with the sold name. If no unique match exists, preserve
    the sale line without changing stock.
    """
    try:
        return _resolve_invoice_stock_product(db, shop_id, item)
    except HTTPException as error:
        if error.status_code != 409:
            raise
        matches = (
            db.query(Product)
            .filter(
                func.lower(Product.product_name) == item.product_name.lower().strip(),
                Product.user_id == shop_id,
            )
            .with_for_update()
            .limit(2)
            .all()
        )
        product = matches[0] if len(matches) == 1 else None
        logger.warning(
            "SYNCED SALE PRODUCT CHANGED: shop=%s sent_id=%s matched_id=%s",
            shop_id, item.product_id, product.id if product else None,
        )
        item.product_id = product.id if product else None
        item.stock_tracked = product is not None
        return product


class InvoiceSyncCreate(BaseModel):
    invoice_number: str
    offline_id: Optional[str] = None
    customer_phone: Optional[str] = None
    customer_name: Optional[str] = None
    total_amount: float = Field(..., ge=0)
    paid_amount: float = Field(0, ge=0)
    tax: float = Field(0, ge=0)

    @validator("total_amount", "paid_amount", "tax", pre=True)
    def normalize_money_to_paise(cls, value):
        """Normalize monetary inputs before validation or persistence.

        A float's extra binary precision must not leak into invoice balances.
        Once rounded to paise, every later comparison uses the same currency
        precision as the stored NUMERIC financial fields.
        """
        try:
            amount = Decimal(str(value))
            if not amount.is_finite() or amount < 0:
                raise ValueError("Monetary amounts must be finite and non-negative.")
            return float(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError("Monetary amounts must be finite and non-negative.") from exc

    @validator("paid_amount")
    def paid_amount_must_not_exceed_total(cls, value, values):
        total = values.get("total_amount")
        if total is not None and value > total:
            raise ValueError("paid_amount cannot exceed total_amount.")
        return value

    @validator("tax")
    def tax_must_not_exceed_total(cls, value, values):
        total = values.get("total_amount")
        if total is not None and value > total:
            raise ValueError("tax cannot exceed total_amount.")
        return value
    payment_status: str = "PAID"
    is_borrow: Optional[bool] = None
    payment_method: Optional[str] = Field(default=None, max_length=50)
    line_items: Optional[List[InvoiceLineItemCreate]] = None
    invoice_date: Optional[str] = None
    sale_timestamp: Optional[str] = None
    due_date: Optional[str] = None
    notes: Optional[str] = None
    # Seller attribution is derived from the authenticated server-side
    # billing session. Client-supplied worker IDs are deliberately not accepted.
    
    @validator('line_items')
    def validate_line_items(cls, v):
        if v is not None and len(v) > 0:
            for item in v:
                if not item.product_name or item.product_name.strip().lower() in ['unknown', 'unknown item', '??']:
                    raise ValueError(f'Invalid product name: {item.product_name}')
        return v

class InvoiceLineItemResponse(BaseModel):
    id: int
    product_id: Optional[int]
    description: Optional[str]
    quantity: float
    unit_price: float
    discount_amount: float = 0
    line_total: float
    
    class Config:
        from_attributes = True

class InvoiceResponse(BaseModel):
    id: int
    invoice_number: str
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    subtotal: float = 0
    tax: float = 0
    total_amount: float
    paid_amount: float
    status: str
    payment_status: str
    payment_method: Optional[str] = None
    source: Optional[str] = None
    invoice_date: date
    due_date: Optional[date] = None
    created_at: datetime
    voided_at: Optional[datetime] = None
    voided_by_user_id: Optional[int] = None
    void_reason: Optional[str] = None
    line_items: List[InvoiceLineItemResponse] = []

    class Config:
        from_attributes = True


class PaymentWriteRequest(BaseModel):
    invoice_id: Optional[int] = None
    invoice_number: Optional[str] = None
    amount: Optional[float] = Field(None, gt=0)
    paid_amount: Optional[float] = Field(None, ge=0)
    payment_method: str = "ONLINE"
    reference_id: Optional[str] = Field(default=None, max_length=100)
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    payer_name: Optional[str] = Field(default=None, max_length=120)
    source: str = Field(default="PAYMENT_DETECTION", max_length=50)
    timestamp: Optional[str] = None
    notes: Optional[str] = Field(default=None, max_length=500)

class PaymentIntentCreate(BaseModel):
    invoice_id: int = Field(..., gt=0)


class ProviderPaymentWebhook(BaseModel):
    """Normalized signed callback contract required from a bank/PSP adapter."""
    provider: str = Field(..., min_length=2, max_length=40)
    event_id: str = Field(..., min_length=1, max_length=128)
    intent_reference: str = Field(..., min_length=8, max_length=64)
    provider_transaction_id: str = Field(..., min_length=1, max_length=128)
    amount_paise: int = Field(..., gt=0)
    currency: str = Field(..., min_length=3, max_length=3)
    destination_vpa: str = Field(..., min_length=3, max_length=100)
    status: str = Field(..., min_length=1, max_length=32)


def _require_payment_webhook_secret() -> str:
    secret = os.getenv("PAYMENT_VERIFICATION_WEBHOOK_SECRET", "").strip()
    if len(secret) < 32:
        raise HTTPException(
            status_code=503,
            detail="Signed payment-provider verification is not configured.",
        )
    return secret


def _verify_payment_webhook_signature(
    raw_body: bytes,
    supplied_signature: str,
    secret: Optional[str] = None,
) -> None:
    """Verify HMAC-SHA256 over the exact raw request body."""
    signing_secret = (secret or _require_payment_webhook_secret()).strip()
    if len(signing_secret) < 32:
        raise HTTPException(status_code=503, detail="Payment webhook secret is too short.")
    candidate = (supplied_signature or "").strip()
    if candidate.lower().startswith("sha256="):
        candidate = candidate[7:]
    expected = hmac.new(
        signing_secret.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()
    if not candidate or not hmac.compare_digest(expected, candidate.lower()):
        raise HTTPException(status_code=401, detail="Invalid payment-provider signature.")


def _money_to_paise(value) -> int:
    try:
        amount = Decimal(str(value or 0))
        if not amount.is_finite() or amount < 0:
            raise ValueError("amount must be finite and non-negative")
        return int(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) * 100)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Invalid INR amount.") from exc


def _normalize_payment_vpa(value: Optional[str]) -> str:
    normalized = str(value or "").strip().casefold()
    if not normalized or any(character.isspace() for character in normalized):
        return ""
    if normalized.count("@") != 1:
        return ""
    local_part, handle = normalized.split("@", 1)
    if not local_part or not handle:
        return ""
    return normalized


def _validate_payment_provider_fields(
    payload: ProviderPaymentWebhook,
    intent: VerifiedPaymentIntent,
    shop_profile: ShopProfile,
) -> None:
    """Fail closed unless a signed PSP event matches the original intent exactly."""
    if payload.provider.strip().casefold() != str(intent.provider or "").strip().casefold():
        raise HTTPException(status_code=409, detail="Payment provider does not match intent.")
    if payload.currency.strip().upper() != "INR" or str(intent.currency or "").upper() != "INR":
        raise HTTPException(status_code=409, detail="Only exact INR payments can settle this intent.")
    if int(payload.amount_paise) != int(intent.amount_paise):
        raise HTTPException(status_code=409, detail="Payment amount does not match the invoice intent.")

    expected_vpa = _normalize_payment_vpa(intent.destination_vpa)
    callback_vpa = _normalize_payment_vpa(payload.destination_vpa)
    current_vpa = _normalize_payment_vpa(getattr(shop_profile, "upi_id", None))
    if not expected_vpa or callback_vpa != expected_vpa:
        raise HTTPException(status_code=409, detail="Payment destination does not match the intent.")
    if current_vpa != expected_vpa:
        raise HTTPException(
            status_code=409,
            detail="Shop UPI destination changed after this intent was created.",
        )


def _payment_intent_ttl_minutes() -> int:
    try:
        configured = int(os.getenv("PAYMENT_INTENT_TTL_MINUTES", "15"))
    except (TypeError, ValueError):
        configured = 15
    return max(5, min(configured, 60))



def _payment_status_for(invoice: Invoice) -> PaymentStatus:
    total = Decimal(str(invoice.total_amount or 0))
    paid = Decimal(str(invoice.paid_amount or 0))
    if paid >= total - Decimal("0.01"):
        return PaymentStatus.PAID
    if paid > Decimal("0.01"):
        return PaymentStatus.PARTIAL
    return PaymentStatus.UNPAID


def _normalize_invoice_payment_method(value: Optional[str], default: str = "CASH") -> str:
    """Normalize client labels to the canonical invoice payment-method values."""
    raw = str(value or "").strip().upper().replace("-", "_").replace(" ", "_")
    aliases = {
        "COD": "CASH",
        "CASH_ON_DELIVERY": "CASH",
        "UPI": "ONLINE",
        "DIGITAL": "ONLINE",
        "NET_BANKING": "ONLINE",
        "NETBANKING": "ONLINE",
        "BANK_TRANSFER": "TRANSFER",
        "CHEQUE": "CHEQUE",
        "CHECK": "CHEQUE",
    }
    normalized = aliases.get(raw, raw)
    allowed = {"CASH", "CARD", "TRANSFER", "CHEQUE", "ONLINE"}
    return normalized if normalized in allowed else default


def _normalize_new_invoice_payment_state(invoice: Invoice) -> PaymentStatus:
    """Payment status must match recorded money, not a client-side default label."""
    state = _payment_status_for(invoice)
    invoice.payment_status = state
    if state == PaymentStatus.PAID:
        invoice.status = InvoiceStatus.PAID
    elif state == PaymentStatus.PARTIAL:
        invoice.status = InvoiceStatus.PARTIAL
    else:
        invoice.status = InvoiceStatus.SENT
    return state


def _calculate_sale_loss(*, purchase_price, quantity, net_sale_amount) -> Decimal:
    """Return the non-negative shortfall versus recorded cost, excluding sales tax."""
    try:
        cost_per_unit = Decimal(str(purchase_price or 0))
        qty = Decimal(str(quantity or 0))
        net_sold = Decimal(str(net_sale_amount or 0))
    except Exception:
        return Decimal("0.00")
    if (
        not cost_per_unit.is_finite()
        or not qty.is_finite()
        or not net_sold.is_finite()
        or cost_per_unit <= 0
        or qty <= 0
    ):
        return Decimal("0.00")
    total_cost = (cost_per_unit * qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    net_sold = max(Decimal("0"), net_sold).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return max(Decimal("0.00"), total_cost - net_sold).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )


def _record_below_cost_sale_loss(
    *,
    db: Session,
    shop_id: int,
    invoice_number: str,
    sale_date: date,
    product: Product,
    quantity,
    net_sale_amount,
) -> Decimal:
    """Persist below-cost loss into the shop expense ledger and universal P&L journal."""
    purchase_price = getattr(product, "purchase_price", None)
    loss_amount = _calculate_sale_loss(
        purchase_price=purchase_price,
        quantity=quantity,
        net_sale_amount=net_sale_amount,
    )
    if loss_amount <= Decimal("0"):
        return Decimal("0.00")

    name = sanitize_input(str(product.product_name or "Catalog product"), "product_name")
    cost = Decimal(str(purchase_price)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    description = (
        f"Sold {name} below cost: qty {quantity}, cost ₹{cost:.2f}/unit, "
        f"net sale ₹{Decimal(str(net_sale_amount or 0)):.2f}; invoice {invoice_number}"
    )[:200]
    db.add(
        ShopExpense(
            shop_id=shop_id,
            category="SALE_LOSS",
            amount=loss_amount,
            description=description,
            reference_id=invoice_number,
            expense_date=sale_date,
            payment_method="non_cash_adjustment",
        )
    )
    db.add(
        UniversalTransaction(
            shop_id=shop_id,
            tx_type="EXPENSE",
            category="SALE_LOSS",
            amount=loss_amount,
            reference_id=invoice_number,
            description=description,
            tx_date=datetime.combine(sale_date, datetime.min.time()),
        )
    )
    logger.info(
        "SALE BELOW COST: shop=%s invoice=%s product_id=%s quantity=%s loss=%s",
        shop_id,
        invoice_number,
        product.id,
        quantity,
        loss_amount,
    )
    return loss_amount


def _scoped_payment_key(shop_id: int, raw_key: Optional[str]) -> Optional[str]:
    if not raw_key:
        return None
    digest = hashlib.sha256(f"{int(shop_id)}:{raw_key}".encode("utf-8")).hexdigest()[:40]
    return f"p:{digest}"


def _build_initial_invoice_payment(
    *,
    invoice: Invoice,
    shop_id: int,
    amount,
    payment_method: Optional[str],
    happened_at: Optional[datetime],
    source: str,
) -> Optional[Payment]:
    """Persist owner-reported money received at invoice creation in the payment ledger.

    This is deliberately not provider-verified. Only the signed webhook path may
    set PROVIDER_VERIFIED; an offline/mobile declaration remains OWNER_RECORDED.
    """
    value = Decimal(str(amount or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if not value.is_finite() or value <= Decimal("0.00"):
        return None

    method_name = _normalize_invoice_payment_method(payment_method)
    method = PaymentMethod.__members__.get(method_name, PaymentMethod.CASH)
    stable_key = _scoped_payment_key(shop_id, f"initial-invoice:{invoice.id}")
    fingerprint = {
        "kind": "initial_invoice_receipt",
        "shop_id": int(shop_id),
        "invoice_id": int(invoice.id),
        "amount": str(value),
        "payment_method": method.value,
        "source": source,
    }
    payload_hash = hashlib.sha256(
        json.dumps(fingerprint, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return Payment(
        invoice_id=invoice.id,
        payment_method=method,
        amount=value,
        payment_date=happened_at or datetime.utcnow(),
        reference_number=None,
        notes=f"Initial owner-reported receipt when invoice was created ({source}).",
        idempotency_key=stable_key,
        idempotency_payload_hash=payload_hash,
        source=source,
        verification_status="OWNER_RECORDED",
    )


def _payment_request_fingerprint(data: PaymentWriteRequest, mode: str) -> str:
    payload = {
        "mode": mode,
        "invoice_id": data.invoice_id,
        "invoice_number": (data.invoice_number or "").strip(),
        "amount": str(Decimal(str(data.amount)).quantize(Decimal("0.01"))) if data.amount is not None else None,
        "paid_amount": str(Decimal(str(data.paid_amount)).quantize(Decimal("0.01"))) if data.paid_amount is not None else None,
        "payment_method": (data.payment_method or "ONLINE").upper().strip(),
        "timestamp": str(data.timestamp or ""),
        "reference_id": (data.reference_id or "").strip(),
        "notes": (data.notes or "").strip(),
        "source": (data.source or "").strip(),
        "payer_name": (data.payer_name or "").strip(),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()


def _assert_payment_replay_matches(existing, existing_invoice, data, mode: str, request_hash: str) -> None:
    if data.invoice_id is not None and data.invoice_id != existing.invoice_id:
        raise HTTPException(status_code=409, detail="Idempotency key was already used for a different invoice.")
    if data.invoice_number and data.invoice_number.strip() and existing_invoice is not None:
        if data.invoice_number.strip() != existing_invoice.invoice_number:
            raise HTTPException(status_code=409, detail="Idempotency key was already used for a different invoice.")

    saved_hash = getattr(existing, "idempotency_payload_hash", None)
    if saved_hash:
        if not hmac.compare_digest(saved_hash, request_hash):
            raise HTTPException(status_code=409, detail="Idempotency key was already used with a different payment payload.")
        return

    raise HTTPException(
        status_code=409,
        detail="This legacy payment retry cannot be verified safely. Reconcile the invoice before retrying.",
    )


def _apply_payment_write(
    *,
    data: PaymentWriteRequest,
    db: Session,
    shop_id: int,
    mode: str,
    commit_transaction: bool = True,
    verified_provider: bool = False,
):
    """Record a payment; callers may join it to a larger atomic transaction."""
    if data.amount is None and data.paid_amount is None:
        raise HTTPException(
            status_code=400,
            detail="Provide either amount or paid_amount.",
        )

    raw_idempotency_key = (data.idempotency_key or "").strip() or None
    idempotency_key = _scoped_payment_key(shop_id, raw_idempotency_key)
    payment_payload_hash = _payment_request_fingerprint(data, mode)
    if idempotency_key:
        existing = (
            db.query(Payment)
            .join(Invoice, Payment.invoice_id == Invoice.id)
            .filter(
                Invoice.user_id == shop_id,
                # Legacy rows stored the raw client key.
                Payment.idempotency_key.in_([idempotency_key, raw_idempotency_key]),
            )
            .first()
        )
        if existing:
            existing_invoice = (
                db.query(Invoice)
                .filter(
                    Invoice.id == existing.invoice_id,
                    Invoice.user_id == shop_id,
                )
                .first()
            )
            if existing_invoice is None:
                raise HTTPException(status_code=404, detail="Payment invoice not found.")
            _assert_payment_replay_matches(existing, existing_invoice, data, mode, payment_payload_hash)
            return {
                "success": True,
                "duplicate": True,
                "payment_id": existing.id,
                "invoice_id": existing_invoice.id,
                "invoice_number": existing_invoice.invoice_number,
                "applied_amount": float(existing.amount or 0),
                "paid_amount": float(existing_invoice.paid_amount or 0),
                "payment_status": (
                    existing_invoice.payment_status.value
                    if hasattr(existing_invoice.payment_status, "value")
                    else str(existing_invoice.payment_status)
                ),
                "message": "Payment already recorded (idempotent retry).",
            }

    if data.invoice_id is None and not (data.invoice_number and data.invoice_number.strip()):
        raise HTTPException(
            status_code=400,
            detail="invoice_id or invoice_number is required for a payment write.",
        )

    invoice_query = db.query(Invoice).filter(
        Invoice.user_id == shop_id,
        Invoice.status != InvoiceStatus.CANCELLED,
    )
    if data.invoice_id is not None:
        invoice_query = invoice_query.filter(Invoice.id == data.invoice_id)
    else:
        invoice_query = invoice_query.filter(
            Invoice.invoice_number == data.invoice_number.strip()
        )

    invoice = invoice_query.with_for_update().first()
    if invoice is None:
        raise HTTPException(status_code=404, detail="Invoice not found.")

    total = Decimal(str(invoice.total_amount or 0))
    current_paid = Decimal(str(invoice.paid_amount or 0))

    if mode == "delta":
        delta = Decimal(str(data.amount or 0))
    else:
        target_paid = Decimal(str(data.paid_amount if data.paid_amount is not None else 0))
        if target_paid < current_paid - Decimal("0.01"):
            raise HTTPException(
                status_code=400,
                detail="paid_amount cannot reduce an invoice's existing paid amount.",
            )
        delta = target_paid - current_paid

    if delta <= Decimal("0.01"):
        status_value = _payment_status_for(invoice)
        invoice.payment_status = status_value
        if status_value == PaymentStatus.PAID:
            invoice.status = InvoiceStatus.PAID
        elif status_value == PaymentStatus.PARTIAL:
            invoice.status = InvoiceStatus.PARTIAL
        return {
            "success": True,
            "duplicate": False,
            "no_op": True,
            "payment_id": None,
            "invoice_id": invoice.id,
            "invoice_number": invoice.invoice_number,
            "applied_amount": 0.0,
            "paid_amount": float(invoice.paid_amount or 0),
            "payment_status": status_value.value,
            "message": "Invoice already reflects this payment state.",
        }

    outstanding = max(Decimal("0"), total - current_paid)
    if delta > outstanding + Decimal("0.01"):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Payment exceeds invoice balance. "
                f"Outstanding: ₹{outstanding:.2f}, Received: ₹{delta:.2f}"
            ),
        )

    method_name = (data.payment_method or "ONLINE").upper().strip()
    payment_method = PaymentMethod.__members__.get(method_name)
    if payment_method is None:
        payment_method = PaymentMethod.ONLINE

    new_paid = min(total, current_paid + delta)
    invoice.paid_amount = new_paid
    invoice.payment_status = _payment_status_for(invoice)

    if invoice.payment_status == PaymentStatus.PAID:
        invoice.status = InvoiceStatus.PAID
    elif invoice.payment_status == PaymentStatus.PARTIAL:
        invoice.status = InvoiceStatus.PARTIAL

    payment = Payment(
        invoice_id=invoice.id,
        payment_method=payment_method,
        amount=delta,
        payment_date=_parse_client_timestamp(data.timestamp) or utc_now_naive(),
        reference_number=(data.reference_id or "").strip() or None,
        notes=(
            data.notes
            or (
                f"{data.source} payment"
                + (f" from {data.payer_name.strip()}" if data.payer_name else "")
            )
        ),
        idempotency_key=idempotency_key,
        idempotency_payload_hash=payment_payload_hash if idempotency_key else None,
        source="VERIFIED_PROVIDER_WEBHOOK" if verified_provider else "OWNER_REPORTED",
        verification_status="PROVIDER_VERIFIED" if verified_provider else "OWNER_RECORDED",
    )
    db.add(payment)

    db.add(
        UniversalTransaction(
            shop_id=shop_id,
            tx_type="INCOME",
            category="PAYMENT",
            amount=delta,
            reference_id=invoice.invoice_number,
            description=f"Payment received for invoice {invoice.invoice_number}",
            tx_date=payment.payment_date,
        )
    )

    try:
        # The production DB has a compatibility trigger that records a payment
        # if an ONLINE_ORDER invoice is marked PAID directly. When this canonical
        # writer is doing the same update, tell that trigger not to create a
        # second Payment row; this writer already inserts the idempotent ledger row.
        postgres_payment_guard = db.get_bind().dialect.name == "postgresql"
        if postgres_payment_guard:
            db.connection().execute(
                text("SELECT set_config('retail_mind.payment_write_invoice_id', :invoice_id, true)"),
                {"invoice_id": str(invoice.id)},
            )
        db.flush()
        if postgres_payment_guard:
            db.connection().execute(
                text("SELECT set_config('retail_mind.payment_write_invoice_id', '', true)")
            )
        payment_status = (
            invoice.payment_status.value
            if hasattr(invoice.payment_status, "value")
            else str(invoice.payment_status)
        )
        invoice_status = (
            invoice.status.value
            if hasattr(invoice.status, "value")
            else str(invoice.status)
        )
        payment_events = [
            append_sync_event(db, {
                "event_id": str(uuid.uuid4()),
                "type": "payment.updated",
                "shop_id": shop_id,
                "invoice_id": invoice.id,
                "invoice_number": invoice.invoice_number,
                "amount": float(delta),
                "paid_amount": float(invoice.paid_amount or 0),
                "payment_status": payment_status,
                "payment_id": payment.id,
                "reference_id": (data.reference_id or "").strip() or None,
                "source": data.source,
            }),
            append_sync_event(db, {
                "event_id": str(uuid.uuid4()),
                "type": "invoice.updated",
                "shop_id": shop_id,
                "invoice_id": invoice.id,
                "invoice_number": invoice.invoice_number,
                "paid_amount": float(invoice.paid_amount or 0),
                "payment_status": payment_status,
                "status": invoice_status,
                "source": data.source,
            }),
        ]
        if commit_transaction:
            db.commit()
            db.refresh(invoice)
            db.refresh(payment)
    except IntegrityError:
        db.rollback()
        if idempotency_key:
            existing = (
                db.query(Payment)
                .join(Invoice, Payment.invoice_id == Invoice.id)
                .filter(
                    Invoice.user_id == shop_id,
                    Payment.idempotency_key.in_([idempotency_key, raw_idempotency_key]),
                )
                .first()
            )
            if existing:
                existing_invoice = (
                    db.query(Invoice)
                    .filter(
                        Invoice.id == existing.invoice_id,
                        Invoice.user_id == shop_id,
                    )
                    .first()
                )
                _assert_payment_replay_matches(existing, existing_invoice, data, mode, payment_payload_hash)
                return {
                    "success": True,
                    "duplicate": True,
                    "payment_id": existing.id,
                    "invoice_id": existing.invoice_id,
                    "invoice_number": existing_invoice.invoice_number if existing_invoice else None,
                    "applied_amount": float(existing.amount or 0),
                    "paid_amount": float(existing_invoice.paid_amount or 0) if existing_invoice else 0.0,
                    "payment_status": (
                        existing_invoice.payment_status.value
                        if existing_invoice and hasattr(existing_invoice.payment_status, "value")
                        else str(existing_invoice.payment_status) if existing_invoice else None
                    ),
                    "message": "Payment already recorded (idempotent retry).",
                }
        raise HTTPException(status_code=409, detail="Payment write conflicted with another transaction.")
    except Exception as exc:
        db.rollback()
        logger.error("Payment transaction failed safely: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Payment transaction failed safely.")

    # When the caller composes this payment into a larger transaction,
    # defer audit logging and event publishing until that caller commits.
    if commit_transaction:
        # Business-level audit trail is best-effort and intentionally runs after
        # the financial transaction has committed. A logging failure must never
        # turn a successful payment into an apparent API failure.
        try:
            AuditService.log_action(
                db=db,
                user_id=shop_id,
                action=AuditAction.CREATE,
                table_name="payments",
                record_id=payment.id,
                new_values={
                    "invoice_id": invoice.id,
                    "invoice_number": invoice.invoice_number,
                    "amount": float(delta),
                    "payment_method": payment_method.value,
                    "reference_id": (data.reference_id or "").strip() or None,
                    "source": data.source,
                },
                description=f"Payment recorded for invoice {invoice.invoice_number}",
            )
            AuditService.log_action(
                db=db,
                user_id=shop_id,
                action=AuditAction.UPDATE,
                table_name="invoices",
                record_id=invoice.id,
                new_values={
                    "paid_amount": float(invoice.paid_amount or 0),
                    "payment_status": (
                        invoice.payment_status.value
                        if hasattr(invoice.payment_status, "value")
                        else str(invoice.payment_status)
                    ),
                },
                description=f"Invoice payment state updated for {invoice.invoice_number}",
            )
        except Exception as audit_error:
            logger.warning(
                "Payment audit logging failed after committed transaction: %s",
                audit_error,
            )

        for event in payment_events:
            publish_realtime_event(event)

    return {
        "success": True,
        "duplicate": False,
        "payment_id": payment.id,
        "invoice_id": invoice.id,
        "invoice_number": invoice.invoice_number,
        "applied_amount": float(delta),
        "paid_amount": float(invoice.paid_amount or 0),
        "payment_status": payment_status,
        "events": [] if commit_transaction else payment_events,
        "message": "Payment recorded successfully.",
    }


# =====================
# ENDPOINTS
# =====================

@router.post("/sync")
def sync_offline_invoice(
    data: InvoiceSyncCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_billing_actor),
):
    """
    Accept an invoice generated while the app was offline.
    This creates the invoice, deducts inventory, and logs revenue.
    Uses transaction-based approach for data integrity.
    """
    shop_id = resolve_shop_id(current_user)
    seller_source, seller_worker_id, seller_worker_name = _resolve_invoice_seller_identity(db, current_user, shop_id)
    invoice_number = sanitize_input(data.invoice_number, "invoice_number")

    if data.offline_id:
        existing = db.query(Invoice).filter(
            Invoice.user_id == shop_id,
            Invoice.offline_id == data.offline_id
        ).first()
        if existing:
            if _invoice_replay_matches(existing, data, invoice_number):
                if not _invoice_seller_matches(existing, seller_source, seller_worker_id):
                    raise HTTPException(status_code=409, detail="Invoice retry seller identity does not match the original sale.")
                return _already_synced_invoice(existing)
            raise HTTPException(
                status_code=409,
                detail="offline_id already belongs to an invoice with different immutable sale details.",
            )
    
    existing = db.query(Invoice).filter(
        Invoice.user_id == shop_id,
        Invoice.invoice_number == invoice_number
    ).first()

    if existing:
        if _invoice_replay_matches(existing, data, invoice_number):
            if not _invoice_seller_matches(existing, seller_source, seller_worker_id):
                raise HTTPException(status_code=409, detail="Invoice retry seller identity does not match the original sale.")
            return _already_synced_invoice(existing)
        raise HTTPException(
            status_code=409,
            detail="invoice_number already belongs to a different invoice; refusing to hide a financial conflict.",
        )

    customer_id = None
    if data.customer_phone:
        phone = sanitize_input(data.customer_phone, "customer_phone")
        cust = db.query(Customer).filter(
            Customer.user_id == shop_id,
            Customer.phone == phone
        ).first()
        if not cust:
            cust = Customer(
                user_id=shop_id,
                customer_name=sanitize_input(data.customer_name or "Cash Customer", "customer_name"),
                phone=phone
            )
            db.add(cust)
            db.flush()
        customer_id = cust.id

    if not data.invoice_date:
        raise HTTPException(
            status_code=400,
            detail="invoice_date is required to preserve the sale's business date",
        )
    try:
        inv_date = datetime.strptime(data.invoice_date, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="invoice_date must use YYYY-MM-DD format")
    
    client_timestamp = _parse_client_timestamp(data.sale_timestamp)

    try:
        due_date = datetime.strptime(data.due_date, "%Y-%m-%d").date() if data.due_date else inv_date
    except ValueError:
        due_date = inv_date

    resolved_paid_amount, resolved_invoice_status, resolved_payment_status = (
        _resolve_invoice_sync_payment_state(
            data.total_amount, data.paid_amount, data.is_borrow,
            data.notes, data.payment_method
        )
    )

    try:
        sub_t = Decimal(str(data.total_amount)) - Decimal(str(data.tax))

        now_utc = utc_now_naive()
        active_flash_sale = (
            db.query(FlashSale)
            .filter(
                FlashSale.user_id == shop_id,
                FlashSale.is_active == True,
                FlashSale.end_time > now_utc,
            )
            .order_by(FlashSale.start_time.desc())
            .first()
        )

        prepared_line_items = []
        special_discount_total = Decimal("0")

        if data.line_items and len(data.line_items) > 0:
            for item in data.line_items:
                base_line = (
                    Decimal(str(item.quantity)) * Decimal(str(item.unit_price))
                )
                client_discount = min(
                    base_line,
                    max(Decimal("0"), Decimal(str(item.discount_amount or 0))),
                )

                flash_discount = Decimal("0")
                flash_reason = ""
                product = (
                    _resolve_synced_sale_product(db, shop_id, item)
                    if item.stock_tracked else None
                )

                if active_flash_sale and product:
                    sale_category = (
                        active_flash_sale.category or ""
                    ).strip().lower()
                    product_category = (
                        getattr(product, "category", None) or ""
                    ).strip().lower()
                    applies = (
                        sale_category in {
                            "all", "*", "all products"
                        }
                        or (
                            sale_category
                            and product_category == sale_category
                        )
                    )
                    if applies:
                        flash_discount = (
                            base_line
                            * Decimal(
                                str(active_flash_sale.discount_pct or 0)
                            )
                            / Decimal("100")
                        ).quantize(Decimal("0.01"))
                        flash_discount = min(
                            base_line,
                            max(Decimal("0"), flash_discount),
                        )
                        flash_reason = (
                            f"Special Discount: Flash Sale "
                            f"{float(active_flash_sale.discount_pct):g}%"
                        )

                client_has_flash = "flash sale" in (
                    ((item.discount_reason or "") + " " +
                     (item.discount_source or "")).lower()
                )

                effective_discount = client_discount
                if flash_discount > Decimal("0") and not client_has_flash:
                    effective_discount = min(
                        base_line,
                        client_discount + flash_discount,
                    )
                elif client_has_flash:
                    effective_discount = min(
                        base_line,
                        max(client_discount, flash_discount),
                    )

                special_discount_total += max(
                    Decimal("0"),
                    effective_discount,
                )
                prepared_line_items.append({
                    "item": item,
                    "product": product,
                    "discount_amount": effective_discount,
                    "discount_reason": flash_reason
                        if flash_discount > Decimal("0")
                        else item.discount_reason,
                })

            computed_subtotal = sum(
                (
                    entry["item"].quantity *
                    entry["item"].unit_price
                ) - entry["discount_amount"]
                for entry in prepared_line_items
            )
            computed_subtotal = max(Decimal("0"), computed_subtotal)
            tolerance = max(
                Decimal("0.5"),
                computed_subtotal * Decimal("0.01"),
            )
            if abs(computed_subtotal - sub_t) > tolerance:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Invoice total mismatch: discounted line items "
                        f"sum to {computed_subtotal}, but total_amount - "
                        f"tax = {sub_t}. Please recalculate."
                    ),
                )

        invoice = Invoice(
            user_id=shop_id,
            customer_id=customer_id,
            customer_name=sanitize_input(data.customer_name or "Cash Customer", "customer_name"),
            customer_phone=data.customer_phone,
            invoice_number=invoice_number,
            offline_id=data.offline_id,
            invoice_date=inv_date,
            created_at=client_timestamp or utc_now_naive(),
            due_date=due_date,
            subtotal=float(sub_t),
            tax=data.tax,
            total_amount=data.total_amount,
            paid_amount=resolved_paid_amount,
            status=resolved_invoice_status,
            payment_status=resolved_payment_status,
            payment_method=_normalize_invoice_payment_method(data.payment_method),
            source="OFFLINE_SYNC",
            seller_attribution_source=seller_source,
            notes=sanitize_input(
                (
                    (data.notes or "").strip()
                    + (
                        f" | Special Discount: ₹{special_discount_total:.2f}"
                        if special_discount_total > Decimal("0")
                        else ""
                    )
                ),
                "notes",
            ),
            sold_by_worker_id=seller_worker_id,
            sold_by_worker_id_snapshot=seller_worker_id,
            sold_by_worker_name_snapshot=seller_worker_name,
        )
        db.add(invoice)
        db.flush()

        # Every receipt declared at the counter must have a durable payment row.
        # This stays OWNER_RECORDED until a provider callback independently verifies it.
        initial_payment = None
        if resolved_paid_amount > 0:
            initial_payment = _build_initial_invoice_payment(
                invoice=invoice,
                shop_id=shop_id,
                amount=resolved_paid_amount,
                payment_method=data.payment_method,
                happened_at=client_timestamp or invoice.created_at,
                source="OFFLINE_SYNC",
            )
            if initial_payment is not None:
                db.add(initial_payment)

        inventory_changes = []
        sale_loss_total = Decimal("0.00")
        for prepared in prepared_line_items:
            item = prepared["item"]
            discount_amount = prepared["discount_amount"]
            line_total = max(
                Decimal("0"),
                (item.quantity * item.unit_price) - discount_amount,
            )
            product_id = (
                item.product_id or (
                    prepared["product"].id if prepared["product"] else None
                )
            ) if item.stock_tracked else None

            db_line = InvoiceLineItem(
                invoice_id=invoice.id,
                product_id=product_id,
                description=sanitize_input(item.product_name, "product_name"),
                quantity=item.quantity,
                unit_price=item.unit_price,
                discount_amount=discount_amount,
                line_total=line_total,
            )
            db.add(db_line)

            if not item.stock_tracked:
                product = None
            elif product_id:
                product = db.query(Product).filter(
                    Product.id == product_id,
                    Product.user_id == shop_id
                ).with_for_update().first()
            else:
                product = db.query(Product).filter(
                    func.lower(Product.product_name) ==
                    item.product_name.lower().strip(),
                    Product.user_id == shop_id
                ).with_for_update().first()

            if product:
                current_stock = product.current_stock or Decimal("0")
                # Offline invoices must never be lost just because the
                # server's stock is stale or was already decremented locally.
                # The invoice/sale is the source of truth for the completed sale.
                # Clamp inventory at zero rather than rejecting the financial
                # transaction. This makes offline sync idempotent from the
                # business perspective while still preventing negative stock.
                available_stock, deducted, shortage = _calculate_offline_stock_deduction(
                    current_stock, item.quantity
                )
                product.current_stock = available_stock - deducted

                inventory_changes.append({
                    "product_id": product.id,
                    "quantity": float(item.quantity),
                    "deducted_quantity": float(deducted),
                    "shortage_quantity": float(shortage),
                    "new_stock": float(product.current_stock),
                    "forced_sale": bool(shortage > 0),
                })
                if shortage > 0:
                    logger.warning(
                        "FORCED OFFLINE SALE: product=%s available=%s requested=%s shortage=%s invoice=%s",
                        item.product_name,
                        available_stock,
                        item.quantity,
                        shortage,
                        invoice_number,
                    )

                # A movement is a physical stock delta, not the invoice's
                # requested sale quantity. Recording the full requested amount
                # during a shortage makes the ledger disagree with current_stock.
                if deducted > Decimal("0"):
                    mov = StockMovement(
                        product_id=product.id,
                        movement_type="OUT",
                        quantity=deducted,
                        reason=(
                            "Flash Sale Sale"
                            if prepared["discount_amount"] > 0
                            else ("Offline Sale - Stock Shortage" if shortage > 0 else "Sales Sync")
                        ),
                        reference_id=invoice_number,
                    )
                    db.add(mov)
                sale_loss_total += _record_below_cost_sale_loss(
                    db=db,
                    shop_id=shop_id,
                    invoice_number=invoice_number,
                    sale_date=inv_date,
                    product=product,
                    quantity=item.quantity,
                    net_sale_amount=line_total,
                )

        tx = UniversalTransaction(
            shop_id=shop_id,
            tx_type="INCOME",
            category="SALE",
            amount=resolved_paid_amount,
            reference_id=invoice_number,
            description=f"Sales Sync: {invoice_number}",
            tx_date=_invoice_event_timestamp(invoice),
        )
        db.add(tx)

        # Persist recovery events in the same transaction as the invoice,
        # payments, stock movements, and universal transaction records.
        realtime_events = [{
            "event_id": str(uuid.uuid4()),
            "type": "invoice.created",
            "shop_id": shop_id,
            "invoice_id": invoice.id,
            "invoice_number": invoice.invoice_number,
            "customer_id": customer_id,
            "total_amount": float(invoice.total_amount),
            "paid_amount": float(invoice.paid_amount),
            "payment_status": invoice.payment_status,
            "payment_method": invoice.payment_method,
            "source": invoice.source,
        }]

        if resolved_paid_amount > 0:
            realtime_events.append({
                "event_id": str(uuid.uuid4()),
                "type": "payment.updated",
                "shop_id": shop_id,
                "invoice_id": invoice.id,
                "invoice_number": invoice.invoice_number,
                "customer_id": customer_id,
                "amount": float(invoice.paid_amount),
                "paid_amount": float(invoice.paid_amount),
                "payment_status": invoice.payment_status,
                "payment_id": initial_payment.id if initial_payment is not None else None,
                "payment_method": getattr(initial_payment.payment_method, "value", initial_payment.payment_method) if initial_payment is not None else None,
                "source": "OFFLINE_SYNC",
                "verification_status": initial_payment.verification_status if initial_payment is not None else "OWNER_RECORDED",
            })

        if inventory_changes:
            realtime_events.append({
                "event_id": str(uuid.uuid4()),
                "type": "inventory.changed",
                "shop_id": shop_id,
                "reference_type": "INVOICE_SYNC",
                "reference_id": invoice_number,
                "changes": inventory_changes,
            })

        durable_events = [append_sync_event(db, event) for event in realtime_events]
        db.commit()

        # Redis/WebSocket is a fast notification path only. The durable event
        # remains available to clients even if this publish fails.
        for event in durable_events:
            publish_realtime_event(event)

        line_items_out = db.query(InvoiceLineItem).filter(InvoiceLineItem.invoice_id == invoice.id).all()
        payload = {
            "id": invoice.id,
            "invoice_id": invoice.id,
            "invoice_number": invoice.invoice_number,
            "total_amount": float(invoice.total_amount),
            "paid_amount": float(invoice.paid_amount),
            "subtotal": float(invoice.subtotal),
            "tax": float(invoice.tax),
            "status": invoice.status,
            "payment_status": invoice.payment_status,
            "payment_method": invoice.payment_method,
            "source": invoice.source,
            "invoice_date": str(invoice.invoice_date),
            "due_date": str(invoice.due_date) if invoice.due_date else None,
            "created_at": invoice.created_at.isoformat(),
            "message": "Invoice synced and inventory deducted.",
            "special_discount_total": float(special_discount_total),
            "sale_loss_total": float(sale_loss_total),
            "line_items": [
                {
                    "id": li.id,
                    "invoice_line_item_id": li.id,
                    "invoice_id": li.invoice_id,
                    "product_id": li.product_id,
                    "product_name": li.description,
                    "quantity": float(li.quantity),
                    "unit_price": float(li.unit_price),
                    "discount_amount": float(li.discount_amount or 0),
                    "total": float(li.line_total),
                }
                for li in line_items_out
            ],
        }
        return JSONResponse(status_code=201, content=payload)

    except HTTPException:
        db.rollback()
        raise
    except IntegrityError:
        db.rollback()
        existing = None
        if data.offline_id:
            existing = db.query(Invoice).filter(
                Invoice.user_id == shop_id,
                Invoice.offline_id == data.offline_id,
            ).first()
        if existing is None:
            existing = db.query(Invoice).filter(
                Invoice.user_id == shop_id,
                Invoice.invoice_number == invoice_number,
            ).first()
        if existing is not None:
            if _invoice_replay_matches(existing, data, invoice_number):
                return _already_synced_invoice(existing)
            raise HTTPException(
                status_code=409,
                detail="Existing invoice conflicts with this offline retry payload.",
            )
        raise HTTPException(status_code=409, detail="Invoice idempotency conflict")
    except Exception as e:
        db.rollback()
        logger.exception("Invoice sync transaction failed")
        logging.getLogger(__name__).exception('Transaction failed')
        raise HTTPException(status_code=500, detail="Transaction failed. Please try again.")


@router.get("", response_model=List[InvoiceResponse])
@router.get("/", response_model=List[InvoiceResponse], include_in_schema=False)
def get_invoices(
    status: Optional[str] = None,
    payment_status: Optional[str] = None,
    source: Optional[str] = None,
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    """Get all invoices for the shop"""
    shop_id = resolve_shop_id(current_user)
    # Keep invoice list responses bounded. The dashboard only needs a recent
    # page; fetching the full invoice history repeatedly makes serialization
    # and joined line-items increasingly expensive.
    query = (
        db.query(Invoice)
        .options(joinedload(Invoice.line_items))
        .filter(Invoice.user_id == shop_id)
    )
    if status:
        query = query.filter(Invoice.status == status.upper())
    if payment_status:
        query = query.filter(Invoice.payment_status == payment_status.upper())
    if source:
        query = query.filter(Invoice.source == source.upper())
    invoices = query.order_by(desc(Invoice.created_at)).offset(skip).limit(limit).all()

    # Earlier versions omitted payment method/source from invoice responses and
    # left online-order invoices without a persisted method. Resolve legacy rows
    # in one query so Flutter can classify them into the right Cash/Online tab.
    legacy_order_ids = {}
    for invoice in invoices:
        if not invoice.payment_method and str(invoice.source or "").upper() == "ONLINE_ORDER":
            match = re.search(r"Online Order #([0-9]+)", invoice.notes or "")
            if match:
                legacy_order_ids[invoice.id] = int(match.group(1))

    legacy_orders = {}
    if legacy_order_ids:
        orders = db.query(OnlineOrder).filter(
            OnlineOrder.shop_id == shop_id,
            OnlineOrder.id.in_(set(legacy_order_ids.values())),
        ).all()
        legacy_orders = {order.id: order for order in orders}

    for invoice in invoices:
        if invoice.payment_method:
            continue
        if str(invoice.source or "").upper() == "ONLINE_ORDER":
            order = legacy_orders.get(legacy_order_ids.get(invoice.id))
            method = str(getattr(order, "payment_method", "COD") or "COD").upper()
            # This is a response-only compatibility value. Do not dirty the ORM
            # entity from a GET request and accidentally persist legacy inference.
            set_committed_value(
                invoice,
                "payment_method",
                "ONLINE" if method in {"UPI", "ONLINE"} else "CASH",
            )
        else:
            set_committed_value(invoice, "payment_method", "CASH")

    return invoices


@router.get("/next-bill-number")
def get_next_bill_number(
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_billing_actor),
):
    """
    Return the highest customer-facing BILL-NNNN sequence currently stored for
    this shop. The phone keeps the next number locally, but the server history
    is authoritative when local app data has been cleared.
    """
    shop_id = resolve_shop_id(current_user)

    # Do not load every invoice into Python for a simple sequence lookup.
    # The previous implementation scanned the complete invoice table on every
    # sale, which became increasingly expensive as the shop history grew.
    # SUBSTR is supported by PostgreSQL and SQLite and lets the database do the
    # aggregation in one query.
    highest = (
        db.query(
            func.max(
                cast(
                    func.substr(Invoice.invoice_number, 6),
                    # SQLAlchemy maps this to the database integer type.
                    # Non-BILL invoice numbers are excluded by the filter.
                    Integer,
                )
            )
        )
        .filter(
            Invoice.user_id == shop_id,
            Invoice.invoice_number.ilike("BILL-%"),
        )
        .scalar()
        or 0
    )

    total_invoices = (
        db.query(func.count(Invoice.id))
        .filter(Invoice.user_id == shop_id)
        .scalar()
        or 0
    )

    return {
        "shop_id": shop_id,
        "highest_bill_number": int(highest),
        "next_bill_number": f"BILL-{int(highest) + 1:04d}",
        "total_invoices": int(total_invoices),
    }


@router.post("/create")
def create_invoice(
    data: InvoiceSyncCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_billing_actor),
):
    shop_id = resolve_shop_id(current_user)
    seller_source, seller_worker_id, seller_worker_name = _resolve_invoice_seller_identity(db, current_user, shop_id)
    invoice_number = sanitize_input(data.invoice_number, "invoice_number")
    ai_assistant_invoice = bool(
        re.fullmatch(
            r"Created via Retail Mind AI assistant\. Action [0-9a-fA-F-]{36}",
            (data.notes or "").strip(),
        )
    )

    requested_paid = Decimal(str(data.paid_amount or 0))
    requested_total = Decimal(str(data.total_amount or 0))
    if requested_paid > requested_total + Decimal("0.01"):
        raise HTTPException(
            status_code=400,
            detail="paid_amount cannot exceed total_amount when creating an invoice.",
        )

    existing = db.query(Invoice).filter(
        Invoice.user_id == shop_id,
        Invoice.invoice_number == invoice_number
    ).first()
    if existing:
        raise HTTPException(status_code=409, detail="Invoice number already exists")

    customer_id = None
    if data.customer_phone:
        phone = sanitize_input(data.customer_phone, "customer_phone")
        cust = db.query(Customer).filter(
            Customer.user_id == shop_id,
            Customer.phone == phone
        ).first()
        if not cust:
            cust = Customer(
                user_id=shop_id,
                customer_name=sanitize_input(data.customer_name or "Cash Customer", "customer_name"),
                phone=phone
            )
            db.add(cust)
            db.flush()
        customer_id = cust.id

    try:
        inv_date = datetime.strptime(data.invoice_date, "%Y-%m-%d").date() if data.invoice_date else date.today()
    except ValueError:
        inv_date = date.today()
    
    try:
        due_date = datetime.strptime(data.due_date, "%Y-%m-%d").date() if data.due_date else inv_date
    except ValueError:
        due_date = inv_date

    sub_t2 = Decimal(str(data.total_amount)) - Decimal(str(data.tax))

    # Resolve the currently active shop Flash Sale once per invoice. The
    # backend is authoritative: a client cannot accidentally omit a live
    # discount just because its local cache is stale.
    now_utc = utc_now_naive()
    active_flash_sale = None
    if not ai_assistant_invoice:
        active_flash_sale = (
            db.query(FlashSale)
            .filter(
                FlashSale.user_id == shop_id,
                FlashSale.is_active == True,
                FlashSale.end_time > now_utc,
            )
            .order_by(FlashSale.start_time.desc())
            .first()
        )

    prepared_line_items = []
    special_discount_total = Decimal("0")

    if data.line_items and len(data.line_items) > 0:
        for item in data.line_items:
            base_line = Decimal(str(item.quantity)) * Decimal(str(item.unit_price))
            client_discount = min(
                base_line,
                max(Decimal("0"), Decimal(str(item.discount_amount or 0))),
            )

            flash_discount = Decimal("0")
            flash_reason = ""
            product = (
                _resolve_invoice_stock_product(
                    db, shop_id, item,
                    allow_name_fallback=not ai_assistant_invoice,
                )
                if item.stock_tracked else None
            )

            if active_flash_sale and product:
                sale_category = (active_flash_sale.category or "").strip().lower()
                product_category = (getattr(product, "category", None) or "").strip().lower()
                sale_applies = (
                    sale_category in {"all", "*", "all products"} or
                    (sale_category and product_category == sale_category)
                )

                if sale_applies:
                    flash_discount = (
                        base_line *
                        Decimal(str(active_flash_sale.discount_pct or 0)) /
                        Decimal("100")
                    ).quantize(Decimal("0.01"))
                    flash_discount = min(base_line, max(Decimal("0"), flash_discount))
                    flash_reason = (
                        f"Flash Sale {float(active_flash_sale.discount_pct):g}%"
                    )

            # If the client already included the verified Flash Sale discount,
            # don't double-apply it. Otherwise the server adds the live one.
            client_has_flash = "flash sale" in (
                (item.discount_reason or "") + " " + (item.discount_source or "")
            ).lower()

            effective_discount = client_discount
            if flash_discount > Decimal("0") and not client_has_flash:
                effective_discount = min(
                    base_line,
                    client_discount + flash_discount,
                )
            elif client_has_flash:
                effective_discount = min(
                    base_line,
                    max(client_discount, flash_discount),
                )

            special_discount_total += max(Decimal("0"), effective_discount)
            prepared_line_items.append(
                {
                    "item": item,
                    "product": product,
                    "discount_amount": effective_discount,
                    "discount_reason": (
                        flash_reason
                        if flash_discount > Decimal("0")
                        else item.discount_reason
                    ) or None,
                }
            )

        computed_subtotal = sum(
            (entry["item"].quantity * entry["item"].unit_price)
            - entry["discount_amount"]
            for entry in prepared_line_items
        )
        computed_subtotal = max(Decimal("0"), computed_subtotal)

        tolerance = max(Decimal("0.5"), computed_subtotal * Decimal("0.01"))
        if abs(computed_subtotal - sub_t2) > tolerance:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Invoice total mismatch: discounted line items sum to {computed_subtotal}, "
                    f"but total_amount - tax = {sub_t2}. Please recalculate."
                )
            )

    invoice = Invoice(
        user_id=shop_id,
        customer_id=customer_id,
        customer_name=sanitize_input(data.customer_name or "Cash Customer", "customer_name"),
        customer_phone=data.customer_phone,
        invoice_number=invoice_number,
        invoice_date=inv_date,
        created_at=utc_now_naive(),
        due_date=due_date,
        subtotal=float(sub_t2),
        tax=data.tax,
        total_amount=data.total_amount,
        paid_amount=data.paid_amount,
        status="SENT",
        payment_status=PaymentStatus.UNPAID,
        payment_method=_normalize_invoice_payment_method(data.payment_method),
        # Preserve the origin of AI-confirmed invoices. The invoice list and
        # downstream analytics can distinguish assistant-created bills from
        # manually entered bills without excluding either from receivables.
        source="AI_ASSISTANT" if ai_assistant_invoice else "MANUAL_ENTRY",
        sold_by_worker_id=seller_worker_id,
        seller_attribution_source=seller_source,
        sold_by_worker_id_snapshot=seller_worker_id,
        sold_by_worker_name_snapshot=seller_worker_name,
        notes=sanitize_input(
            (
                (data.notes or "").strip()
                + (
                    f" | Special Discount: ₹{special_discount_total:.2f}"
                    if special_discount_total > Decimal("0")
                    else ""
                )
            ),
            "notes",
        ),
    )
    # /create is used for manually created bills. Ignore legacy client defaults
    # such as payment_status=PAID when no money was recorded in paid_amount.
    _normalize_new_invoice_payment_state(invoice)
    db.add(invoice)
    db.flush()

    # Keep the initial cash/UPI/card receipt in the same atomic transaction
    # as the invoice. Client-declared UPI remains owner-reported, not verified.
    initial_payment = _build_initial_invoice_payment(
        invoice=invoice,
        shop_id=shop_id,
        amount=data.paid_amount,
        payment_method=data.payment_method,
        happened_at=invoice.created_at,
        source="AI_ASSISTANT" if ai_assistant_invoice else "MANUAL_ENTRY",
    )
    if initial_payment is not None:
        db.add(initial_payment)

    sale_loss_total = Decimal("0.00")
    inventory_product_ids: set[int] = set()

    if prepared_line_items:
        for prepared in prepared_line_items:
            item = prepared["item"]
            discount_amount = prepared["discount_amount"]
            line_total = max(
                Decimal("0"),
                (item.quantity * item.unit_price) - discount_amount,
            )
            product_id = (
                item.product_id or (
                    prepared["product"].id if prepared["product"] else None
                )
            ) if item.stock_tracked else None
            db_line = InvoiceLineItem(
                invoice_id=invoice.id,
                product_id=product_id,
                description=sanitize_input(item.product_name, "product_name"),
                quantity=item.quantity,
                unit_price=item.unit_price,
                discount_amount=discount_amount,
                line_total=line_total,
            )
            db.add(db_line)

            product_id = (
                item.product_id or (
                    prepared["product"].id if prepared["product"] else None
                )
            ) if item.stock_tracked else None

            if not item.stock_tracked:
                product = None
            elif product_id:
                product = (
                    db.query(Product)
                    .with_for_update()
                    .filter(
                        Product.id == product_id,
                        Product.user_id == shop_id,
                    )
                    .first()
                )
                if product:
                    current_stock = product.current_stock or Decimal("0")
                    if current_stock < item.quantity:
                        db.rollback()
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                f"Insufficient stock for product '{item.product_name}'. "
                                f"Available: {current_stock}, Requested: {item.quantity}"
                            ),
                        )
                    product.current_stock = max(
                        Decimal("0"),
                        current_stock - item.quantity,
                    )
                    mov = StockMovement(
                        product_id=product.id,
                        movement_type="OUT",
                        quantity=item.quantity,
                        reason=(
                            "Flash Sale Sale"
                            if prepared["discount_reason"]
                            else "Manual Sale"
                        ),
                        reference_id=invoice_number,
                    )
                    db.add(mov)
            else:
                product = None
                if not ai_assistant_invoice:
                    product = db.query(Product).with_for_update().filter(
                        func.lower(Product.product_name) == item.product_name.lower().strip(),
                        Product.user_id == shop_id,
                    ).first()
                if product:
                    current_stock = product.current_stock or Decimal("0")
                    if current_stock < item.quantity:
                        db.rollback()
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                f"Insufficient stock for product '{item.product_name}'. "
                                f"Available: {current_stock}, Requested: {item.quantity}"
                            ),
                        )
                    product.current_stock = max(
                        Decimal("0"),
                        current_stock - item.quantity,
                    )
                    db.add(
                        StockMovement(
                            product_id=product.id,
                            movement_type="OUT",
                            quantity=item.quantity,
                            reason=(
                                "Flash Sale Sale"
                                if prepared["discount_reason"]
                                else "Manual Sale (by name)"
                            ),
                            reference_id=invoice_number,
                        )
                    )

            if product is not None:
                inventory_product_ids.add(int(product.id))
                sale_loss_total += _record_below_cost_sale_loss(
                    db=db,
                    shop_id=shop_id,
                    invoice_number=invoice_number,
                    sale_date=inv_date,
                    product=product,
                    quantity=item.quantity,
                    net_sale_amount=line_total,
                )

    tx = UniversalTransaction(
        shop_id=shop_id,
        tx_type="INCOME",
        category="SALE",
        amount=data.paid_amount,
        reference_id=invoice_number,
        description=(
            f"AI Assistant Invoice: {invoice_number}"
            if ai_assistant_invoice else f"Manual Invoice: {invoice_number}"
        ),
        tx_date=_invoice_event_timestamp(invoice),
    )
    db.add(tx)

    try:
        db.flush()
        invoice_events = [
            append_sync_event(db, {
                "event_id": str(uuid.uuid4()),
                "type": "invoice.created",
                "shop_id": shop_id,
                "invoice_id": invoice.id,
                "invoice_number": invoice.invoice_number,
                "total_amount": float(invoice.total_amount),
                "paid_amount": float(invoice.paid_amount or 0),
                "payment_status": (
                    invoice.payment_status.value
                    if hasattr(invoice.payment_status, "value")
                    else str(invoice.payment_status)
                ),
                "payment_method": invoice.payment_method,
                "source": invoice.source,
            })
        ]
        if initial_payment is not None:
            invoice_events.append(append_sync_event(
                db,
                _initial_invoice_payment_sync_event(
                    shop_id=shop_id,
                    invoice=invoice,
                    payment=initial_payment,
                ),
            ))
        if inventory_product_ids:
            invoice_events.append(append_sync_event(db, {
                "event_id": str(uuid.uuid4()),
                "type": "inventory.changed",
                "shop_id": shop_id,
                "reference_type": "MANUAL_INVOICE",
                "reference_id": invoice.invoice_number,
                "changes": [
                    {"product_id": product_id}
                    for product_id in sorted(inventory_product_ids)
                ],
            }))
        db.commit()
        db.refresh(invoice)
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Failed to create invoice')
        raise HTTPException(status_code=500, detail="Failed to create invoice. Please try again.")

    for event in invoice_events:
        publish_realtime_event(event)

    line_items_out = db.query(InvoiceLineItem).filter(InvoiceLineItem.invoice_id == invoice.id).all()
    payload = {
        "id": invoice.id,
        "invoice_id": invoice.id,
        "invoice_number": invoice.invoice_number,
        "total_amount": float(invoice.total_amount),
        "paid_amount": float(invoice.paid_amount),
        "subtotal": float(invoice.subtotal),
        "tax": float(invoice.tax),
        "status": invoice.status,
        "payment_status": invoice.payment_status,
        "payment_method": invoice.payment_method,
        "source": invoice.source,
        "invoice_date": str(invoice.invoice_date),
        "due_date": str(invoice.due_date) if invoice.due_date else None,
        "created_at": invoice.created_at.isoformat(),
        "message": "Invoice created successfully.",
        "special_discount_total": float(special_discount_total),
        "sale_loss_total": float(sale_loss_total),
        "line_items": [
            {
                "id": li.id,
                "invoice_line_item_id": li.id,
                "invoice_id": li.invoice_id,
                "product_id": li.product_id,
                "product_name": li.description,
                "quantity": float(li.quantity),
                "unit_price": float(li.unit_price),
                "discount_amount": float(li.discount_amount or 0),
                "total": float(li.line_total),
            }
            for li in line_items_out
        ],
    }
    return JSONResponse(status_code=201, content=payload)



@router.post("/payment-intents", status_code=201)
def create_verified_payment_intent(
    data: PaymentIntentCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_billing_actor),
):
    """Create a short-lived invoice-bound UPI intent; this alone never marks the invoice paid."""
    _require_payment_webhook_secret()
    shop_id = resolve_shop_id(current_user)
    invoice = (
        db.query(Invoice)
        .filter(
            Invoice.id == data.invoice_id,
            Invoice.user_id == shop_id,
            Invoice.status != InvoiceStatus.CANCELLED,
        )
        .with_for_update()
        .first()
    )
    if invoice is None:
        raise HTTPException(status_code=404, detail="Invoice not found.")

    shop_profile = db.query(ShopProfile).filter(ShopProfile.shop_id == shop_id).first()
    destination_vpa = _normalize_payment_vpa(
        getattr(shop_profile, "upi_id", None) if shop_profile else None
    )
    if not destination_vpa:
        raise HTTPException(
            status_code=409,
            detail="Configure a valid shop UPI destination before creating a payment intent.",
        )

    outstanding_paise = _money_to_paise(
        Decimal(str(invoice.total_amount or 0)) - Decimal(str(invoice.paid_amount or 0))
    )
    if outstanding_paise <= 0:
        raise HTTPException(status_code=409, detail="Invoice has no outstanding balance.")

    provider = os.getenv("PAYMENT_VERIFICATION_PROVIDER", "bank_psp").strip().casefold()
    if not provider or len(provider) > 40:
        raise HTTPException(status_code=503, detail="Payment-provider configuration is invalid.")

    intent = VerifiedPaymentIntent(
        public_reference="RMP-" + secrets.token_urlsafe(24),
        shop_id=shop_id,
        invoice_id=invoice.id,
        provider=provider,
        amount_paise=outstanding_paise,
        currency="INR",
        destination_vpa=destination_vpa,
        status="PENDING",
        expires_at=utc_now_naive() + timedelta(minutes=_payment_intent_ttl_minutes()),
    )
    db.add(intent)
    try:
        db.commit()
        db.refresh(intent)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=503, detail="Could not create a unique payment intent.")

    return {
        "success": True,
        "intent_id": intent.id,
        "intent_reference": intent.public_reference,
        "invoice_id": invoice.id,
        "invoice_number": invoice.invoice_number,
        "amount_paise": int(intent.amount_paise),
        "amount": float(Decimal(int(intent.amount_paise)) / Decimal("100")),
        "currency": intent.currency,
        "destination_vpa": intent.destination_vpa,
        "provider": intent.provider,
        "status": intent.status,
        "expires_at": intent.expires_at.isoformat() + "Z",
        "instructions": (
            "Include the intent reference in the transfer note. The invoice remains unpaid "
            "until a valid signed provider callback confirms this exact amount and destination."
        ),
    }


@router.post("/payment-provider/webhook")
async def verified_payment_provider_webhook(
    request: Request,
    db: Session = Depends(get_db),
):
    """Accept a normalized bank/PSP callback signed with PAYMENT_VERIFICATION_WEBHOOK_SECRET."""
    raw_body = await request.body()
    if len(raw_body) > 65536:
        raise HTTPException(status_code=413, detail="Payment webhook payload is too large.")

    _verify_payment_webhook_signature(
        raw_body,
        request.headers.get("x-payment-signature", ""),
    )
    try:
        payload = ProviderPaymentWebhook.parse_obj(json.loads(raw_body.decode("utf-8")))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid payment-provider event payload.") from exc

    success_statuses = {"SUCCESS", "CAPTURED", "PAID", "COMPLETED"}
    if payload.status.strip().upper() not in success_statuses:
        # Failed, pending, and processing events are acknowledged but never settle an invoice.
        return {"success": True, "ignored": True, "reason": "provider_event_not_successful"}

    try:
        intent = (
            db.query(VerifiedPaymentIntent)
            .filter(VerifiedPaymentIntent.public_reference == payload.intent_reference.strip())
            .with_for_update()
            .first()
        )
        if intent is None:
            raise HTTPException(status_code=404, detail="Payment intent not found.")

        shop_profile = db.query(ShopProfile).filter(
            ShopProfile.shop_id == intent.shop_id
        ).first()
        if shop_profile is None:
            raise HTTPException(status_code=409, detail="Shop payment destination is unavailable.")
        _validate_payment_provider_fields(payload, intent, shop_profile)

        if intent.status == "PAID":
            if intent.provider_transaction_id == payload.provider_transaction_id.strip():
                return {
                    "success": True,
                    "duplicate": True,
                    "intent_reference": intent.public_reference,
                    "status": "PAID",
                }
            raise HTTPException(
                status_code=409,
                detail="This payment intent was already settled by a different transaction.",
            )
        if intent.status != "PENDING":
            raise HTTPException(status_code=409, detail="Payment intent is not pending.")
        if intent.expires_at and utc_now_naive() > intent.expires_at:
            raise HTTPException(status_code=409, detail="Payment intent expired; create a new intent.")

        invoice = (
            db.query(Invoice)
            .filter(
                Invoice.id == intent.invoice_id,
                Invoice.user_id == intent.shop_id,
                Invoice.status != InvoiceStatus.CANCELLED,
            )
            .with_for_update()
            .first()
        )
        if invoice is None:
            raise HTTPException(status_code=409, detail="Intent invoice is missing or cancelled.")

        outstanding_paise = _money_to_paise(
            Decimal(str(invoice.total_amount or 0)) - Decimal(str(invoice.paid_amount or 0))
        )
        if outstanding_paise != int(intent.amount_paise):
            raise HTTPException(
                status_code=409,
                detail="Invoice balance changed. Reconcile it and create a fresh payment intent.",
            )

        provider = intent.provider
        transaction_id = payload.provider_transaction_id.strip()
        transaction_key = "gateway_" + hashlib.sha256(
            f"{provider}:{transaction_id}".encode("utf-8")
        ).hexdigest()
        payment_result = _apply_payment_write(
            data=PaymentWriteRequest(
                invoice_id=invoice.id,
                amount=float(Decimal(int(payload.amount_paise)) / Decimal("100")),
                payment_method="ONLINE",
                reference_id=transaction_id,
                idempotency_key=transaction_key,
                source="VERIFIED_PROVIDER_WEBHOOK",
                notes=(
                    f"Signed {provider} confirmation; event {payload.event_id}; "
                    f"intent {intent.public_reference}"
                )[:500],
            ),
            db=db,
            shop_id=intent.shop_id,
            mode="delta",
            commit_transaction=False,
            verified_provider=True,
        )
        if payment_result.get("duplicate"):
            # Do not let a transaction already used on another invoice settle this intent.
            raise HTTPException(status_code=409, detail="Provider transaction was already recorded.")

        intent.status = "PAID"
        intent.provider_transaction_id = transaction_id
        intent.confirmed_at = utc_now_naive()
        db.commit()
        db.refresh(invoice)
        payment_events = payment_result.get("events", [])
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        logger.error("Verified payment webhook failed safely: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Payment confirmation could not be recorded safely.")

    for event in payment_events:
        try:
            publish_realtime_event(event)
        except Exception as event_error:
            logger.warning("Payment event publish failed after commit: %s", event_error)

    try:
        AuditService.log_action(
            db=db,
            user_id=intent.shop_id,
            action=AuditAction.UPDATE,
            table_name="verified_payment_intents",
            record_id=intent.id,
            new_values={
                "status": "PAID",
                "provider": intent.provider,
                "provider_transaction_id": intent.provider_transaction_id,
                "amount_paise": int(intent.amount_paise),
                "destination_vpa": intent.destination_vpa,
            },
            description=f"Signed provider payment confirmed for invoice {invoice.invoice_number}",
        )
    except Exception as audit_error:
        logger.warning("Verified payment audit logging failed after commit: %s", audit_error)

    return {
        "success": True,
        "duplicate": False,
        "intent_reference": intent.public_reference,
        "provider_transaction_id": intent.provider_transaction_id,
        "invoice_id": invoice.id,
        "invoice_number": invoice.invoice_number,
        "paid_amount": float(invoice.paid_amount or 0),
        "payment_status": (
            invoice.payment_status.value
            if hasattr(invoice.payment_status, "value")
            else str(invoice.payment_status)
        ),
    }


class PaymentDetectionEvidenceCreate(BaseModel):
    """Untrusted owner-device observation. This endpoint never updates invoices."""
    event_key: str = Field(..., min_length=8, max_length=128)
    invoice_id: Optional[int] = Field(default=None, gt=0)
    amount: Decimal = Field(..., gt=0, le=Decimal("100000000"))
    direction: str = Field(default="unknown", max_length=16)
    payer_name: Optional[str] = Field(default=None, max_length=120)
    payer_phone: Optional[str] = Field(default=None, max_length=20)
    payer_vpa: Optional[str] = Field(default=None, max_length=100)
    bank_name: Optional[str] = Field(default=None, max_length=80)
    account_suffix: Optional[str] = Field(default=None, max_length=4)
    reference_id: Optional[str] = Field(default=None, max_length=100)
    detected_source: str = Field(..., min_length=2, max_length=80)
    payment_app: Optional[str] = Field(default=None, max_length=40)
    confidence_score: Decimal = Field(default=Decimal("0"), ge=0, le=1)
    decision: str = Field(default="likely", max_length=16)
    verification_status: str = Field(default="unverified", max_length=24)
    source_event_hash: Optional[str] = Field(default=None, max_length=64)
    detected_at: Optional[str] = None

    @validator("direction")
    def valid_direction(cls, value):
        normalized = value.strip().lower()
        if normalized not in {"credit", "debit", "unknown"}:
            raise ValueError("direction must be credit, debit, or unknown")
        return normalized

    @validator("decision")
    def valid_decision(cls, value):
        normalized = value.strip().lower()
        if normalized not in {"confirmed", "likely", "rejected"}:
            raise ValueError("invalid detection decision")
        return normalized

    @validator("verification_status")
    def force_untrusted_verification(cls, value):
        # A client-reported state is never authoritative evidence of settlement.
        # Keep every device-originated observation unverified on the server.
        return "unverified"


@router.post("/payment-detections", status_code=201)
def create_payment_detection_evidence(
    data: PaymentDetectionEvidenceCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(worker_or_owner),
):
    """Store an app/SMS observation for the authenticated shop; no ledger mutation."""
    from models import PaymentDetectionEvent

    shop_id = resolve_shop_id(current_user)
    event_key = data.event_key.strip()
    existing = db.query(PaymentDetectionEvent).filter(
        PaymentDetectionEvent.shop_id == shop_id,
        PaymentDetectionEvent.event_key == event_key,
    ).first()
    if existing:
        return {"success": True, "duplicate": True, "detection_id": existing.id, "event_key": existing.event_key}

    if data.invoice_id is not None:
        invoice = db.query(Invoice).filter(
            Invoice.id == data.invoice_id,
            Invoice.user_id == shop_id,
        ).first()
        if invoice is None:
            raise HTTPException(status_code=404, detail="Invoice not found for this shop.")

    detected_at = _parse_client_timestamp(data.detected_at) or utc_now_naive()
    payer_phone = re.sub(r"[^0-9+]", "", data.payer_phone or "") or None
    account_suffix = re.sub(r"\D", "", data.account_suffix or "")[-4:] or None
    direction = data.direction
    decision = data.decision
    # Device-originated observations are evidence only. Neither an app label
    # nor a client-supplied merchant/provider flag can mark funds as settled.
    verification_status = "unverified"
    if direction != "credit":
        decision = "likely" if direction == "unknown" else "rejected"
        verification_status = "unverified"

    row = PaymentDetectionEvent(
        shop_id=shop_id,
        event_key=event_key,
        invoice_id=data.invoice_id,
        amount=data.amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        direction=direction,
        payer_name=sanitize_input(data.payer_name, "payer_name") if data.payer_name else None,
        payer_phone=payer_phone,
        payer_vpa=(data.payer_vpa or "").strip()[:100] or None,
        bank_name=sanitize_input(data.bank_name, "bank_name") if data.bank_name else None,
        account_suffix=account_suffix,
        reference_id=(data.reference_id or "").strip()[:100] or None,
        detected_source=sanitize_input(data.detected_source, "detected_source"),
        payment_app=(data.payment_app or "").strip()[:40] or None,
        confidence_score=data.confidence_score,
        decision=decision,
        verification_status=verification_status,
        source_event_hash=(data.source_event_hash or "").strip()[:64] or None,
        detected_at=detected_at,
    )
    db.add(row)
    try:
        db.commit()
        db.refresh(row)
    except IntegrityError:
        db.rollback()
        row = db.query(PaymentDetectionEvent).filter(
            PaymentDetectionEvent.shop_id == shop_id,
            PaymentDetectionEvent.event_key == event_key,
        ).first()
        if row is None:
            raise HTTPException(status_code=409, detail="Detection evidence conflicted; retry safely.")
        return {"success": True, "duplicate": True, "detection_id": row.id, "event_key": row.event_key}
    return {
        "success": True,
        "duplicate": False,
        "detection_id": row.id,
        "event_key": row.event_key,
        "decision": row.decision,
        "verification_status": row.verification_status,
        "message": "Detection evidence stored. Invoice balance was not changed.",
    }


@router.get("/payment-detections")
def list_payment_detection_evidence(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    decision: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    from models import PaymentDetectionEvent

    shop_id = resolve_shop_id(current_user)
    query = db.query(PaymentDetectionEvent).filter(PaymentDetectionEvent.shop_id == shop_id)
    if decision:
        query = query.filter(PaymentDetectionEvent.decision == decision.lower())
    rows = query.order_by(desc(PaymentDetectionEvent.detected_at)).offset(skip).limit(limit).all()
    return {
        "items": [{
            "id": row.id,
            "event_key": row.event_key,
            "invoice_id": row.invoice_id,
            "amount": float(row.amount),
            "direction": row.direction,
            "payer_name": row.payer_name,
            "payer_phone": row.payer_phone,
            "payer_vpa": row.payer_vpa,
            "bank_name": row.bank_name,
            "account_suffix": row.account_suffix,
            "reference_id": row.reference_id,
            "detected_source": row.detected_source,
            "payment_app": row.payment_app,
            "confidence_score": float(row.confidence_score or 0),
            "decision": row.decision,
            "verification_status": row.verification_status,
            "detected_at": row.detected_at.isoformat(),
            "created_at": row.created_at.isoformat() if row.created_at else None,
        } for row in rows],
        "count": len(rows),
    }



@router.post("/payments")
def create_invoice_payment(
    data: PaymentWriteRequest,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_billing_actor),
):
    shop_id = resolve_shop_id(current_user)
    return _apply_payment_write(data=data, db=db, shop_id=shop_id, mode="delta")


@router.put("/update_payment")
def update_invoice_payment(
    data: PaymentWriteRequest,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_billing_actor),
):
    shop_id = resolve_shop_id(current_user)
    return _apply_payment_write(data=data, db=db, shop_id=shop_id, mode="target")


@router.get("/overdue")
def get_overdue_invoices(
    days_overdue: int = Query(30),
    skip: int = Query(0),
    limit: int = Query(100),
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    shop_id = resolve_shop_id(current_user)
    cutoff_date = date.today() - timedelta(days=days_overdue)
    overdue_invoices = db.query(Invoice).filter(
        Invoice.user_id == shop_id,
        Invoice.payment_status.in_(["UNPAID", "PARTIAL"]),
        Invoice.due_date < cutoff_date
    ).order_by(desc(Invoice.due_date)).offset(skip).limit(limit).all()
    return {
        "overdue_invoices": overdue_invoices,
        "count": len(overdue_invoices),
        "days_overdue_threshold": days_overdue
    }


@router.get("/payments")
def get_invoice_payments(
    invoice_id: Optional[int] = None,
    skip: int = Query(0),
    limit: int = Query(100),
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    shop_id = resolve_shop_id(current_user)
    from models import Payment
    query = db.query(Payment).join(Invoice).filter(Invoice.user_id == shop_id)
    if invoice_id:
        query = query.filter(Payment.invoice_id == invoice_id)
    payments = query.order_by(desc(Payment.payment_date)).offset(skip).limit(limit).all()
    return {
        "payments": [
            {
                "id": p.id,
                "invoice_id": p.invoice_id,
                "payment_method": p.payment_method,
                "amount": float(p.amount),
                "payment_date": p.payment_date,
                "reference_number": p.reference_number,
                "notes": p.notes,
                "source": p.source,
                "verification_status": p.verification_status,
            }
            for p in payments
        ],
        "count": len(payments)
    }


@router.get("/analytics/summary")
def get_invoice_analytics(
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    shop_id = resolve_shop_id(current_user)
    if not start_date:
        start_date = date.today().replace(day=1)
    if not end_date:
        end_date = date.today()
    query = db.query(Invoice).filter(
        Invoice.user_id == shop_id,
        Invoice.invoice_date >= start_date,
        Invoice.invoice_date <= end_date
    )
    total_invoices = query.count()
    total_amount   = query.with_entities(func.sum(Invoice.total_amount)).scalar() or 0
    total_paid     = query.with_entities(func.sum(Invoice.paid_amount)).scalar() or 0
    paid_count     = query.filter(Invoice.payment_status == "PAID").count()
    unpaid_count   = query.filter(Invoice.payment_status == "UNPAID").count()
    partial_count  = query.filter(Invoice.payment_status == "PARTIAL").count()
    sent_count     = query.filter(Invoice.status == "SENT").count()
    overdue_count  = query.filter(
        Invoice.payment_status.in_(["UNPAID", "PARTIAL"]),
        Invoice.due_date < date.today()
    ).count()
    return {
        "period": {"start": str(start_date), "end": str(end_date)},
        "total_invoices": total_invoices,
        "total_amount": float(total_amount),
        "total_paid": float(total_paid),
        "outstanding_amount": float(total_amount - total_paid),
        "payment_status_breakdown": {"paid": paid_count, "unpaid": unpaid_count, "partial": partial_count},
        "status_breakdown": {"sent": sent_count, "overdue": overdue_count},
        "collection_rate": round((total_paid / total_amount * 100) if total_amount > 0 else 0, 2)
    }


@router.get("/sync", include_in_schema=False)
def reject_invoice_sync_get():
    """Make incorrect GET calls to the write-only offline sync route explicit."""
    raise HTTPException(
        status_code=405,
        detail="Invoice sync requires POST with a JSON invoice payload.",
        headers={"Allow": "POST"},
    )


@router.get("/{invoice_id}")
def get_invoice(
    invoice_id: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(worker_or_owner),
):
    shop_id = resolve_shop_id(current_user)
    invoice = db.query(Invoice).filter(
        Invoice.id == invoice_id,
        Invoice.user_id == shop_id
    ).first()
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    line_items = db.query(InvoiceLineItem).filter(InvoiceLineItem.invoice_id == invoice_id).all()
    return {
        "id":             invoice.id,
        "invoice_number": invoice.invoice_number,
        "customer_name":  invoice.customer_name,
        "customer_phone": invoice.customer_phone,
        "total_amount":   float(invoice.total_amount),
        "paid_amount":    float(invoice.paid_amount),
        "subtotal":       float(invoice.subtotal),
        "tax":            float(invoice.tax),
        "status":         invoice.status,
        "payment_status": invoice.payment_status,
        "invoice_date":   str(invoice.invoice_date),
        "due_date":       str(invoice.due_date) if invoice.due_date else None,
        "created_at":     invoice.created_at.isoformat(),
        "voided_at": invoice.voided_at.isoformat() if invoice.voided_at else None,
        "voided_by_user_id": invoice.voided_by_user_id,
        "void_reason": invoice.void_reason,
        "line_items": [
            {
                "product_id":   li.product_id,
                "product_name": li.description,
                "quantity":     float(li.quantity),
                "unit_price":   float(li.unit_price),
                "total":        float(li.line_total),
            }
            for li in line_items
        ],
    }


class InvoiceUpdate(BaseModel):
    status: Optional[str] = None
    notes: Optional[str] = None
    # Invoice-page deadline edits must be part of the persisted PUT payload.
    # Optional[date] also permits an explicit null to clear the deadline.
    due_date: Optional[date] = None

    class Config:
        extra = "forbid"


def _validate_invoice_update_status(value: str) -> str:
    normalized_status = str(value or "").strip().upper()
    try:
        InvoiceStatus(normalized_status)
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid invoice status '{value}'. Allowed: {[s.value for s in InvoiceStatus]}",
        )
    if normalized_status in {"PAID", "PARTIAL"}:
        raise HTTPException(
            status_code=422,
            detail="Payment-derived invoice statuses cannot be edited directly. Record a payment through the payment endpoint.",
        )
    if normalized_status == "CANCELLED":
        raise HTTPException(
            status_code=422,
            detail="Invoices must be voided through the dedicated void flow so stock and audit history are preserved.",
        )
    return normalized_status


@router.put("/{invoice_id}")
def update_invoice(
    invoice_id: int,
    data: InvoiceUpdate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(worker_or_owner),
):
    shop_id = resolve_shop_id(current_user)
    invoice = db.query(Invoice).filter(
        Invoice.id == invoice_id,
        Invoice.user_id == shop_id
    ).first()
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")

    old_values = {
        "status": str(getattr(invoice.status, "value", invoice.status)),
        "notes": invoice.notes,
        "due_date": invoice.due_date.isoformat() if invoice.due_date else None,
    }

    if data.status is not None:
        invoice.status = _validate_invoice_update_status(data.status)
    
    if data.notes is not None:
        invoice.notes = data.notes

    # Do not update the deadline when the client omitted the field; an explicit
    # JSON null is allowed to clear it, while YYYY-MM-DD is parsed by Pydantic.
    if "due_date" in data.__fields_set__:
        invoice.due_date = data.due_date

    try:
        update_event = append_sync_event(db, {
            "event_id": str(uuid.uuid4()),
            "type": "invoice.updated",
            "shop_id": shop_id,
            "invoice_id": invoice.id,
            "invoice_number": invoice.invoice_number,
            "total_amount": float(invoice.total_amount or 0),
            "paid_amount": float(invoice.paid_amount or 0),
            "payment_status": (
                invoice.payment_status.value
                if hasattr(invoice.payment_status, "value")
                else str(invoice.payment_status)
            ),
            "status": invoice.status.value if hasattr(invoice.status, "value") else str(invoice.status),
            "due_date": invoice.due_date.isoformat() if invoice.due_date else None,
            "source": invoice.source,
            "change": (
                "invoice_due_date_updated"
                if "due_date" in data.__fields_set__
                else "invoice_updated"
            ),
        })
        db.commit()
        db.refresh(invoice)
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Failed to update invoice')
        raise HTTPException(status_code=500, detail="Failed to update invoice. Please try again.")
    
    try:
        AuditService.log_action(
            db=db,
            user_id=shop_id,
            action=AuditAction.UPDATE,
            table_name="invoices",
            record_id=invoice.id,
            old_values=old_values,
            new_values={
                "status": str(getattr(invoice.status, "value", invoice.status)),
                "notes": invoice.notes,
                "due_date": invoice.due_date.isoformat() if invoice.due_date else None,
            },
            description=f"Invoice {invoice.invoice_number} details updated.",
        )
    except Exception as audit_error:
        logger.warning("Invoice update audit logging failed after commit: %s", audit_error)

    publish_realtime_event(update_event)
    line_items = db.query(InvoiceLineItem).filter(InvoiceLineItem.invoice_id == invoice_id).all()
    
    return {
        "id": invoice.id,
        "invoice_number": invoice.invoice_number,
        "total_amount": float(invoice.total_amount),
        "paid_amount": float(invoice.paid_amount),
        "subtotal": float(invoice.subtotal),
        "tax": float(invoice.tax),
        "status": invoice.status,
        "payment_status": invoice.payment_status,
        "invoice_date": str(invoice.invoice_date),
        "due_date": str(invoice.due_date) if invoice.due_date else None,
        "created_at": invoice.created_at.isoformat(),
        "updated_at": invoice.updated_at.isoformat() if invoice.updated_at else None,
        "line_items": [
            {
                "id": li.id,
                "invoice_line_item_id": li.id,
                "invoice_id": li.invoice_id,
                "product_id": li.product_id,
                "product_name": li.description,
                "quantity": float(li.quantity),
                "unit_price": float(li.unit_price),
                "total": float(li.line_total),
            }
            for li in line_items
        ],
    }

@router.delete("/{invoice_id}")
def delete_invoice(
    invoice_id: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    """Void an unpaid invoice while retaining the permanent financial record."""
    shop_id = resolve_shop_id(current_user)
    invoice = db.query(Invoice).filter(
        Invoice.id == invoice_id,
        Invoice.user_id == shop_id
    ).with_for_update().first()
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")

    current_status = getattr(invoice.status, "value", invoice.status)
    if str(current_status).upper() == "CANCELLED":
        return {
            "message": "Invoice is already voided.",
            "status": "CANCELLED",
            "already_voided": True,
            "stock_restored": 0,
            "financial_history_retained": True,
        }

    # Online-order stock/payment reversals belong to the order cancellation flow.
    if str(invoice.source or "").upper() == "ONLINE_ORDER":
        raise HTTPException(
            status_code=409,
            detail="Online-order invoices cannot be voided independently. Cancel or reject the linked order so stock and payment records are reversed together.",
        )

    recorded_payment = db.query(Payment.id).filter(
        Payment.invoice_id == invoice.id
    ).limit(1).first()
    if recorded_payment or Decimal(str(invoice.paid_amount or 0)) > Decimal("0.00"):
        raise HTTPException(
            status_code=409,
            detail="This invoice has recorded payments. Reverse or reconcile those payments before voiding the invoice.",
        )

    old_values = {
        "status": str(current_status),
        "total_amount": float(invoice.total_amount or 0),
        "paid_amount": float(invoice.paid_amount or 0),
        "invoice_number": invoice.invoice_number,
    }

    # Restore only quantities backed by persisted outbound movements.
    # Each stock reversal has a stable key, so retrying a void cannot double-add stock.
    outbound_movements = (
        db.query(StockMovement)
        .join(Product, Product.id == StockMovement.product_id)
        .filter(
            Product.user_id == shop_id,
            StockMovement.reference_id == invoice.invoice_number,
            StockMovement.movement_type == "OUT",
        )
        .with_for_update()
        .all()
    )
    restored_changes = []
    for movement in outbound_movements:
        quantity = Decimal(str(movement.quantity or 0))
        if quantity <= Decimal("0"):
            continue
        product = db.query(Product).filter(
            Product.id == movement.product_id,
            Product.user_id == shop_id,
        ).with_for_update().first()
        if product is None:
            continue

        reversal_key = f"invoice-void:{shop_id}:{invoice.id}:{movement.id}"
        already_reversed = db.query(StockMovement.id).filter(
            StockMovement.idempotency_key == reversal_key
        ).first()
        if already_reversed:
            continue

        product.current_stock = (
            Decimal(str(product.current_stock or 0)) + quantity
        ).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        db.add(StockMovement(
            product_id=product.id,
            movement_type="IN",
            quantity=quantity,
            reason="Voided invoice stock reversal",
            reference_id=invoice.invoice_number,
            idempotency_key=reversal_key,
        ))
        restored_changes.append({
            "product_id": product.id,
            "product_name": product.product_name,
            "delta": float(quantity),
            "current_stock": float(product.current_stock),
        })

    # Do not delete invoices, line items, stock movements, expenses, or journal rows.
    # The status and void metadata preserve the business history for audit/export.
    now = datetime.utcnow()
    invoice.status = InvoiceStatus.CANCELLED
    invoice.voided_at = now
    invoice.voided_by_user_id = shop_id
    invoice.void_reason = "Voided by shop owner; unpaid invoice"
    invoice.updated_at = now

    void_event = {
        "event_id": str(uuid.uuid4()),
        "type": "invoice.updated",
        "shop_id": shop_id,
        "invoice_id": invoice.id,
        "invoice_number": invoice.invoice_number,
        "status": "CANCELLED",
        "change": "invoice_voided",
        "voided_at": now.isoformat() + "Z",
        "financial_history_retained": True,
    }
    inventory_event = (
        {
            "event_id": str(uuid.uuid4()),
            "type": "inventory.changed",
            "shop_id": shop_id,
            "reference_type": "INVOICE_VOIDED",
            "reference_id": str(invoice.id),
            "changes": restored_changes,
        }
        if restored_changes
        else None
    )

    try:
        append_sync_event(db, void_event)
        if inventory_event is not None:
            append_sync_event(db, inventory_event)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Failed to void invoice")
        raise HTTPException(status_code=500, detail="Invoice void failed. Please retry.")

    # Audit and realtime publishing happen after commit. They must not make
    # a successful void look failed merely because an auxiliary system is down.
    try:
        AuditService.log_action(
            db=db,
            user_id=shop_id,
            action=AuditAction.UPDATE,
            table_name="invoices",
            record_id=invoice.id,
            old_values=old_values,
            new_values={
                "status": "CANCELLED",
                "voided_at": now.isoformat() + "Z",
                "voided_by_user_id": shop_id,
                "void_reason": invoice.void_reason,
                "stock_restored": restored_changes,
                "financial_history_retained": True,
            },
            description=f"Invoice {invoice.invoice_number} voided; original financial records retained.",
        )
    except Exception as audit_error:
        logger.warning("Invoice void audit logging failed after commit: %s", audit_error)

    try:
        publish_realtime_event(void_event)
        if inventory_event is not None:
            publish_realtime_event(inventory_event)
    except Exception as event_error:
        logger.warning("Invoice void realtime publish failed after commit: %s", event_error)
    return {
        "message": "Invoice voided. Original invoice and financial history were retained.",
        "status": "CANCELLED",
        "already_voided": False,
        "stock_restored": len(restored_changes),
        "financial_history_retained": True,
    }
