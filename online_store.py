"""
🏪 ONLINE STORE API — AI Shop Pro Enterprise Backend
Covers:
  - Customer Registration & Login (separate from Owner)
  - Discover nearby shops (by city/area or GPS coords)
  - Browse shop inventory 
  - Place an order
  - Track order status in real-time
  - Owner dashboard: view/accept/reject/dispatch orders
"""

import math
import base64
import json
import logging
import secrets
import hashlib
import hmac
import os
import re
from urllib.parse import quote
from typing import Any, Optional, List, Literal
from datetime import datetime, timezone, timedelta, date
from zoneinfo import ZoneInfo
from decimal import Decimal
from uuid import uuid4

from datetime_utils import is_after_utc, is_before_utc, utc_now_naive

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Header
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session
from sqlalchemy import func, or_, cast, String, case, and_
from sqlalchemy.exc import IntegrityError

from db import get_db
from rate_limiter import (
    get_client_ip,
    enforce_keyed_rate_limit,
    check_keyed_failure_limit,
    record_keyed_failure,
    clear_keyed_failures,
    enforce_password_reset_delivery_budget,
)
from models import (
    User,
    ShopProfile,
    Product,
    OnlineOrder,
    Invoice,
    InvoiceLineItem,
    UniversalTransaction,
    Payment,
    PaymentMethod,
    OnlineCustomerAuth,
    OnlineOrderDeliveryOtp,
    ShopReview,
    OnlineOrderReturn,
    CustomerPasswordReset,
    CustomerPasswordResetOtp,
    StockMovement,
    sales,
)
from security import (
    hash_password, verify_password, create_access_token,
    ROLE_CUSTOMER, ROLE_OWNER,
    check_login_lockout, record_login_failure, record_login_success,
    owner_only, customer_only, get_current_user, get_current_user_dict, sanitize_input,
    check_rate_limit, SECRET_KEY,
)
from otp_security import otp_fingerprint
try:
    from email_notifications import EmailNotificationService
except ImportError:
    EmailNotificationService = None


def _delivery_otp_fernet():
    """Build a stable Fernet key from the server secret, never from client data."""
    from cryptography.fernet import Fernet
    key_material = hashlib.sha256(
        ("retail-mind:delivery-otp:v1:" + SECRET_KEY).encode("utf-8")
    ).digest()
    return Fernet(base64.urlsafe_b64encode(key_material))


def _delivery_otp_hash(otp: str) -> str:
    return hmac.new(
        SECRET_KEY.encode("utf-8"),
        ("delivery-otp:" + otp.strip()).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _encrypt_delivery_otp(otp: str) -> str:
    return _delivery_otp_fernet().encrypt(otp.encode("utf-8")).decode("ascii")


def _decrypt_delivery_otp(ciphertext: Optional[str]) -> Optional[str]:
    if not ciphertext:
        return None
    try:
        return _delivery_otp_fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except Exception:
        # Old challenges created before encrypted storage have no recoverable
        # plaintext after migration and must be re-issued by the shop owner.
        return None


def get_active_discount(db: Session, shop_id: int, category: str) -> float:
    try:
        from models import FlashSale
        now = utc_now_naive()
        active = db.query(FlashSale).filter(
            FlashSale.user_id == shop_id,
            FlashSale.category == category,
            FlashSale.is_active == True,
            FlashSale.end_time > now
        ).order_by(FlashSale.start_time.desc()).first()
        if active:
            return float(active.discount_pct)
    except Exception:
        pass
    return 0.0

def get_active_discounts(
    db: Session,
    shop_id: int,
    categories: set,
) -> dict:
    """Load the latest active discount for each category in one query."""
    clean_categories = {category for category in categories if category}
    if not clean_categories:
        return {}

    try:
        from models import FlashSale
        now = utc_now_naive()
        rows = db.query(FlashSale).filter(
            FlashSale.user_id == shop_id,
            FlashSale.category.in_(clean_categories),
            FlashSale.is_active == True,
            FlashSale.end_time > now,
        ).order_by(
            FlashSale.category.asc(),
            FlashSale.start_time.desc(),
        ).all()

        discounts = {}
        for sale in rows:
            discounts.setdefault(sale.category, float(sale.discount_pct or 0))
        return discounts
    except Exception:
        logger.exception("Unable to load active flash-sale discounts for shop %s", shop_id)
        return {}


logger = logging.getLogger(__name__)
from realtime import publish_realtime_event
from durable_sync import append_sync_event
from audit_logging import AuditAction, AuditService


router = APIRouter(prefix="/store", tags=["Online Store"])


def get_active_store_customer(
    current_user: dict = Depends(customer_only),
    db: Session = Depends(get_db),
) -> dict:
    """Require a live storefront customer record, not only a still-valid JWT."""
    customer = db.query(OnlineCustomerAuth).filter(
        OnlineCustomerAuth.id == int(current_user["user_id"]),
        OnlineCustomerAuth.is_active == True,
    ).first()
    if not customer:
        raise HTTPException(status_code=401, detail="Customer account is no longer available.")
    return current_user


def _safe_json_list(value) -> list[str]:
    """Normalize a JSON-list or comma-separated shop field for public APIs."""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    raw = str(value).strip()
    if not raw:
        return []
    try:
        decoded = json.loads(raw)
    except (TypeError, ValueError):
        decoded = None
    if isinstance(decoded, list):
        return [str(item).strip() for item in decoded if str(item).strip()]
    if isinstance(decoded, str) and decoded.strip():
        return [decoded.strip()]
    return [item.strip() for item in raw.split(",") if item.strip()]


def _add_stock_quantity(current_stock, quantity) -> Decimal:
    """Add stock quantities using Decimal because Numeric columns load as Decimal."""
    return Decimal(str(current_stock or 0)) + Decimal(str(quantity or 0))


def _record_online_order_stock_movements(db: Session, order: OnlineOrder, items: list[dict]) -> None:
    """Record each stock reservation alongside the online order in its transaction."""
    for line_index, item in enumerate(items):
        product_id = item.get("product_id")
        quantity = Decimal(str(item.get("quantity", 0) or 0))
        if not product_id or quantity <= Decimal("0"):
            continue
        db.add(StockMovement(
            product_id=int(product_id),
            movement_type="OUT",
            quantity=quantity,
            reason="ONLINE_ORDER",
            reference_id=f"ONLINE-ORDER-{order.id}",
            idempotency_key=f"ONL-{order.id}-STOCK-OUT-{line_index}",
        ))


def _online_order_invoice_candidates(db: Session, order: OnlineOrder, shop_id: int):
    """Find every invoice form used by current and legacy online-order code."""
    prefix = f"ONL-{order.id}"
    return db.query(Invoice).filter(
        Invoice.user_id == shop_id,
        or_(
            Invoice.notes.ilike(f"%Online Order #{order.id} |%"),
            Invoice.notes.ilike(f"%Online Order #{order.id}"),
            Invoice.invoice_number == prefix,
            Invoice.invoice_number.like(f"{prefix}-%"),
        ),
    ).all()


def _cleanup_online_order_financials(
    db: Session,
    order: OnlineOrder,
    shop_id: int,
    reason: str,
):
    """Delete sale documents for a cancelled order, retaining real receipts as refund-pending."""
    invoices = _online_order_invoice_candidates(db, order, shop_id)
    invoice_numbers = [str(invoice.invoice_number) for invoice in invoices if invoice.invoice_number]
    invoice_snapshots = [
        {
            "id": invoice.id,
            "invoice_number": invoice.invoice_number,
            "total_amount": float(invoice.total_amount or 0),
            "paid_amount": float(invoice.paid_amount or 0),
            "payment_status": str(getattr(invoice.payment_status, "value", invoice.payment_status)),
            "status": "DELETED",
            "source": "ONLINE_ORDER_CANCELLATION",
        }
        for invoice in invoices
    ]

    received_amount = max(
        (Decimal(str(invoice.paid_amount or 0)) for invoice in invoices),
        default=Decimal("0"),
    )
    payment_status = str(getattr(order.payment_status, "value", order.payment_status) or "").upper()
    if payment_status in {"PAID", "REFUND_REQUIRED"}:
        received_amount = max(received_amount, Decimal(str(order.total_amount or 0)))

    payment_prefix = f"ONL-{order.id}"
    payment_predicates = [
        UniversalTransaction.reference_id == f"{payment_prefix}-PAYMENT",
        UniversalTransaction.reference_id == payment_prefix,
        UniversalTransaction.reference_id.like(f"{payment_prefix}-%"),
    ]
    if invoice_numbers:
        payment_predicates.append(UniversalTransaction.reference_id.in_(invoice_numbers))
    payment_events = db.query(UniversalTransaction).filter(
        UniversalTransaction.shop_id == shop_id,
        UniversalTransaction.category.in_(["PAYMENT", "REFUND_REQUIRED"]),
        or_(*payment_predicates),
    ).all()
    # If the invoice was already removed by an older handler, the surviving
    # journal amounts are still the best evidence of money received.
    journal_received_amount = sum(
        (Decimal(str(event.amount or 0)) for event in payment_events),
        Decimal("0"),
    )
    received_amount = max(received_amount, journal_received_amount)

    # Keep genuine receipt evidence, but reclassify it so dashboards do not
    # report a cancelled order's collection as sale revenue.
    for payment_event in payment_events:
        payment_event.category = "REFUND_REQUIRED"
        original_description = payment_event.description or "Payment receipt retained"
        payment_event.description = (
            f"Refund required for cancelled online order #{order.id}; {original_description}"
        )[:200]

    if received_amount > Decimal("0") and not payment_events:
        db.add(UniversalTransaction(
            shop_id=shop_id,
            tx_type="INCOME",
            category="REFUND_REQUIRED",
            amount=float(received_amount),
            reference_id=invoice_numbers[0] if invoice_numbers else f"ONL-{order.id}-PAYMENT",
            description=f"Refund required for cancelled online order #{order.id}",
            tx_date=getattr(order, "payment_confirmed_at", None) or utc_now_naive(),
        ))
    if received_amount > Decimal("0"):
        order.payment_status = "REFUND_REQUIRED"

    sale_prefix = f"ONL-{order.id}"
    sale_predicates = [
        UniversalTransaction.reference_id == sale_prefix,
        UniversalTransaction.reference_id.like(f"{sale_prefix}-%"),
    ]
    if invoice_numbers:
        sale_predicates.append(UniversalTransaction.reference_id.in_(invoice_numbers))
    sale_transactions = db.query(UniversalTransaction).filter(
        UniversalTransaction.shop_id == shop_id,
        UniversalTransaction.category == "SALE",
        or_(*sale_predicates),
    ).all()
    for sale_transaction in sale_transactions:
        db.delete(sale_transaction)

    # Earlier cancellation code wrote a synthetic reversal expense. It is not
    # a real cash expense, so remove it instead of leaving it in dashboard totals.
    db.query(UniversalTransaction).filter(
        UniversalTransaction.shop_id == shop_id,
        UniversalTransaction.reference_id == f"ONL-{order.id}-REVERSAL",
        UniversalTransaction.category == "SALE_REVERSAL",
    ).delete(synchronize_session=False)

    db.query(sales).filter(
        sales.shopkeeper_id == shop_id,
        sales.reference_order_id == order.id,
    ).delete(synchronize_session=False)

    for invoice in invoices:
        db.delete(invoice)

    return invoice_snapshots


def _invalidate_online_order_caches(shop_id: int, order_id: int, reason: str) -> None:
    """Best-effort invalidation after the order transaction commits.

    Cache keys are currently shared across shop analytics, so invalidate the
    affected shared summaries and query-result entries. Cache failures must
    never undo a committed sale/cancellation; durable sync events remain the
    recovery signal for connected/offline clients.
    """
    try:
        from caching_system import cache_manager

        for key in ("analytics:today_sales", "analytics:monthly_sales"):
            cache_manager.delete(key)
        for pattern in ("analytics:", "get_dashboard_summary:", "get_top_products:", "product:"):
            cache_manager.delete_pattern(pattern)
        logger.info(
            "ONLINE_ORDER_CACHE_INVALIDATED shop_id=%s order_id=%s reason=%s",
            shop_id, order_id, reason,
        )
    except Exception as cache_error:
        logger.warning(
            "Online-order cache invalidation failed shop_id=%s order_id=%s reason=%s error_type=%s",
            shop_id, order_id, reason, type(cache_error).__name__,
        )


def _online_order_sales_updated_event(shop_id: int, order: OnlineOrder, reason: str) -> dict:
    """Build a durable client invalidation event; clients must reload canonical API data."""
    return {
        "event_id": str(uuid4()),
        "type": "sales.updated",
        "shop_id": int(shop_id),
        "order_id": int(order.id),
        "source": "ONLINE_ORDER",
        "reference_id": f"ONL-{order.id}",
        "reason": reason,
        "invalidate": ["sales", "analytics", "invoices", "inventory"],
        "authoritative_refresh_required": True,
    }


def _release_online_order_coupon(db: Session, order: OnlineOrder, shop_id: int) -> bool:
    """Release one coupon reservation when an online order is cancelled/rejected.

    Order rows are locked by the calling transition handlers, and coupon rows
    are locked here so concurrent checkouts cannot oversubscribe the last use.
    The transition guards ensure this release is performed only once per order.
    """
    coupon_code = str(getattr(order, "coupon_code", "") or "").strip().upper()
    if not coupon_code:
        return False

    from models import RetailCoupon

    coupon = db.query(RetailCoupon).filter(
        RetailCoupon.shop_id == shop_id,
        RetailCoupon.code == coupon_code,
    ).with_for_update().first()
    if coupon is None:
        return False

    current_count = max(0, int(coupon.used_count or 0))
    if current_count == 0:
        return False
    coupon.used_count = current_count - 1
    return True


def _reverse_online_order_financials(db: Session, order: OnlineOrder, shop_id: int, reason: str):
    """Restore reserved stock, release its coupon, and reverse order financial artifacts."""
    try:
        items = json.loads(order.items_json or "[]")
        if not isinstance(items, list):
            items = []
    except (TypeError, ValueError):
        items = []

    restored_inventory = []
    for line_index, item in enumerate(items):
        product_id = item.get("product_id")
        quantity = Decimal(str(item.get("quantity", 0) or 0))
        if not product_id or quantity <= Decimal("0"):
            continue

        restore_key = f"ONL-{order.id}-STOCK-IN-{line_index}"
        existing_restore = db.query(StockMovement).filter(
            StockMovement.idempotency_key == restore_key
        ).first()
        if existing_restore is not None:
            continue

        product = db.query(Product).with_for_update().filter(
            Product.id == int(product_id),
            Product.user_id == shop_id,
        ).first()
        if product:
            product.current_stock = _add_stock_quantity(product.current_stock, quantity)
            db.add(StockMovement(
                product_id=int(product.id),
                movement_type="IN",
                quantity=quantity,
                reason="ONLINE_ORDER_RESTORED",
                reference_id=f"ONLINE-ORDER-{order.id}",
                idempotency_key=restore_key,
            ))
            restored_inventory.append({
                "product_id": int(product.id),
                "quantity": float(quantity),
                "new_stock": float(product.current_stock),
            })

    _release_online_order_coupon(db, order, shop_id)
    invoice_snapshots = _cleanup_online_order_financials(db, order, shop_id, reason)
    return restored_inventory, invoice_snapshots


# =====================
# CUSTOMER AUTH SCHEMAS
# =====================
class CustomerRegister(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    # email is optional — Flutter app registers with phone only
    email: Optional[str] = None
    phone: str = Field(..., min_length=10, max_length=10, pattern=r"^\d{10}$")
    password: str = Field(..., min_length=6)
    city: Optional[str] = None
    address: Optional[str] = None
    role: Optional[str] = "CUSTOMER"
    is_active: Optional[bool] = True
    # accept shop_id and firebase_id_token sent by Flutter/web but not strictly required
    shop_id: Optional[int] = None
    firebase_id_token: Optional[str] = None

    @field_validator("email")
    def validate_email(cls, v):
        if v is None or v.strip() == "":
            return None
        if "@" not in v or "." not in v.split("@")[-1]:
            raise ValueError("value is not a valid email address")
        return v.lower().strip()

class CustomerLogin(BaseModel):
    # Support login by email OR phone
    email: Optional[str] = None
    phone: Optional[str] = None
    password: str

    @field_validator("email")
    def validate_email(cls, v):
        if v is None or v.strip() == "":
            return None
        if "@" not in v or "." not in v.split("@")[-1]:
            raise ValueError("value is not a valid email address")
        return v.lower().strip()

class CustomerLoginPhone(BaseModel):
    phone: str = Field(..., min_length=10, max_length=10, pattern=r"^\d{10}$")
    password: str

class CustomerForgot(BaseModel):
    """Legacy compatibility payload for the customer password-reset request."""
    email: Optional[str] = None
    phone: Optional[str] = None
    shop_id: Optional[int] = Field(None, ge=1)

    @field_validator("email")
    def validate_email(cls, v):
        if v is None or v.strip() == "":
            return None
        if "@" not in v or "." not in v.split("@")[-1]:
            raise ValueError("value is not a valid email address")
        return v.lower().strip()

class CustomerPasswordResetOtpRequest(BaseModel):
    email: str

    @field_validator("email")
    def validate_email(cls, v):
        v = v.strip().lower()
        if "@" not in v or "." not in v.split("@")[-1]:
            raise ValueError("value is not a valid email address")
        return v

class CustomerVerifyPasswordResetOtp(BaseModel):
    email: str
    otp: str = Field(..., min_length=6, max_length=6, pattern=r"^\d{6}$")

    @field_validator("email")
    def validate_email(cls, v):
        return v.strip().lower()

class CustomerResetPassword(BaseModel):
    reset_token: str = Field(..., min_length=32, max_length=200)
    new_password: str = Field(..., min_length=8, max_length=128)


class OrderItem(BaseModel):
    product_id: int
    quantity: int = Field(..., gt=0, le=1000)

class PlaceOrder(BaseModel):
    shop_id: int
    items: List[OrderItem] = Field(..., min_length=1)
    delivery_address: Optional[str] = Field(None, min_length=5, max_length=500)
    fulfillment_method: Literal["DELIVERY", "PICKUP"] = "DELIVERY"
    idempotency_key: Optional[str] = Field(None, min_length=8, max_length=128)
    coupon_code: Optional[str] = Field(None, min_length=3, max_length=50)
    payment_method: Literal["COD", "UPI"] = "COD"

class GuestOrder(BaseModel):
    shop_id: int
    customer_name: str = Field(..., min_length=1, max_length=100)
    phone: str = Field(..., min_length=10, max_length=10, pattern=r"^\d{10}$")
    delivery_address: Optional[str] = Field(None, min_length=5, max_length=500)
    fulfillment_method: Literal["DELIVERY", "PICKUP"] = "DELIVERY"
    items: List[OrderItem] = Field(..., min_length=1, max_length=50)
    idempotency_key: Optional[str] = Field(None, min_length=8, max_length=128)
    coupon_code: Optional[str] = Field(None, min_length=3, max_length=50)
    payment_method: Literal["COD", "UPI"] = "COD"
    firebase_id_token: str = Field(..., min_length=1, description="Required Firebase Auth ID token proving ownership of the checkout phone number")
def _online_order_request_fingerprint(
    *,
    shop_id: int,
    items,
    delivery_address: Optional[str],
    fulfillment_method: Optional[str],
    coupon_code: Optional[str],
    payment_method: Optional[str],
    customer_id: Optional[int] = None,
    phone: Optional[str] = None,
    customer_name: Optional[str] = None,
) -> str:
    """Fingerprint checkout intent, not prices recalculated after the first request."""
    normalised_items = []
    for item in items or []:
        if isinstance(item, dict):
            product_id = item.get("product_id")
            quantity = item.get("quantity", item.get("qty"))
        else:
            product_id = getattr(item, "product_id", None)
            quantity = getattr(item, "quantity", getattr(item, "qty", None))
        try:
            product_id = int(product_id)
            quantity_decimal = Decimal(str(quantity)).normalize()
        except (TypeError, ValueError, ArithmeticError):
            raise HTTPException(status_code=422, detail="Order items contain an invalid product or quantity.")
        if product_id <= 0 or not quantity_decimal.is_finite() or quantity_decimal <= 0:
            raise HTTPException(status_code=422, detail="Order items contain an invalid product or quantity.")
        normalised_items.append([product_id, format(quantity_decimal, "f")])
    normalised_items.sort(key=lambda row: (row[0], row[1]))
    normalised_phone = "".join(character for character in str(phone or "") if character.isdigit())
    payload = {
        "version": 1,
        "shop_id": int(shop_id),
        "customer_id": int(customer_id) if customer_id is not None else None,
        "phone": normalised_phone,
        "customer_name": " ".join(str(customer_name or "").split()).casefold(),
        "items": normalised_items,
        "delivery_address": " ".join(str(delivery_address or "Store pickup").split()).casefold(),
        "fulfillment_method": str(fulfillment_method or "DELIVERY").strip().upper(),
        "coupon_code": str(coupon_code or "").strip().upper(),
        "payment_method": str(payment_method or "COD").strip().upper(),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _online_order_replay_matches(
    existing_order: OnlineOrder,
    expected_fingerprint: str,
    *,
    customer_phone: Optional[str] = None,
    customer_name: Optional[str] = None,
) -> bool:
    """Compare a retry to stored intent, reconstructing pre-migration rows safely."""
    stored_fingerprint = str(getattr(existing_order, "idempotency_payload_hash", None) or "").strip()
    if stored_fingerprint:
        return hmac.compare_digest(stored_fingerprint, expected_fingerprint)
    try:
        stored_items = json.loads(existing_order.items_json or "[]")
        legacy_fingerprint = _online_order_request_fingerprint(
            shop_id=int(existing_order.shop_id),
            customer_id=int(existing_order.customer_id) if customer_phone is None else None,
            phone=customer_phone,
            customer_name=customer_name,
            items=stored_items,
            delivery_address=existing_order.delivery_address,
            fulfillment_method=existing_order.fulfillment_method,
            coupon_code=existing_order.coupon_code,
            payment_method=existing_order.payment_method,
        )
        return hmac.compare_digest(legacy_fingerprint, expected_fingerprint)
    except Exception:
        return False


class OwnerOrderAction(BaseModel):
    """Optional verification payload for owner order state changes."""
    customer_otp: Optional[str] = Field(
        None,
        min_length=6,
        max_length=6,
        pattern=r"^\d{6}$",
    )


class PaymentNotificationMatch(BaseModel):
    """Payment candidate detected by the authenticated owner app."""
    amount: float = Field(..., gt=0, le=100000000)
    payment_reference: str = Field(..., min_length=4, max_length=128)
    invoice_number: Optional[str] = Field(default=None, max_length=100)
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    confidence_score: float = Field(..., ge=0, le=1)
    decision: str = Field(..., min_length=1, max_length=20)
    source: str = Field(default="PAYMENT_NOTIFICATION", max_length=50)
    payer_name: Optional[str] = Field(default=None, max_length=120)
    timestamp: Optional[str] = Field(default=None, max_length=80)

    @field_validator("payment_reference", "idempotency_key")
    def validate_nonblank_payment_identifiers(cls, value):
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Payment reference and idempotency key must not be blank.")
        return cleaned


class OrderRating(BaseModel):
    rating: int = Field(..., ge=1, le=5)
    comment: Optional[str] = Field(None, max_length=500)


_SHOPPING_STOP_WORDS = {
    "a","an","the","for","of","in","on","at","to","with","from","near","me",
    "shop","shops","store","stores","product","products","item","items",
    "cheap","cheapest","low","lowest","price","prices","budget","best","top",
    "good","highest","rated","rating","ratings","under","below","less","than",
    "show","find","give","want","need","please","available","online","nearby",
}


def _shopping_tokens(query: str) -> list[str]:
    tokens = re.findall(r"[a-z0-9]+", query.lower())
    return [t for t in tokens if len(t) >= 2 and t not in _SHOPPING_STOP_WORDS][:6]


def _extract_max_price(query: str) -> Optional[float]:
    match = re.search(
        r"(?:under|below|less\s+than|upto|up\s+to)\s*(?:₹|rs\.?\s*)?(\d+(?:\.\d+)?)",
        query.lower(),
    )
    return float(match.group(1)) if match else None


def _shop_reputation(shop: ShopProfile) -> dict:
    rating = float(getattr(shop, "rating_score", 0.0) or 0.0)
    count = int(getattr(shop, "rating_count", 0) or 0)
    return {"rating": round(rating, 2), "rating_count": count}



# =====================
# CUSTOMER AUTH
# =====================
@router.post("/customer/register")
def register_customer(
    data: CustomerRegister,
    request: Request,
    db: Session = Depends(get_db),
    _rl: None = Depends(check_rate_limit),
):
    """Register a new customer account — supports phone-only (no email required)"""

    # ── Normalize the account identity once ───────────────────────────────
    normalized_registration_email = (
        data.email.strip().lower() if data.email and data.email.strip() else None
    )
    name = sanitize_input(data.name, "name")

    # ── Phone is the primary customer identity. ──────────────────────────
    # Guest checkout historically created an inactive placeholder account
    # using the customer's phone. When that same customer later registers,
    # upgrade the placeholder in-place so the existing orders stay attached
    # to the same customer_id instead of being lost from order history.
    existing_phone = db.query(OnlineCustomerAuth).filter(
        OnlineCustomerAuth.phone == data.phone
    ).with_for_update().first()

    if existing_phone:
        if existing_phone.is_active:
            raise HTTPException(
                status_code=409,
                detail="Phone number already registered. Please login instead.",
            )

        # Guest checkout creates an inactive placeholder tied to historical
        # orders. Claiming that identity requires a Firebase-verified phone.
        if not data.firebase_id_token:
            raise HTTPException(
                status_code=403,
                detail="Verify this phone number before claiming guest orders.",
            )
        try:
            import firebase_admin
            if not firebase_admin._apps:
                raise HTTPException(
                    status_code=503,
                    detail="Phone verification is temporarily unavailable.",
                )
            from firebase_admin import auth
            decoded_phone = str(auth.verify_id_token(data.firebase_id_token).get("phone_number") or "")
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning("Guest customer claim phone verification failed (%s)", type(exc).__name__)
            raise HTTPException(status_code=401, detail="Phone verification token is invalid or expired.")
        if not _guest_phone_matches_verified(data.phone, decoded_phone):
            raise HTTPException(
                status_code=403,
                detail="Verified phone number does not match the guest account.",
            )

        existing_phone.user_name = name
        existing_phone.email = normalized_registration_email
        existing_phone.city = data.city
        existing_phone.address = data.address
        existing_phone.password = hash_password(data.password)
        # A guest placeholder may have a previously issued token from an earlier
        # account state. Bump the version before reactivating it.
        existing_phone.auth_version = int(existing_phone.auth_version or 1) + 1
        existing_phone.is_active = True
        customer = existing_phone
    else:
        customer = OnlineCustomerAuth(
            user_name=name,
            email=normalized_registration_email,
            phone=data.phone,
            city=data.city,
            address=data.address,
            password=hash_password(data.password),
            is_active=True,
        )
        db.add(customer)

    # ── Email must remain unique when supplied. ──────────────────────────
    if normalized_registration_email:
        existing_email = db.query(OnlineCustomerAuth).filter(
            func.lower(func.trim(OnlineCustomerAuth.email)) ==
            normalized_registration_email
        ).first()
        if existing_email and existing_email.id != customer.id:
            raise HTTPException(status_code=409, detail="Email already registered.")

    try:
        db.commit()
        db.refresh(customer)
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Failed to create customer account')
        raise HTTPException(status_code=500, detail="Failed to create customer account. Please try again.")

    # Send Welcome Email with Credentials (only if email provided)
    try:
        if EmailNotificationService and data.email:
            subject, body = EmailNotificationService.welcome_credentials_template(data.name, "[HIDDEN FOR SECURITY]", "Customer")
            from email_notifications import EmailNotificationType
            EmailNotificationService.create_notification(
                db=db,
                user_id=None,
                customer_id=customer.id,
                recipient_email=data.email,
                notification_type=EmailNotificationType.CUSTOMER_REGISTRATION,
                subject=subject,
                body=body,
                send_immediately=True,
            )
    except Exception as e:
        logger.warning("Failed to send welcome email (%s)", type(e).__name__)

    token = create_access_token({
        "sub": str(customer.id),
        "role": ROLE_CUSTOMER,
        "auth_version": int(customer.auth_version or 1),
    })
    return {
        "message": "Customer account created successfully.",
        "access_token": token,
        "token_type": "bearer",
        "customer_id": customer.id,
        "name": customer.user_name,
    }


@router.post("/customer/login")
def customer_login(
    data: CustomerLogin,
    request: Request,
    db: Session = Depends(get_db),
):
    """Customer login — supports login by email OR phone"""
    ip = get_client_ip(request)
    check_login_lockout(ip)

    if not data.email and not data.phone:
        raise HTTPException(status_code=422, detail="Provide either email or phone to login.")

    # Look up by phone first (Flutter app), then fall back to email
    user = None
    if data.phone:
        user = db.query(OnlineCustomerAuth).filter(OnlineCustomerAuth.phone == data.phone).first()
    if not user and data.email:
        normalized_login_email = data.email.strip().lower()
        user = db.query(OnlineCustomerAuth).filter(
            func.lower(func.trim(OnlineCustomerAuth.email)) ==
            normalized_login_email
        ).first()

    if not user or not user.is_active or not verify_password(data.password, user.password):
        record_login_failure(ip)
        raise HTTPException(status_code=401, detail="Invalid credentials.")

    record_login_success(ip)
    token = create_access_token({
        "sub": str(user.id),
        "role": ROLE_CUSTOMER,
        "auth_version": int(user.auth_version or 1),
    })
    return {
        "access_token": token,
        "token_type": "bearer",
        "customer_id": user.id,
        "name": user.user_name,
        "email": user.email,
        "phone": user.phone,
        "address": user.address,
        "city": user.city,
        "customer": {
            "id": user.id,
            "name": user.user_name,
            "email": user.email,
            "phone": user.phone,
            "address": user.address,
            "city": user.city,
        },
    }


@router.post("/customer/logout")
def customer_logout(
    current_user: dict = Depends(get_active_store_customer),
    db: Session = Depends(get_db),
):
    """Revoke every active storefront-customer access token on this account."""
    customer = (
        db.query(OnlineCustomerAuth)
        .filter(OnlineCustomerAuth.id == int(current_user["user_id"]))
        .with_for_update()
        .first()
    )
    if not customer or not customer.is_active:
        raise HTTPException(status_code=401, detail="Customer account is no longer available.")

    customer.auth_version = int(customer.auth_version or 1) + 1
    try:
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Customer logout could not revoke the session version")
        raise HTTPException(
            status_code=503,
            detail="Unable to revoke customer sessions right now. Please retry.",
        )

    return {
        "success": True,
        "message": "Logged out from all customer devices.",
    }


@router.get("/customer/me")
def get_current_customer(
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_active_store_customer),
):
    """Return the authenticated storefront customer's account profile."""
    customer_id = int(current_user["user_id"])
    user = db.query(OnlineCustomerAuth).filter(
        OnlineCustomerAuth.id == customer_id,
        OnlineCustomerAuth.is_active == True,
    ).first()
    if not user:
        raise HTTPException(status_code=401, detail="Customer account is no longer available.")

    return {
        "customer": {
            "id": user.id,
            "name": user.user_name,
            "email": user.email,
            "phone": user.phone,
            "address": user.address,
            "city": user.city,
        }
    }


@router.post("/customer/login/phone")
def customer_login_phone(
    data: CustomerLoginPhone,
    request: Request,
    db: Session = Depends(get_db),
):
    """Customer login via phone number — returns JWT with CUSTOMER role"""
    ip = get_client_ip(request)
    check_login_lockout(ip)

    user = db.query(OnlineCustomerAuth).filter(OnlineCustomerAuth.phone == data.phone).first()
    if not user or not user.is_active or not verify_password(data.password, user.password):
        record_login_failure(ip)
        raise HTTPException(status_code=401, detail="Invalid phone or password.")

    record_login_success(ip)
    token = create_access_token({
        "sub": str(user.id),
        "role": ROLE_CUSTOMER,
        "auth_version": int(user.auth_version or 1),
    })
    return {
        "access_token": token,
        "token_type": "bearer",
        "customer_id": user.id,
        "name": user.user_name,
        "email": user.email,
        "phone": user.phone,
    }


def _customer_reset_generic_message():
    return {
        "message": "If this account is registered with an email, a password reset OTP has been sent."
    }


def _generate_customer_reset_otp() -> str:
    return f"{secrets.randbelow(900000) + 100000:06d}"


def _customer_reset_token_hash(value: str) -> str:
    # Used for six-digit OTPs and high-entropy reset proof tokens. HMAC protects
    # OTPs from offline guessing if the database is exposed.
    return otp_fingerprint(value, purpose="customer-password-reset")


@router.post("/customer/request-password-reset-otp")
def request_customer_password_reset_otp(
    data: CustomerPasswordResetOtpRequest,
    http_request: Request,
    db: Session = Depends(get_db),
    _rl: None = Depends(check_rate_limit),
):
    """Send a reset OTP only to an active customer account with this email.

    The public response is intentionally identical for existing and unknown
    accounts so this endpoint cannot be used to enumerate registered emails.
    """
    normalized_email = data.email.strip().lower()
    generic_response = _customer_reset_generic_message()

    # Apply IP limits before account lookup, and account limits before delivery.
    # A throttled email still receives the same generic response as an unknown
    # account so this route does not disclose whether the address is registered.
    enforce_keyed_rate_limit(
        "customer-password-reset-ip",
        get_client_ip(http_request),
        max_requests=10,
        window_seconds=900,
        detail="Too many password-reset requests from this network. Please try again later.",
    )
    for suffix, limit, window in (
        ("minute", 1, 60),
        ("hour", 5, 3600),
        ("day", 10, 86400),
    ):
        try:
            enforce_keyed_rate_limit(
                f"customer-password-reset-{suffix}",
                normalized_email,
                max_requests=limit,
                window_seconds=window,
                detail="Password-reset request limit reached. Please try again later.",
            )
        except HTTPException as exc:
            if exc.status_code == 429:
                return generic_response
            raise

    user = db.query(OnlineCustomerAuth).filter(
        func.lower(func.trim(OnlineCustomerAuth.email)) == normalized_email
    ).with_for_update().first()

    if (
        not user
        or not user.is_active
        or not (user.email or "").strip()
        or not EmailNotificationService
    ):
        return generic_response

    # The customer row lock serializes parallel requests for this account.
    now = utc_now_naive()
    recent_otp_count = db.query(CustomerPasswordResetOtp).filter(
        CustomerPasswordResetOtp.customer_id == user.id,
        CustomerPasswordResetOtp.created_at >= now - timedelta(minutes=10),
    ).count()
    if recent_otp_count >= 3:
        return generic_response

    try:
        enforce_password_reset_delivery_budget()
    except HTTPException as exc:
        if exc.status_code == 429:
            return generic_response
        raise

    existing = db.query(CustomerPasswordResetOtp).filter(
        CustomerPasswordResetOtp.customer_id == user.id,
        CustomerPasswordResetOtp.used == False,
    ).all()
    for challenge in existing:
        challenge.used = True

    otp = _generate_customer_reset_otp()
    challenge = CustomerPasswordResetOtp(
        customer_id=user.id,
        otp_hash=_customer_reset_token_hash(otp),
        otp_expires_at=utc_now_naive() + timedelta(minutes=10),
        otp_attempts=0,
        verified_at=None,
        reset_token_hash=None,
        reset_token_expires_at=None,
        used=False,
    )
    db.add(challenge)

    try:
        subject, body, html_body = EmailNotificationService.send_otp_template(
            otp,
            "Customer Password Reset",
            name=getattr(user, "user_name", None) or "there",
            email=user.email,
            expiry_minutes=10,
        )
        sent = EmailNotificationService.send_email(
            recipient_email=user.email,
            subject=subject,
            body=body,
            html_body=html_body,
        )
        if not sent:
            db.rollback()
            logger.warning(
                "Customer password-reset OTP delivery was not confirmed for customer_id=%s",
                user.id,
            )
            return generic_response

        db.commit()
        return generic_response
    except Exception:
        db.rollback()
        logger.exception(
            "Customer password-reset OTP request failed for customer_id=%s",
            user.id,
        )
        return generic_response


@router.post("/customer/verify-password-reset-otp")
def verify_customer_password_reset_otp(
    data: CustomerVerifyPasswordResetOtp,
    http_request: Request,
    db: Session = Depends(get_db),
    _rl: None = Depends(check_rate_limit),
):
    """Verify the backend-generated OTP and issue a short-lived reset token."""
    normalized_email = data.email.strip().lower()
    failure_scope = "customer-password-reset-otp"
    enforce_keyed_rate_limit(
        "customer-password-reset-verify-ip",
        get_client_ip(http_request),
        max_requests=20,
        window_seconds=900,
        detail="Too many OTP verification requests from this network. Please try again later.",
    )
    check_keyed_failure_limit(
        failure_scope,
        normalized_email,
        max_failures=5,
        window_seconds=900,
        detail="Too many incorrect OTP attempts. Please request a new OTP later.",
    )

    user = db.query(OnlineCustomerAuth).filter(
        func.lower(func.trim(OnlineCustomerAuth.email)) == normalized_email
    ).first()

    if not user or not user.is_active:
        record_keyed_failure(failure_scope, normalized_email, window_seconds=900)
        raise HTTPException(
            status_code=400,
            detail="Invalid or expired reset OTP.",
        )

    challenge = db.query(CustomerPasswordResetOtp).filter(
        CustomerPasswordResetOtp.customer_id == user.id,
        CustomerPasswordResetOtp.used == False,
        CustomerPasswordResetOtp.otp_expires_at > utc_now_naive(),
    ).order_by(CustomerPasswordResetOtp.id.desc()).with_for_update().first()

    if not challenge:
        record_keyed_failure(failure_scope, normalized_email, window_seconds=900)
        raise HTTPException(
            status_code=400,
            detail="Invalid or expired reset OTP.",
        )

    if challenge.otp_attempts >= 5:
        challenge.used = True
        db.commit()
        record_keyed_failure(failure_scope, normalized_email, window_seconds=900)
        raise HTTPException(
            status_code=429,
            detail="Too many incorrect OTP attempts. Request a new OTP.",
        )

    if not hmac.compare_digest(challenge.otp_hash, _customer_reset_token_hash(data.otp)):
        challenge.otp_attempts += 1
        if challenge.otp_attempts >= 5:
            challenge.used = True
        db.commit()
        record_keyed_failure(failure_scope, normalized_email, window_seconds=900)
        raise HTTPException(
            status_code=400,
            detail="Invalid or expired reset OTP.",
        )

    clear_keyed_failures(failure_scope, normalized_email)
    reset_token = secrets.token_urlsafe(48)
    challenge.reset_token_hash = _customer_reset_token_hash(reset_token)
    challenge.reset_token_expires_at = utc_now_naive() + timedelta(minutes=10)
    challenge.verified_at = utc_now_naive()
    challenge.otp_attempts = challenge.otp_attempts
    db.commit()

    return {
        "message": "OTP verified successfully.",
        "reset_token": reset_token,
        "expires_in": 600,
    }


@router.post("/customer/reset-password")
def reset_customer_password(
    data: CustomerResetPassword,
    http_request: Request,
    db: Session = Depends(get_db),
    _rl: None = Depends(check_rate_limit),
):
    """Consume the verified OTP reset token and set the customer password."""
    enforce_keyed_rate_limit(
        "customer-password-reset-verify-ip",
        get_client_ip(http_request),
        max_requests=20,
        window_seconds=900,
        detail="Too many password-reset requests from this network. Please try again later.",
    )
    token_hash = _customer_reset_token_hash(data.reset_token)

    challenge = db.query(CustomerPasswordResetOtp).filter(
        CustomerPasswordResetOtp.reset_token_hash == token_hash,
        CustomerPasswordResetOtp.used == False,
        CustomerPasswordResetOtp.verified_at.isnot(None),
        CustomerPasswordResetOtp.reset_token_expires_at > utc_now_naive(),
    ).with_for_update().first()

    if not challenge:
        raise HTTPException(
            status_code=400,
            detail="Password reset authorization is invalid or expired. Request a new OTP.",
        )

    user = db.query(OnlineCustomerAuth).filter(
        OnlineCustomerAuth.id == challenge.customer_id
    ).with_for_update().first()

    if not user or not user.is_active:
        raise HTTPException(status_code=400, detail="Customer account is unavailable.")

    user.password = hash_password(data.new_password)
    user.auth_version = int(user.auth_version or 1) + 1
    challenge.used = True

    db.query(CustomerPasswordResetOtp).filter(
        CustomerPasswordResetOtp.customer_id == user.id,
        CustomerPasswordResetOtp.id != challenge.id,
        CustomerPasswordResetOtp.used == False,
    ).update({"used": True}, synchronize_session=False)

    try:
        db.commit()
    except Exception:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail="Unable to reset password. Please try again.",
        )

    return {
        "message": "Password reset successfully. You can now sign in with your new password."
    }


@router.post("/customer/forgot-password")
def forgot_password(
    data: CustomerForgot,
    http_request: Request,
    db: Session = Depends(get_db),
    _rl: None = Depends(check_rate_limit),
):
    """Compatibility alias for clients that still call /forgot-password."""
    if not data.email:
        return _customer_reset_generic_message()
    request = CustomerPasswordResetOtpRequest(email=data.email)
    return request_customer_password_reset_otp(request, http_request, db, _rl)


# =====================
# SHOP DISCOVERY
# =====================
@router.get("/marketplace/search")
def marketplace_search(
    q: str = Query("", max_length=80),
    mode: str = Query("all", pattern=r"^(all|shops|products)$"),
    limit: int = Query(24, ge=1, le=100),
    db: Session = Depends(get_db),
):
    """Global online marketplace search.

    Only shops that explicitly enabled online shopping are visible.
    """
    query = sanitize_input(q or "", "q").strip()
    shops = []
    products = []

    if not query:
        shop_rows = (
            db.query(ShopProfile)
            .filter(
                ShopProfile.is_online_store_enabled == True,
                (ShopProfile.is_active == True) | (ShopProfile.is_active.is_(None)),
            )
            .order_by(ShopProfile.shop_name.asc())
            .limit(limit)
            .all()
        )
    else:
        like = f"%{query}%"
        shop_rows = (
            db.query(ShopProfile)
            .filter(
                ShopProfile.is_online_store_enabled == True,
                (ShopProfile.is_active == True) | (ShopProfile.is_active.is_(None)),
                or_(
                    ShopProfile.shop_name.ilike(like),
                    ShopProfile.shop_type.ilike(like),
                    ShopProfile.shop_categories.ilike(like),
                    ShopProfile.shop_tagline.ilike(like),
                    ShopProfile.shop_description.ilike(like),
                    ShopProfile.city.ilike(like),
                    ShopProfile.address.ilike(like),
                ),
            )
            .order_by(ShopProfile.shop_name.asc())
            .limit(limit)
            .all()
        )

    if mode in ("all", "shops"):
        shops = [
            {
                "shop_id": shop.shop_id,
                "shop_name": shop.shop_name,
                "tagline": shop.shop_tagline or "",
                "description": shop.shop_description or "",
                "shop_type": shop.shop_type or "General",
                "address": shop.address or "",
                "address_line1": shop.address_line1 or "",
                "address_line2": shop.address_line2 or "",
                "location": shop.location or "",
                "city": shop.city or "",
                "state": shop.state or "",
                "postal_code": shop.postal_code or "",
                "latitude": shop.latitude,
                "longitude": shop.longitude,
                "phone": shop.phone or "",
                "email": shop.email or "",
                "website": shop.website or "",
                "logo_url": shop.logo_url,
                "shop_description": shop.shop_description or "",
                "categories": (
                    [item.strip() for item in str(shop.shop_categories or "").split(",") if item.strip()]
                    if shop.shop_categories and not str(shop.shop_categories).strip().startswith("[")
                    else shop.shop_categories
                ),
                "online_setup_fee": float(getattr(shop, "online_setup_fee", 0) or 0),
                "min_order": float(getattr(shop, "online_min_order", 0) or 0),
                "delivery_fee": float(getattr(shop, "online_delivery_fee", 0) or 0),
                "offer_delivery": bool(getattr(shop, "online_offer_delivery", True)),
                "offer_pickup": bool(getattr(shop, "online_offer_pickup", True)),
                "accept_cod": bool(getattr(shop, "online_accept_cod", True)),
                "accept_online": bool(getattr(shop, "online_accept_online", False)),
                **_shop_reputation(shop),
            }
            for shop in shop_rows
        ]

    if mode in ("all", "products") and query:
        tokens = _shopping_tokens(query)
        max_price = _extract_max_price(query)
        conditions = []
        for token in tokens or [query.lower()]:
            token_like = f"%{token}%"
            conditions.append(
                or_(
                    Product.product_name.ilike(token_like),
                    Product.category.ilike(token_like),
                    Product.description.ilike(token_like),
                )
            )
        product_query = (
            db.query(Product, ShopProfile)
            .join(ShopProfile, ShopProfile.shop_id == Product.user_id)
            .filter(
                ShopProfile.is_online_store_enabled == True,
                (ShopProfile.is_active == True) | (ShopProfile.is_active.is_(None)),
                Product.is_active == True,
                Product.current_stock > 0,
                or_(*conditions),
            )
        )
        if max_price is not None:
            product_query = product_query.filter(Product.unit_price <= max_price)
        rows = product_query.order_by(Product.unit_price.asc()).limit(limit * 3).all()
        products = [
            {
                "product_id": product.id,
                "product_name": product.product_name,
                "category": product.category,
                "image_url": product.image_url,
                "price": float(product.unit_price),
                "stock_available": int(product.current_stock or 0),
                "shop_id": shop.shop_id,
                "shop_name": shop.shop_name,
                "shop_address": shop.address or "",
                "online_setup_fee": float(getattr(shop, "online_setup_fee", 0) or 0),
                "delivery_fee": float(getattr(shop, "online_delivery_fee", 0) or 0),
                "min_order": float(getattr(shop, "online_min_order", 0) or 0),
                **_shop_reputation(shop),
            }
            for product, shop in rows
        ]

    return {"query": query, "mode": mode, "shops": shops, "products": products}


@router.get("/ai/recommend")
def ai_shopping_recommendations(
    q: str = Query(..., min_length=2, max_length=120),
    limit: int = Query(10, ge=1, le=10),
    db: Session = Depends(get_db),
):
    """Customer shopping assistant.

    This is a deterministic AI-style ranking layer: it understands common
    shopping intents (cheap/budget/under-price/highest-rated) and searches
    every online-enabled shop before ranking the best matches.
    """
    query = sanitize_input(q, "q").strip()
    lower = query.lower()
    wants_low_price = any(word in lower for word in ("cheap", "cheapest", "low price", "lowest price", "budget", "affordable"))
    wants_rating = any(word in lower for word in ("best", "highest rated", "top rated", "rating", "rated"))
    max_price = _extract_max_price(query)
    tokens = _shopping_tokens(query)

    conditions = []
    for token in tokens or [query.lower()]:
        like = f"%{token}%"
        conditions.append(
            or_(
                Product.product_name.ilike(like),
                Product.category.ilike(like),
                Product.description.ilike(like),
            )
        )

    product_query = (
        db.query(Product, ShopProfile)
        .join(ShopProfile, ShopProfile.shop_id == Product.user_id)
        .filter(
            ShopProfile.is_online_store_enabled == True,
            (ShopProfile.is_active == True) | (ShopProfile.is_active.is_(None)),
            Product.is_active == True,
            Product.current_stock > 0,
            or_(*conditions),
        )
    )
    if max_price is not None:
        product_query = product_query.filter(Product.unit_price <= max_price)

    rows = product_query.limit(250).all()
    candidates = []
    for product, shop in rows:
        rating = float(getattr(shop, "rating_score", 0.0) or 0.0)
        rating_count = int(getattr(shop, "rating_count", 0) or 0)
        price = float(product.unit_price)
        candidates.append({
            "product_id": product.id,
            "product_name": product.product_name,
            "category": product.category,
            "price": price,
            "stock_available": int(product.current_stock or 0),
            "shop_id": shop.shop_id,
            "shop_name": shop.shop_name,
            "shop_address": shop.address or "",
            "rating": round(rating, 2),
            "rating_count": rating_count,
        })

    if wants_low_price:
        candidates.sort(key=lambda x: (x["price"], -x["rating"], -x["rating_count"]))
    elif wants_rating:
        candidates.sort(key=lambda x: (-x["rating"], -x["rating_count"], x["price"]))
    else:
        candidates.sort(key=lambda x: (x["price"], -x["rating"], -x["rating_count"]))

    recommendations = candidates[:limit]
    if not recommendations:
        response = "I couldn't find that product in any shop that has Online Shopping enabled."
    elif wants_low_price:
        response = f"I found {len(recommendations)} matching options and ranked them by lowest price, then shop rating."
    elif wants_rating:
        response = f"I found {len(recommendations)} matching options and ranked them by shop rating, then price."
    else:
        response = f"I found {len(recommendations)} matching options and ranked them by price and shop rating."

    return {
        "query": query,
        "intent": {
            "low_price": wants_low_price,
            "rating_priority": wants_rating,
            "max_price": max_price,
        },
        "response": response,
        "recommendations": recommendations,
    }


@router.get("/shops")
def list_online_shops(
    skip: int = 0,
    limit: int = Query(50, le=200),
    db: Session = Depends(get_db),
):
    """List all public online-enabled shops for customer web/app discovery."""
    rows = (
        db.query(ShopProfile)
        .filter(
            ShopProfile.is_online_store_enabled == True,
            (ShopProfile.is_active == True) | (ShopProfile.is_active.is_(None)),
        )
        .order_by(ShopProfile.shop_name.asc())
        .offset(skip)
        .limit(limit)
        .all()
    )
    return {
        "shops": [
            {
                "shop_id": shop.shop_id,
                "shop_name": shop.shop_name,
                "shop_type": shop.shop_type or "General",
                "tagline": shop.shop_tagline or "",
                "description": shop.shop_description or "",
                "address": shop.address or "",
                "city": shop.city or "",
                "state": shop.state or "",
                "postal_code": shop.postal_code or "",
                "phone": shop.phone or "",
                "email": shop.email or "",
                "website": shop.website or "",
                "logo_url": shop.logo_url,
                "categories": _safe_json_list(shop.shop_categories) if '_safe_json_list' in globals() else [],
                **_shop_reputation(shop),
            }
            for shop in rows
        ],
        "count": len(rows),
    }


@router.get("/shops/nearby")
def find_nearby_shops(
    city: Optional[str] = None,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    radius_km: float = 5.0,
    skip: int = 0,
    limit: int = Query(20, le=100),
    db: Session = Depends(get_db),
):
    """
    Find shops near a location.
    Supports two modes:
    1. ?city=Mumbai — simple string matching
    2. ?lat=19.0&lng=72.8&radius_km=5 — GPS radius (Haversine formula)
    Only returns shops with is_online_store_enabled=True
    """
    query = db.query(ShopProfile).filter(ShopProfile.is_online_store_enabled == True, (ShopProfile.is_active == True) | (ShopProfile.is_active.is_(None)))

    if city:
        city_clean = sanitize_input(city, "city")
        query = query.filter(
            or_(
                ShopProfile.address.ilike(f"%{city_clean}%"),
                ShopProfile.city.ilike(f"%{city_clean}%"),
                ShopProfile.location.ilike(f"%{city_clean}%"),
            )
        )

    if lat is not None and lng is not None:
        # Bounding box pre-filter for DB speed (BUG-B12)
        # 1 degree lat is approx 111 km
        lat_delta = radius_km / 111.0
        lng_delta = radius_km / (111.0 * math.cos(math.radians(lat))) if math.cos(math.radians(lat)) != 0 else 0
        
        query = query.filter(
            ShopProfile.latitude != None,
            ShopProfile.longitude != None,
            ShopProfile.latitude.between(lat - lat_delta, lat + lat_delta),
            ShopProfile.longitude.between(lng - lng_delta, lng + lng_delta)
        )
        
    all_shops = query.all()

    if lat is not None and lng is not None:
        # Filter exact distance by Haversine
        def haversine(lat1, lon1, lat2, lon2):
            """Calculate distance in km between two lat/lng points"""
            if lat2 is None or lon2 is None: return float("inf")
            R = 6371  # Earth radius in km
            dlat = math.radians(lat2 - lat1)
            dlon = math.radians(lon2 - lon1)
            a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon/2)**2
            return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1-a))

        all_shops = [s for s in all_shops if haversine(lat, lng, s.latitude, s.longitude) <= radius_km]
        all_shops.sort(key=lambda shop: haversine(lat, lng, shop.latitude, shop.longitude))

    all_shops = all_shops[skip:skip + limit]

    return {
        "shops": [
            {
                "shop_id": s.shop_id,
                "shop_name": s.shop_name,
                "address": s.address or "",
                "address_line1": s.address_line1 or "",
                "address_line2": s.address_line2 or "",
                "location": s.location or "",
                "city": s.city or "",
                "state": s.state or "",
                "postal_code": s.postal_code or "",
                "latitude": s.latitude,
                "longitude": s.longitude,
                "phone": s.phone or "",
                "email": s.email or "",
                "logo_url": s.logo_url,
                "shop_type": s.shop_type or "General",
                "tagline": s.shop_tagline or "",
                "description": s.shop_description or "",
                "categories": _safe_json_list(s.shop_categories),
                "website": s.website or "",
                "is_online": True,
                "distance_km": (
                    round(haversine(lat, lng, s.latitude, s.longitude), 2)
                    if lat is not None and lng is not None
                    else None
                ),
                **_shop_reputation(s),
            }
            for s in all_shops
        ],
        "count": len(all_shops),
    }


@router.get("/shops/{shop_id}/products")
def browse_shop_products(
    shop_id: str,
    category: Optional[str] = None,
    skip: int = 0,
    limit: int = Query(50, le=200),
    db: Session = Depends(get_db)
):
    """Browse products for a specific online shop"""
    normalized_shop_id = str(shop_id).strip()
    if not re.fullmatch(r"\d{1,10}", normalized_shop_id):
        raise HTTPException(status_code=422, detail="Invalid shop ID.")
    shop_id_int = int(normalized_shop_id)
    if shop_id_int <= 0:
        raise HTTPException(status_code=422, detail="Invalid shop ID.")

    # Marketplace visibility is opt-in: disabled shops are never exposed.
    profile = db.query(ShopProfile).filter(
        ShopProfile.shop_id == shop_id_int,
        ShopProfile.is_online_store_enabled == True,
        (ShopProfile.is_active == True) | (ShopProfile.is_active.is_(None)),
    ).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Shop not found or Online Shopping is disabled.")

    # Show ALL active products (even if stock is 0 — shopkeeper may not have updated)
    q = db.query(Product).filter(
        Product.user_id == shop_id_int,
        Product.is_active == True,
    )
    if category:
        q = q.filter(Product.category == category)

    products = q.offset(skip).limit(limit).all()
    # Resolve all category discounts in one query instead of one SELECT per
    # product. This was producing repeated flash_sales round trips on shop pages.
    discounts_by_category = get_active_discounts(
        db,
        shop_id_int,
        {product.category for product in products if product.category},
    )

    return {
        "shop_name": profile.shop_name,
        "shop_tagline": profile.shop_tagline or "",
        "shop_description": profile.shop_description or "",
        "shop_type": profile.shop_type or "General",
        "shop_phone": profile.phone or "",
        "shop_website": profile.website or "",
        "shop_address": profile.address or "",
        "shop_city": profile.city or "",
        "shop_state": profile.state or "",
        "shop_postal_code": profile.postal_code or "",
        # Public shop coordinates power a direct customer directions link.
        "shop_latitude": profile.latitude,
        "shop_longitude": profile.longitude,
        "shop_logo_url": profile.logo_url,
        "shop_categories": profile.shop_categories or "",
        "rating": round(float(getattr(profile, "rating_score", 0.0) or 0.0), 2),
        "rating_count": int(getattr(profile, "rating_count", 0) or 0),
        "online_setup_fee": float(getattr(profile, "online_setup_fee", 0) or 0),
        "min_order": float(getattr(profile, "online_min_order", 0) or 0),
        "delivery_fee": float(getattr(profile, "online_delivery_fee", 0) or 0),
        "offer_delivery": bool(getattr(profile, "online_offer_delivery", True)),
        "offer_pickup": bool(getattr(profile, "online_offer_pickup", True)),
        "accept_cod": bool(getattr(profile, "online_accept_cod", True)),
        "accept_online": bool(getattr(profile, "online_accept_online", False)),
        "is_online": True,
        "products": [
            {
                "id": product.id,
                "name": product.product_name,
                "category": product.category,
                "price": (
                    round(
                        float(product.unit_price)
                        * (1.0 - discount / 100.0),
                        2,
                    )
                    if discount > 0
                    else float(product.unit_price)
                ),
                "original_price": float(product.unit_price),
                "discount_pct": discount,
                "flash_sale_active": discount > 0,
                "stock_available": (
                    product.current_stock
                    if product.current_stock is not None
                    else 999
                ),
                "description": product.description,
                "image_url": product.image_url,
            }
            for product in products
            for discount in [discounts_by_category.get(product.category, 0.0)]
        ],
    }


# =====================
# ORDER PLACEMENT
# =====================
def _compute_online_order_pricing(
    db: Session,
    shop_id: int,
    profile: Any,
    items_subtotal: float,
    payment_method: str,
    raw_coupon_code: Optional[str],
    fulfillment_method: str = "DELIVERY",
) -> dict[str, Any]:
    """Shared order pricing & validation for logged-in and guest checkout."""

    online_setup_fee = round(float(getattr(profile, "online_setup_fee", 0) or 0), 2)
    min_order = round(float(getattr(profile, "online_min_order", 0) or 0), 2)
    delivery_fee = round(float(getattr(profile, "online_delivery_fee", 0) or 0), 2)
    offer_delivery = bool(getattr(profile, "online_offer_delivery", True))
    offer_pickup = bool(getattr(profile, "online_offer_pickup", True))
    accept_cod = bool(getattr(profile, "online_accept_cod", True))
    accept_online = bool(getattr(profile, "online_accept_online", False))

    if min_order > 0 and items_subtotal < min_order:
        raise HTTPException(
            status_code=400,
            detail=f"Minimum online order is ₹{min_order:.2f}. Add ₹{max(0.0, min_order - items_subtotal):.2f} more.",
        )
    selected_fulfillment = str(fulfillment_method or "DELIVERY").strip().upper()
    if selected_fulfillment not in {"DELIVERY", "PICKUP"}:
        raise HTTPException(status_code=422, detail="Fulfillment must be DELIVERY or PICKUP.")
    if selected_fulfillment == "DELIVERY" and not offer_delivery:
        raise HTTPException(status_code=400, detail="This shop is not accepting delivery orders.")
    if selected_fulfillment == "PICKUP" and not offer_pickup:
        raise HTTPException(status_code=400, detail="This shop is not accepting pickup orders.")
    if not accept_cod and not accept_online:
        raise HTTPException(status_code=400, detail="This shop has no online payment method enabled.")
    selected_payment_method = (payment_method or "COD").upper()
    if selected_payment_method == "COD" and not accept_cod:
        raise HTTPException(status_code=400, detail="Cash on delivery is disabled for this shop.")
    if selected_payment_method == "UPI" and not accept_online:
        raise HTTPException(status_code=400, detail="Online UPI payment is not enabled for this shop.")

    discount_amount = 0.0
    coupon_code = (raw_coupon_code or "").strip().upper() or None
    if coupon_code:
        from models import RetailCoupon
        from growth_suite import _coupon_value
        coupon = db.query(RetailCoupon).filter(
            RetailCoupon.shop_id == shop_id,
            RetailCoupon.code == coupon_code,
            RetailCoupon.is_active.is_(True),
        ).with_for_update().first()
        now = datetime.now(timezone.utc)
        if not coupon:
            raise HTTPException(status_code=400, detail="Invalid or inactive coupon.")
        if is_after_utc(coupon.starts_at, now):
            raise HTTPException(status_code=400, detail="Coupon is not active yet.")
        if is_before_utc(coupon.expires_at, now):
            raise HTTPException(status_code=400, detail="Coupon has expired.")
        if coupon.usage_limit is not None and coupon.used_count >= coupon.usage_limit:
            raise HTTPException(status_code=400, detail="Coupon usage limit reached.")
        discount_amount = _coupon_value(coupon, items_subtotal)
        if discount_amount <= 0:
            raise HTTPException(status_code=400, detail="Order does not meet the coupon requirements.")
        coupon.used_count = int(coupon.used_count or 0) + 1

    delivery_charge = delivery_fee if selected_fulfillment == "DELIVERY" else 0.0
    total_amount = round(
        max(0.0, items_subtotal - discount_amount) + online_setup_fee + delivery_charge,
        2,
    )
    return {
        "online_setup_fee": online_setup_fee,
        "min_order": min_order,
        "delivery_charge": delivery_charge,
        "discount_amount": discount_amount,
        "coupon_code": coupon_code,
        "selected_payment_method": selected_payment_method,
        "fulfillment_method": selected_fulfillment,
        "accept_cod": accept_cod,
        "accept_online": accept_online,
        "total_amount": total_amount,
    }


@router.post("/order")
def place_order(
    data: PlaceOrder,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_active_store_customer),
    _rl: None = Depends(check_rate_limit),
):
    """Place an online order at a specific shop"""
    customer_id = int(current_user["user_id"])

    # Serialize concurrent checkouts for this customer. With the order's
    # idempotency key checked after the lock is acquired, a retry that races
    # the first request returns the committed order instead of creating a
    # second invoice/stock reservation.
    customer_identity = db.query(OnlineCustomerAuth).with_for_update().filter(
        OnlineCustomerAuth.id == customer_id,
        OnlineCustomerAuth.is_active == True,
    ).first()
    if customer_identity is None:
        raise HTTPException(status_code=401, detail="Customer account is not active.")

    idempotency_key = (data.idempotency_key or "").strip() or None
    request_fingerprint = _online_order_request_fingerprint(
        shop_id=data.shop_id, customer_id=customer_id, items=data.items,
        delivery_address=data.delivery_address or "Store pickup",
        fulfillment_method=data.fulfillment_method, coupon_code=data.coupon_code,
        payment_method=data.payment_method,
    )
    if idempotency_key:
        existing_order = db.query(OnlineOrder).filter(
            OnlineOrder.shop_id == data.shop_id,
            OnlineOrder.customer_id == customer_id,
            OnlineOrder.idempotency_key == idempotency_key,
        ).first()
        if existing_order:
            if not _online_order_replay_matches(existing_order, request_fingerprint):
                raise HTTPException(status_code=409, detail="Idempotency key was already used for a different order payload.")
            profile = db.query(ShopProfile).filter(
                ShopProfile.shop_id == data.shop_id
            ).first()
            return {
                "message": "Order already placed.",
                "order_id": existing_order.id,
                "shop_name": profile.shop_name if profile else "",
                "total_amount": float(existing_order.total_amount),
                "items": json.loads(existing_order.items_json),
                "status": existing_order.order_status,
                "payment_method": existing_order.payment_method or "COD",
                "payment_status": existing_order.payment_status or "COD_DUE",
                "payment_confirmation_source": existing_order.payment_confirmation_source,
                "fulfillment_method": existing_order.fulfillment_method or "DELIVERY",
                "duplicate": True,
            }

    # Online ordering is opt-in and enforced server-side.
    profile = db.query(ShopProfile).filter(
        ShopProfile.shop_id == data.shop_id,
        ShopProfile.is_online_store_enabled == True,
        (ShopProfile.is_active == True) | (ShopProfile.is_active.is_(None)),
    ).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Shop not found or Online Shopping is disabled.")

    # Keep idempotent replays above this point readable after expiry, but reject
    # every new order before product locks or stock reservations begin.
    _require_active_online_order_entitlement(db, data.shop_id)

    # Validate all items and calculate subtotal. Add the configured online-only
    # setup fee once per order; never alter the product/POS price.
    order_items = []
    inventory_changes = []
    items_subtotal = 0.0

    for item in data.items:
        product = db.query(Product).with_for_update().filter(
            Product.id == item.product_id,
            Product.user_id == data.shop_id,
            Product.is_active == True,
        ).first()
        if not product:
            raise HTTPException(status_code=404, detail=f"Product ID {item.product_id} not found in this shop.")
        if product.current_stock < item.quantity:
            raise HTTPException(
                status_code=400,
                detail=f"Insufficient stock for '{product.product_name}'. Available: {product.current_stock}"
            )
        product.current_stock -= item.quantity
        inventory_changes.append({
            "product_id": product.id,
            "quantity": item.quantity,
            "new_stock": float(product.current_stock),
        })
        discount = get_active_discount(db, data.shop_id, product.category)
        price = float(product.unit_price)
        if discount > 0:
            price = round(price * (1.0 - discount / 100.0), 2)
        line_total = price * item.quantity
        items_subtotal += line_total
        order_items.append({
            "product_id": product.id,
            "product_name": product.product_name,
            "quantity": item.quantity,
            "unit_price": price,
            "line_total": line_total,
            "discount_pct": discount,
        })

    if data.fulfillment_method == "DELIVERY" and not (data.delivery_address and data.delivery_address.strip()):
        raise HTTPException(status_code=422, detail="Delivery address is required for delivery orders.")
    delivery_address = sanitize_input(
        data.delivery_address or "Store pickup",
        "delivery_address",
    )
    pricing = _compute_online_order_pricing(
        db=db,
        shop_id=data.shop_id,
        profile=profile,
        items_subtotal=items_subtotal,
        payment_method=data.payment_method,
        raw_coupon_code=data.coupon_code,
        fulfillment_method=data.fulfillment_method,
    )
    online_setup_fee = pricing["online_setup_fee"]
    min_order = pricing["min_order"]
    delivery_charge = pricing["delivery_charge"]
    discount_amount = pricing["discount_amount"]
    coupon_code = pricing["coupon_code"]
    selected_payment_method = pricing["selected_payment_method"]
    accept_cod = pricing["accept_cod"]
    accept_online = pricing["accept_online"]
    total_amount = pricing["total_amount"]

    order = OnlineOrder(
        shop_id=data.shop_id,
        customer_id=customer_id,
        total_amount=total_amount,
        payment_method=selected_payment_method,
        fulfillment_method=pricing["fulfillment_method"],
        payment_status="PENDING" if selected_payment_method == "UPI" else "COD_DUE",
        online_setup_fee=online_setup_fee,
        coupon_code=coupon_code,
        discount_amount=discount_amount,
        delivery_address=delivery_address,
        items_json=json.dumps(order_items),
        order_status="PENDING",
        idempotency_key=idempotency_key,
        idempotency_payload_hash=request_fingerprint,
    )
    db.add(order)
    try:
        # Persist the order and its change-feed events atomically. Redis is
        # only the low-latency signal; /api/sync/changes is the recovery path.
        db.flush()
        _record_online_order_stock_movements(db, order, order_items)
        durable_events = [
            append_sync_event(db, {
                "event_id": str(uuid4()),
                "type": "order.created",
                "shop_id": data.shop_id,
                "order_id": order.id,
                "customer_id": customer_id,
                "status": "PENDING",
                "fulfillment_method": order.fulfillment_method or "DELIVERY",
                "total_amount": float(total_amount),
            }),
            append_sync_event(db, {
                "event_id": str(uuid4()),
                "type": "inventory.changed",
                "shop_id": data.shop_id,
                "reference_type": "ONLINE_ORDER",
                "reference_id": str(order.id),
                "changes": inventory_changes,
            }),
        ]
        db.commit()
        db.refresh(order)
    except IntegrityError as e:
        db.rollback()
        if idempotency_key:
            duplicate_order = db.query(OnlineOrder).filter(
                OnlineOrder.shop_id == data.shop_id,
                OnlineOrder.customer_id == customer_id,
                OnlineOrder.idempotency_key == idempotency_key,
            ).first()
            if duplicate_order:
                if not _online_order_replay_matches(duplicate_order, request_fingerprint):
                    raise HTTPException(status_code=409, detail="Idempotency key was already used for a different order payload.")
                profile = db.query(ShopProfile).filter(ShopProfile.shop_id == data.shop_id).first()
                duplicate_items = json.loads(duplicate_order.items_json or "[]")
                return {
                    "message": "Order already placed.",
                    "order_id": duplicate_order.id,
                    "shop_name": profile.shop_name if profile else "",
                    "subtotal": round(sum(float(row.get("line_total", 0) or 0) for row in duplicate_items), 2),
                    "total_amount": float(duplicate_order.total_amount),
                    "items": duplicate_items,
                    "status": duplicate_order.order_status,
                    "payment_method": duplicate_order.payment_method or "COD",
                    "payment_status": duplicate_order.payment_status or "COD_DUE",
                    "payment_confirmation_source": duplicate_order.payment_confirmation_source,
                    "fulfillment_method": duplicate_order.fulfillment_method or "DELIVERY",
                    "duplicate": True,
                }
        raise HTTPException(status_code=409, detail="Order creation conflicted with an existing request. Refresh order history before retrying.")
    except Exception as e:
        logger.error("Failed to save online order for shop_id=%s customer_id=%s (%s)", data.shop_id, customer_id, type(e).__name__)
        db.rollback()
        raise HTTPException(status_code=500, detail="Unable to place order right now. Please try again later.")

    for event in durable_events:
        publish_realtime_event(event)

    # The PostgreSQL order is the source of truth. Also send a best-effort FCM
    # push to the owner so web-originated customer orders can alert the mobile
    # app even when the owner isn't actively connected to the realtime socket.
    try:
        owner_user = db.query(User).filter(
            User.id == data.shop_id,
            User.is_active.is_(True),
        ).first()
        if owner_user and owner_user.fcm_token:
            import firebase_admin
            from firebase_admin import messaging
            if firebase_admin._apps:
                messaging.send(
                    messaging.Message(
                        notification=messaging.Notification(
                            title="New online order",
                            body=f"Order #{order.id} received · ₹{total_amount:.2f}",
                        ),
                        data={
                            "type": "NEW_ONLINE_ORDER",
                            "order_id": str(order.id),
                            "shop_id": str(data.shop_id),
                        },
                        token=owner_user.fcm_token,
                    )
                )
    except Exception as notification_error:
        # Notifications must never turn a successfully saved order into a failed order.
        logger.warning(
            "Online order push failed for shop_id=%s order_id=%s: %s",
            data.shop_id, order.id, notification_error,
        )

    return {
        "message": "Order placed successfully! The shop will confirm shortly.",
        "order_id": order.id,
        "shop_name": profile.shop_name,
        "subtotal": round(items_subtotal, 2),
        "discount_amount": discount_amount,
        "coupon_code": coupon_code,
        "online_setup_fee": online_setup_fee,
        "delivery_fee": delivery_charge,
        "min_order": min_order,
        "accept_cod": accept_cod,
        "accept_online": accept_online,
        "total_amount": total_amount,
        "items": order_items,
        "status": "PENDING",
        "payment_method": order.payment_method,
        "payment_status": order.payment_status,
        "payment_confirmation_source": order.payment_confirmation_source,
    }


def _guest_phone_matches_verified(provided_phone: str, verified_phone: str) -> bool:
    """Compare a guest-entered phone with a verified Firebase E.164 phone."""
    provided = re.sub(r"\D", "", str(provided_phone or ""))
    verified = re.sub(r"\D", "", str(verified_phone or ""))
    if not provided or not verified:
        return False
    if provided == verified:
        return True

    # Accept India's common local 10-digit form only when the verified number
    # is explicitly an Indian +91 number. Do not use substring matching.
    local = provided[1:] if len(provided) == 11 and provided.startswith("0") else provided
    return (
        len(local) == 10
        and verified.startswith("91")
        and len(verified) == 12
        and verified.endswith(local)
    )


def _require_active_online_order_entitlement(db: Session, shop_id: int) -> None:
    """Reject new online orders when the shop has no active online-order entitlement.

    Existing order replays/tracking remain available; this guard is called only
    after the idempotency replay path and before creating customers or reserving stock.
    """
    from subscription_entitlements import get_shop_entitlements

    entitlement = get_shop_entitlements(db, int(shop_id))
    status = str(entitlement.get("status") or "").strip().upper()
    features = entitlement.get("features") or {}
    feature_enabled = isinstance(features, dict) and features.get("online_orders") is True

    # Expired and payment-pending shops retain read access, but may not create
    # new orders. Do not use feature_is_allowed here: it deliberately returns
    # True for expired accounts to preserve read-only access.
    if status in {"EXPIRED", "PAYMENT_PENDING"} or not feature_enabled:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "SUBSCRIPTION_REQUIRED",
                "feature": "online_orders",
                "status": status or "UNKNOWN",
                "message": (
                    "This shop cannot accept new online orders until its "
                    "subscription is active. Existing orders remain available."
                ),
                "upgrade_path": "/subscriptions",
            },
        )


def _validate_guest_checkout_payment_method(profile, payment_method: str) -> str:
    """Validate the guest checkout method against the shop owner's current settings."""
    selected = str(payment_method or "COD").strip().upper()
    accept_cod = bool(getattr(profile, "online_accept_cod", True))
    accept_online = bool(getattr(profile, "online_accept_online", False))

    if not accept_cod and not accept_online:
        raise HTTPException(
            status_code=400,
            detail="This shop has no online payment method enabled.",
        )
    if selected == "COD" and not accept_cod:
        raise HTTPException(status_code=400, detail="Cash on delivery is disabled for this shop.")
    if selected == "UPI" and not accept_online:
        raise HTTPException(status_code=400, detail="Online UPI payment is not enabled for this shop.")
    if selected not in {"COD", "UPI"}:
        raise HTTPException(status_code=400, detail="Unsupported online payment method.")
    return selected


@router.post("/guest-order")
def place_guest_order(
    data: GuestOrder,
    db: Session = Depends(get_db),
    _rl: None = Depends(check_rate_limit),
):
    """Place an online order as a guest (no auth required)"""
    logger.info("Received guest order: shop_id=%s items_count=%s", data.shop_id, len(data.items))
    
    # Guest checkout must prove ownership of the supplied phone before the
    # API issues a bearer tracking credential or creates a guest account.
    if data.firebase_id_token:
        try:
            import firebase_admin
            if not firebase_admin._apps:
                raise HTTPException(
                    status_code=503,
                    detail="Phone verification is temporarily unavailable. Please retry later.",
                )

            from firebase_admin import auth
            decoded_token = auth.verify_id_token(data.firebase_id_token)
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning(
                "Guest-order phone token validation failed for shop_id=%s (%s)",
                data.shop_id,
                type(exc).__name__,
            )
            raise HTTPException(
                status_code=401,
                detail="Phone verification token is invalid or expired. Please verify your phone and retry.",
            ) from None

        verified_phone = decoded_token.get("phone_number")
        if not verified_phone:
            raise HTTPException(
                status_code=401,
                detail="The verified account does not contain a phone number.",
            )
        if not _guest_phone_matches_verified(data.phone, verified_phone):
            logger.warning(
                "Verified phone mismatch during guest checkout for shop_id=%s",
                data.shop_id,
            )
            raise HTTPException(
                status_code=403,
                detail="The checkout phone number does not match the verified phone.",
            )
    else:
        logger.info("Guest checkout has no Firebase phone token: shop_id=%s", data.shop_id)

    idempotency_key = (data.idempotency_key or "").strip() or None
    normalised_customer_name = sanitize_input(data.customer_name, "name")
    request_fingerprint = _online_order_request_fingerprint(
        shop_id=data.shop_id, phone=data.phone, customer_name=normalised_customer_name,
        items=data.items, delivery_address=data.delivery_address or "Store pickup",
        fulfillment_method=data.fulfillment_method, coupon_code=data.coupon_code,
        payment_method=data.payment_method,
    )
    if idempotency_key:
        existing_order = db.query(OnlineOrder).filter(
            OnlineOrder.shop_id == data.shop_id,
            OnlineOrder.idempotency_key == idempotency_key,
        ).first()
        if existing_order:
            existing_customer = db.query(OnlineCustomerAuth).filter(
                OnlineCustomerAuth.id == existing_order.customer_id
            ).first()
            if existing_customer and existing_customer.phone == data.phone:
                if not _online_order_replay_matches(
                    existing_order, request_fingerprint,
                    customer_phone=existing_customer.phone,
                    customer_name=existing_customer.user_name,
                ):
                    raise HTTPException(status_code=409, detail="Idempotency key was already used for a different guest-order payload.")
                profile = db.query(ShopProfile).filter(
                    ShopProfile.shop_id == data.shop_id
                ).first()
                from production_hardening_middleware import _tracking_token
                return {
                    "message": "Guest order already placed.",
                    "order_id": existing_order.id,
                    "shop_name": profile.shop_name if profile else "",
                    "total_amount": float(existing_order.total_amount),
                    "items": json.loads(existing_order.items_json),
                    "status": existing_order.order_status,
                    "payment_method": existing_order.payment_method or "COD",
                    "payment_status": existing_order.payment_status or "COD_DUE",
                    "payment_confirmation_source": existing_order.payment_confirmation_source,
                    "fulfillment_method": existing_order.fulfillment_method or "DELIVERY",
                    "tracking_token": _tracking_token(existing_order.id, data.phone.strip()),
                    "duplicate": True,
                }

    # 2. Validate shop
    try:
        profile = db.query(ShopProfile).filter(
            ShopProfile.shop_id == data.shop_id,
            ShopProfile.is_online_store_enabled == True,
            (ShopProfile.is_active == True) | (ShopProfile.is_active.is_(None)),
        ).first()
        if not profile:
            logger.error(f"Shop not found or Online Shopping disabled: shop_id={data.shop_id}")
            raise HTTPException(
                status_code=404,
                detail="Shop not found or Online Shopping is disabled.",
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error validating shop: {e}")
        raise HTTPException(status_code=500, detail="Error validating shop.")

    # Subscription access must be checked before creating a guest account or changing stock.
    _require_active_online_order_entitlement(db, data.shop_id)

    # Validate payment settings before creating a guest account or changing inventory.
    selected_payment_method = _validate_guest_checkout_payment_method(profile, data.payment_method)

    # 3. Find or create guest customer in OnlineCustomerAuth
    customer = db.query(OnlineCustomerAuth).filter(OnlineCustomerAuth.phone == data.phone).first()
    if not customer:
        import secrets
        customer = OnlineCustomerAuth(
            user_name=normalised_customer_name,
            email=f"guest_{data.phone}@example.com",
            phone=data.phone,
            address=sanitize_input(data.delivery_address, "address"),
            password=hash_password(secrets.token_urlsafe(32)),
            is_active=False  # Mark as guest/inactive
        )
        db.add(customer)
        try:
            db.commit()
            db.refresh(customer)
        except Exception as e:
            db.rollback()
            logging.getLogger(__name__).exception('Failed to register guest customer')
            raise HTTPException(status_code=500, detail="Failed to register guest customer. Please try again.")
        
    customer_id = customer.id

    # 3. Validate items and calculate subtotal
    order_items = []
    inventory_changes = []
    items_subtotal = 0.0

    for item in data.items:
        product = db.query(Product).with_for_update().filter(
            Product.id == item.product_id,
            Product.user_id == data.shop_id,
            Product.is_active == True,
        ).first()
        if not product:
            raise HTTPException(status_code=404, detail=f"Product ID {item.product_id} not found.")
        if product.current_stock < item.quantity:
            raise HTTPException(
                status_code=400,
                detail=f"Insufficient stock for '{product.product_name}'. Available: {product.current_stock}"
            )
        product.current_stock -= item.quantity
        inventory_changes.append({
            "product_id": product.id,
            "quantity": item.quantity,
            "new_stock": float(product.current_stock),
        })
        discount = get_active_discount(db, data.shop_id, product.category)
        price = float(product.unit_price)
        if discount > 0:
            price = round(price * (1.0 - discount / 100.0), 2)
        line_total = price * item.quantity
        items_subtotal += line_total
        order_items.append({
            "product_id": product.id,
            "product_name": product.product_name,
            "quantity": item.quantity,
            "unit_price": price,
            "line_total": line_total,
            "discount_pct": discount,
        })

    if data.fulfillment_method == "DELIVERY" and not (data.delivery_address and data.delivery_address.strip()):
        raise HTTPException(status_code=422, detail="Delivery address is required for delivery orders.")
    delivery_address = sanitize_input(
        data.delivery_address or "Store pickup",
        "address",
    )

    # 4. Create Order (using shared pricing + minimum order + delivery fee logic)
    pricing = _compute_online_order_pricing(
        db=db,
        shop_id=data.shop_id,
        profile=profile,
        items_subtotal=items_subtotal,
        payment_method=selected_payment_method,
        raw_coupon_code=data.coupon_code,
        fulfillment_method=data.fulfillment_method,
    )
    online_setup_fee = pricing["online_setup_fee"]
    min_order = pricing["min_order"]
    delivery_charge = pricing["delivery_charge"]
    discount_amount = pricing["discount_amount"]
    coupon_code = pricing["coupon_code"]
    total_amount = pricing["total_amount"]
    order = OnlineOrder(
        shop_id=data.shop_id,
        customer_id=customer_id,
        total_amount=total_amount,
        payment_method=selected_payment_method,
        fulfillment_method=pricing["fulfillment_method"],
        payment_status="PENDING" if selected_payment_method == "UPI" else "COD_DUE",
        online_setup_fee=online_setup_fee,
        coupon_code=coupon_code,
        discount_amount=discount_amount,
        delivery_address=delivery_address,
        items_json=json.dumps(order_items),
        order_status="PENDING",
        idempotency_key=idempotency_key,
        idempotency_payload_hash=request_fingerprint,
    )
    db.add(order)
    try:
        # Persist the order and its change-feed events atomically. Redis is
        # only the low-latency signal; /api/sync/changes is the recovery path.
        db.flush()
        _record_online_order_stock_movements(db, order, order_items)
        durable_events = [
            append_sync_event(db, {
                "event_id": str(uuid4()),
                "type": "order.created",
                "shop_id": data.shop_id,
                "order_id": order.id,
                "customer_id": customer_id,
                "status": "PENDING",
                "total_amount": float(total_amount),
            }),
            append_sync_event(db, {
                "event_id": str(uuid4()),
                "type": "inventory.changed",
                "shop_id": data.shop_id,
                "reference_type": "ONLINE_ORDER",
                "reference_id": str(order.id),
                "changes": inventory_changes,
            }),
        ]
        db.commit()
        db.refresh(order)
    except IntegrityError as e:
        db.rollback()
        if idempotency_key:
            duplicate_order = db.query(OnlineOrder).filter(
                OnlineOrder.shop_id == data.shop_id,
                OnlineOrder.customer_id == customer_id,
                OnlineOrder.idempotency_key == idempotency_key,
            ).first()
            if duplicate_order:
                duplicate_customer = db.query(OnlineCustomerAuth).filter(
                    OnlineCustomerAuth.id == duplicate_order.customer_id
                ).first()
                if (
                    duplicate_customer is None
                    or duplicate_customer.phone != data.phone
                    or not _online_order_replay_matches(
                        duplicate_order, request_fingerprint,
                        customer_phone=duplicate_customer.phone if duplicate_customer else None,
                        customer_name=duplicate_customer.user_name if duplicate_customer else None,
                    )
                ):
                    raise HTTPException(status_code=409, detail="Idempotency key was already used for a different guest-order payload.")
                from production_hardening_middleware import _tracking_token
                return {
                    "message": "Guest order already placed.",
                    "order_id": duplicate_order.id,
                    "shop_name": profile.shop_name if profile else "",
                    "total_amount": float(duplicate_order.total_amount),
                    "items": json.loads(duplicate_order.items_json),
                    "status": duplicate_order.order_status,
                    "payment_method": duplicate_order.payment_method or "COD",
                    "payment_status": duplicate_order.payment_status or "COD_DUE",
                    "payment_confirmation_source": duplicate_order.payment_confirmation_source,
                    "fulfillment_method": duplicate_order.fulfillment_method or "DELIVERY",
                    "tracking_token": _tracking_token(duplicate_order.id, data.phone.strip()),
                    "duplicate": True,
                }
        logger.warning(
            "Guest order idempotency/constraint conflict shop_id=%s phone=%s: %s",
            data.shop_id, data.phone, e,
        )
        raise HTTPException(
            status_code=409,
            detail="This order may already have been submitted. Refresh your order history before retrying.",
        )
    except Exception as e:
        logger.error("Failed to save guest order for shop_id=%s (%s)", data.shop_id, type(e).__name__)
        db.rollback()
        raise HTTPException(status_code=500, detail="Unable to place your order right now. Please try again later.")
    
    # 5. Send FCM Push Notification to Shop Owner
    try:
        from firebase_admin import messaging
        shop_owner = db.query(User).filter(User.id == data.shop_id).first()
        if shop_owner and shop_owner.fcm_token:
            message = messaging.Message(
                notification=messaging.Notification(
                    title="New Online Order! 🎉",
                    body=f"You received a new order for ₹{total_amount:.2f} from {customer.user_name}.",
                ),
                data={
                    "order_id": str(order.id),
                    "type": "NEW_ORDER"
                },
                token=shop_owner.fcm_token,
            )
            messaging.send(message)
            logger.info(f"FCM notification sent to shop owner {shop_owner.id}")
    except Exception as e:
        logger.error(f"Failed to send FCM notification: {e}")

    for event in durable_events:
        publish_realtime_event(event)

    from production_hardening_middleware import _tracking_token
    return {
        "message": "Guest order placed successfully!",
        "order_id": order.id,
        "shop_name": profile.shop_name,
        "discount_amount": discount_amount,
        "coupon_code": coupon_code,
        "online_setup_fee": online_setup_fee,
        "delivery_fee": delivery_charge,
        "min_order": min_order,
        "total_amount": total_amount,
        "status": "PENDING",
        "payment_method": order.payment_method,
        "payment_status": order.payment_status,
        "payment_confirmation_source": order.payment_confirmation_source,
        "fulfillment_method": order.fulfillment_method or "DELIVERY",
        "tracking_token": _tracking_token(order.id, data.phone.strip()),
    }


@router.get("/my-orders")
def get_my_orders(
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_active_store_customer),
):
    """Customer: View all their orders plus any verified review left for each delivered order."""
    customer_id = current_user["user_id"]
    orders = db.query(OnlineOrder).filter(
        OnlineOrder.customer_id == customer_id
    ).order_by(OnlineOrder.created_at.desc()).all()

    order_ids = [o.id for o in orders]
    reviews_by_order = {}
    return_by_order = {}
    if order_ids:
        review_rows = db.query(ShopReview).filter(ShopReview.order_id.in_(order_ids)).all()
        reviews_by_order = {r.order_id: r for r in review_rows}

        return_rows = (
            db.query(OnlineOrderReturn)
            .filter(OnlineOrderReturn.order_id.in_(order_ids))
            .order_by(OnlineOrderReturn.created_at.desc())
            .all()
        )
        # Keep the most recent return request for each order.
        for return_row in return_rows:
            if return_row.order_id not in return_by_order:
                return_by_order[return_row.order_id] = return_row

    return {
        "orders": [
            {
                "order_id": o.id,
                "shop_id": o.shop_id,
                "shop_name": (
                    db.query(ShopProfile.shop_name)
                    .filter(ShopProfile.shop_id == o.shop_id)
                    .scalar()
                    or f"Shop #{o.shop_id}"
                ),
                "status": o.order_status,
                "payment_method": o.payment_method or "COD",
                "payment_status": o.payment_status or "COD_DUE",
                "payment_confirmation_source": o.payment_confirmation_source,
                "subtotal": round(float(o.total_amount) - float(getattr(o, "online_setup_fee", 0) or 0), 2),
                "online_setup_fee": float(getattr(o, "online_setup_fee", 0) or 0),
                "total_amount": float(o.total_amount),
                "delivery_address": o.delivery_address,
                "fulfillment_method": o.fulfillment_method or "DELIVERY",
                "items": json.loads(o.items_json),
                "created_at": o.created_at,
                "review": (
                    {
                        "rating": review.rating,
                        "comment": review.comment,
                        "created_at": review.created_at,
                    }
                    if (review := reviews_by_order.get(o.id))
                    else None
                ),
                "can_cancel": o.order_status in {"PENDING", "ACCEPTED"},
                "return_request": (
                    {
                        "id": return_req.id,
                        "status": return_req.status,
                        "reason": return_req.reason,
                        "refund_amount": float(return_req.refund_amount or 0),
                        "stock_restored": bool(return_req.stock_restored),
                        "created_at": return_req.created_at,
                        "processed_at": return_req.processed_at,
                    }
                    if (return_req := return_by_order.get(o.id))
                    else None
                ),
            }
            for o in orders
        ]
    }


@router.post("/order/{order_id}/cancel")
def cancel_customer_order(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_active_store_customer),
):
    """Customer cancellation before the order has been dispatched."""
    customer_id = current_user["user_id"]
    order = db.query(OnlineOrder).with_for_update().filter(
        OnlineOrder.id == order_id,
        OnlineOrder.customer_id == customer_id,
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")

    if order.order_status not in {"PENDING", "ACCEPTED"}:
        raise HTTPException(
            status_code=409,
            detail="This order can no longer be cancelled. Only pending or accepted orders can be cancelled.",
        )

    previous_status = order.order_status
    shop_id = order.shop_id
    restored_inventory, cancelled_invoices = _reverse_online_order_financials(
        db, order, shop_id, "Customer cancellation"
    )

    order.order_status = "CANCELLED"
    realtime_events = [{
        "event_id": str(uuid4()),
        "type": "order.status_changed",
        "shop_id": shop_id,
        "order_id": order.id,
        "customer_id": customer_id,
        "previous_status": previous_status,
        "status": "CANCELLED",
        "payment_status": order.payment_status,
        "total_amount": float(order.total_amount),
        "analytics_invalidated": True,
        "authoritative_refresh_required": True,
    }]
    for cancelled_invoice in cancelled_invoices:
        realtime_events.append({
            "event_id": str(uuid4()),
            "type": "invoice.deleted",
            "shop_id": shop_id,
            "invoice_id": cancelled_invoice["id"],
            "invoice_number": cancelled_invoice["invoice_number"],
            "total_amount": cancelled_invoice["total_amount"],
            "source": "ONLINE_ORDER_CANCELLATION",
            "reference_id": f"ONL-{order.id}",
        })
    if restored_inventory:
        realtime_events.append({
            "event_id": str(uuid4()),
            "type": "inventory.changed",
            "shop_id": shop_id,
            "reference_type": "ONLINE_ORDER_CANCELLATION",
            "reference_id": str(order.id),
            "changes": restored_inventory,
        })
    # A device may have cached the provisional invoice/sales total before the
    # cancellation. Send an explicit invalidation event in the same transaction
    # as the reversal so connected and polling clients can converge.
    realtime_events.append(
        _online_order_sales_updated_event(shop_id, order, "CUSTOMER_CANCELLATION")
    )

    try:
        durable_events = [append_sync_event(db, event) for event in realtime_events]
        db.commit()
    except Exception:
        db.rollback()
        raise HTTPException(status_code=500, detail="Unable to cancel order right now.")

    _invalidate_online_order_caches(shop_id, order.id, "CUSTOMER_CANCELLATION")

    for event in durable_events:
        publish_realtime_event(event)

    return {
        "success": True,
        "message": "Order cancelled successfully.",
        "order_id": order.id,
        "status": "CANCELLED",
    }


@router.get("/order/{order_id}/track")
def track_order(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user_dict),
):
    """Track a specific order by ID"""
    order = db.query(OnlineOrder).filter(OnlineOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")

    # Security: only the customer who placed the order or the shop owner can view it
    uid = current_user["user_id"]
    role = current_user.get("role", ROLE_OWNER)
    if role == ROLE_CUSTOMER and order.customer_id != uid:
        raise HTTPException(status_code=403, detail="You do not have access to this order.")
    if role == ROLE_OWNER:
        if order.shop_id != uid:
            raise HTTPException(status_code=403, detail="You do not have access to this order.")
    else:
        # WORKER tokens do not identify an individual worker principal, so they
        # cannot safely authorize access to customer order PII.
        raise HTTPException(status_code=403, detail="You do not have access to this order.")

    STATUS_STEPS = ["PENDING", "ACCEPTED", "DISPATCHED", "DELIVERED"]
    current_step = STATUS_STEPS.index(order.order_status) if order.order_status in STATUS_STEPS else 0

    customer = db.query(OnlineCustomerAuth).filter(
        OnlineCustomerAuth.id == order.customer_id
    ).first()
    shop_name = (
        db.query(ShopProfile.shop_name)
        .filter(ShopProfile.shop_id == order.shop_id)
        .scalar()
        or f"Shop #{order.shop_id}"
    )
    active_otp = None
    if role == ROLE_CUSTOMER:
        active_otp = (
            db.query(OnlineOrderDeliveryOtp)
            .filter(
                OnlineOrderDeliveryOtp.order_id == order.id,
                OnlineOrderDeliveryOtp.customer_id == uid,
                OnlineOrderDeliveryOtp.used == False,
                OnlineOrderDeliveryOtp.otp_expires_at > utc_now_naive(),
            )
            .order_by(OnlineOrderDeliveryOtp.id.desc())
            .first()
        )

    return {
        "order_id": order.id,
        "shop_id": order.shop_id,
        "shop_name": shop_name,
        "status": order.order_status,
        "payment_method": order.payment_method or "COD",
        "payment_status": order.payment_status or "COD_DUE",
        "payment_confirmation_source": order.payment_confirmation_source,
        "payment_reference": order.payment_reference,
        "progress_step": current_step + 1,
        "total_steps": len(STATUS_STEPS),
        "total_amount": float(order.total_amount),
        "delivery_address": order.delivery_address,
        "fulfillment_method": order.fulfillment_method or "DELIVERY",
        "items": json.loads(order.items_json),
        "customer_name": customer.user_name if customer else "Customer",
        "customer_phone": customer.phone if customer else "",
        "created_at": order.created_at,
        "delivery_otp": _decrypt_delivery_otp(active_otp.otp_ciphertext) if active_otp else None,
    }


# =====================
# OWNER ORDER MANAGEMENT
# =====================
@router.get("/order/{order_id}/guest-track")
def guest_track_order(
    order_id: int,
    phone: str = Query(..., min_length=10, description="Phone number used at checkout"),
    guest_tracking_token: str = Header(default="", alias="X-Guest-Tracking-Token"),
    db: Session = Depends(get_db),
    _rl: None = Depends(check_rate_limit),
):
    """Track an order without login, verified by the phone number used at checkout.

    Guest checkout never issues an auth token, so the authenticated
    /order/{id}/track endpoint is unreachable for guest customers. This
    endpoint lets a guest confirm their identity with the phone number
    they placed the order with instead.
    """
    order = db.query(OnlineOrder).filter(OnlineOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")

    customer = db.query(OnlineCustomerAuth).filter(OnlineCustomerAuth.id == order.customer_id).first()
    if not customer or customer.phone != phone.strip():
        raise HTTPException(status_code=403, detail="Phone number does not match this order.")

    # Verify at the endpoint itself as well as in middleware, so alternate
    # ASGI entrypoints cannot accidentally bypass guest tracking protection.
    from production_hardening_middleware import _tracking_token
    expected_token = _tracking_token(order_id, phone)
    if not guest_tracking_token or not hmac.compare_digest(guest_tracking_token, expected_token):
        raise HTTPException(status_code=403, detail="Valid guest tracking credentials are required.")

    STATUS_STEPS = ["PENDING", "ACCEPTED", "DISPATCHED", "DELIVERED"]
    current_step = STATUS_STEPS.index(order.order_status) if order.order_status in STATUS_STEPS else 0

    active_otp = (
        db.query(OnlineOrderDeliveryOtp)
        .filter(
            OnlineOrderDeliveryOtp.order_id == order.id,
            OnlineOrderDeliveryOtp.used == False,
            OnlineOrderDeliveryOtp.otp_expires_at > utc_now_naive(),
        )
        .order_by(OnlineOrderDeliveryOtp.id.desc())
        .first()
    )
    return {
        "order_id": order.id,
        "status": order.order_status,
        "progress_step": current_step + 1,
        "total_steps": len(STATUS_STEPS),
        "total_amount": float(order.total_amount),
        "delivery_address": order.delivery_address,
        "fulfillment_method": order.fulfillment_method or "DELIVERY",
        "items": json.loads(order.items_json),
        "created_at": order.created_at,
        "delivery_otp": _decrypt_delivery_otp(active_otp.otp_ciphertext) if active_otp else None,
    }


@router.post("/order/{order_id}/rating")
def rate_completed_order(
    order_id: int,
    data: OrderRating,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_active_store_customer),
):
    customer_id = current_user["user_id"]
    order = db.query(OnlineOrder).filter(
        OnlineOrder.id == order_id,
        OnlineOrder.customer_id == customer_id,
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")
    if order.order_status != "DELIVERED":
        raise HTTPException(status_code=409, detail="You can rate an order only after delivery.")

    existing = db.query(ShopReview).filter(ShopReview.order_id == order.id).first()
    if existing:
        raise HTTPException(status_code=409, detail="This order has already been rated.")

    review = ShopReview(
        order_id=order.id,
        shop_id=order.shop_id,
        customer_id=customer_id,
        rating=data.rating,
        comment=sanitize_input(data.comment or "", "comment") or None,
    )
    db.add(review)

    shop = db.query(ShopProfile).filter(ShopProfile.shop_id == order.shop_id).with_for_update().first()
    if not shop:
        raise HTTPException(status_code=404, detail="Shop profile not found.")
    current_count = int(getattr(shop, "rating_count", 0) or 0)
    current_score = float(getattr(shop, "rating_score", 0.0) or 0.0)
    shop.rating_score = round(((current_score * current_count) + data.rating) / (current_count + 1), 2)
    shop.rating_count = current_count + 1

    try:
        db.commit()
    except Exception:
        db.rollback()
        raise HTTPException(status_code=500, detail="Unable to save your rating right now.")

    return {
        "success": True,
        "shop_id": order.shop_id,
        "rating": shop.rating_score,
        "rating_count": shop.rating_count,
    }


@router.get("/owner/reviews")
def get_owner_reviews(
    skip: int = 0,
    limit: int = Query(100, le=500),
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    shop_id = current_user["user_id"]
    rows = (
        db.query(ShopReview, OnlineCustomerAuth, OnlineOrder)
        .join(OnlineCustomerAuth, OnlineCustomerAuth.id == ShopReview.customer_id)
        .join(OnlineOrder, OnlineOrder.id == ShopReview.order_id)
        .filter(ShopReview.shop_id == shop_id)
        .order_by(ShopReview.created_at.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )
    return {
        "reviews": [
            {
                "id": review.id,
                "order_id": review.order_id,
                "customer_id": review.customer_id,
                "customer_name": customer.user_name,
                "rating": review.rating,
                "comment": review.comment,
                "created_at": review.created_at,
                "items": json.loads(order.items_json or "[]"),
            }
            for review, customer, order in rows
        ],
        "total": len(rows),
    }


@router.get("/shops/{shop_id}/reviews")
def get_shop_reviews(
    shop_id: int,
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    rows = (
        db.query(ShopReview, OnlineCustomerAuth)
        .join(OnlineCustomerAuth, OnlineCustomerAuth.id == ShopReview.customer_id)
        .filter(ShopReview.shop_id == shop_id)
        .order_by(ShopReview.created_at.desc())
        .limit(limit)
        .all()
    )
    return {
        "reviews": [
            {
                "id": review.id,
                "order_id": review.order_id,
                "customer_name": "Verified customer",
                "rating": review.rating,
                "comment": review.comment,
                "created_at": review.created_at,
            }
            for review, customer in rows
        ]
    }


@router.post("/owner/orders/match-notification-payment")
def match_online_order_payment_from_notification(
    data: PaymentNotificationMatch,
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
    _rate_limit: None = Depends(check_rate_limit),
):
    """Match a trusted owner-device payment notification to a pending UPI order.

    This uses SMS/payment-app notification detection, not a gateway webhook.
    A low-confidence or ambiguous notification is never marked as paid.
    """
    shop_id = int(current_user["user_id"])

    # Serialize payment matching for this shop. The order row locks below protect
    # a selected order; this owner-row lock also prevents the same UPI reference
    # from being applied concurrently to two different orders in the same shop.
    locked_owner = (
        db.query(User.id)
        .filter(User.id == shop_id)
        .with_for_update()
        .first()
    )
    if locked_owner is None:
        raise HTTPException(status_code=404, detail="Shop owner account not found.")

    reference = data.payment_reference.strip()
    if (
        data.decision.strip().upper() != "CONFIRMED"
        or data.confidence_score < 0.70
        or not reference
    ):
        return {
            "matched": False,
            "requires_manual_review": True,
            "reason": "A high-confidence confirmed notification with a transaction reference is required.",
        }

    detection_key = hashlib.sha256(data.idempotency_key.strip().encode()).hexdigest()
    existing_order = db.query(OnlineOrder).filter(
        OnlineOrder.shop_id == shop_id,
        OnlineOrder.payment_detection_key == detection_key,
    ).first()
    if existing_order:
        return {
            "matched": existing_order.payment_status == "PAID",
            "duplicate": True,
            "order_id": existing_order.id,
            "payment_status": existing_order.payment_status,
            "payment_confirmation_source": existing_order.payment_confirmation_source,
        }

    amount = round(float(data.amount), 2)
    invoice_number = (data.invoice_number or "").strip()
    linked_invoice = None
    order = None

    # If the payment detector already identified an invoice, that exact invoice
    # is authoritative. Never redirect its payment to a different order that
    # happens to have the same amount.
    if invoice_number:
        linked_invoice = db.query(Invoice).filter(
            Invoice.user_id == shop_id,
            Invoice.invoice_number == invoice_number,
            Invoice.status != "CANCELLED",
        ).first()
        if (
            linked_invoice is None
            or linked_invoice.source != "ONLINE_ORDER"
        ):
            return {
                "matched": False,
                "requires_manual_review": True,
                "reason": "The matched invoice is not an online-order invoice; invoice payment sync owns this transaction.",
            }

        order_match = re.search(r"Online Order #(\d+)", linked_invoice.notes or "")
        if not order_match:
            return {
                "matched": False,
                "requires_manual_review": True,
                "reason": "The online-order invoice has no resolvable order reference.",
            }
        order = db.query(OnlineOrder).with_for_update().filter(
            OnlineOrder.id == int(order_match.group(1)),
            OnlineOrder.shop_id == shop_id,
            OnlineOrder.payment_method == "UPI",
            OnlineOrder.order_status.notin_(["CANCELLED", "REJECTED", "RETURNED"]),
        ).first()
        if order is None:
            return {
                "matched": False,
                "requires_manual_review": True,
                "reason": "The invoice's online order is unavailable or not eligible for payment matching.",
            }
        linked_invoice = db.query(Invoice).filter(
            Invoice.user_id == shop_id,
            Invoice.invoice_number == invoice_number,
            Invoice.status != "CANCELLED",
            Invoice.source == "ONLINE_ORDER",
        ).with_for_update().first()
        if linked_invoice is None:
            return {
                "matched": False,
                "requires_manual_review": True,
                "reason": "The online-order invoice is no longer available for payment matching.",
            }
        if abs(float(order.total_amount or 0) - amount) > 0.01:
            return {
                "matched": False,
                "requires_manual_review": True,
                "reason": "Notification amount does not match the linked online order.",
            }
    else:
        candidates = (
            db.query(OnlineOrder)
            .filter(
                OnlineOrder.shop_id == shop_id,
                OnlineOrder.payment_method == "UPI",
                OnlineOrder.payment_status != "PAID",
                OnlineOrder.order_status.notin_(["CANCELLED", "REJECTED", "RETURNED"]),
                func.abs(OnlineOrder.total_amount - amount) <= 0.01,
            )
            .with_for_update()
            .limit(3)
            .all()
        )
        if len(candidates) != 1:
            return {
                "matched": False,
                "requires_manual_review": True,
                "reason": "No unique pending UPI order matches this payment amount.",
                "candidate_count": len(candidates),
            }
        order = candidates[0]
        linked_invoice = db.query(Invoice).filter(
            Invoice.user_id == shop_id,
            Invoice.source == "ONLINE_ORDER",
            Invoice.notes.like(f"%Online Order #{order.id}%"),
            Invoice.status != "CANCELLED",
        ).with_for_update().first()

    if order.payment_status == "PAID":
        return {
            "matched": True,
            "duplicate": True,
            "order_id": order.id,
            "payment_status": "PAID",
        }

    # A transaction reference may settle at most one order per shop. Reject a
    # reused reference for a different order, even if the amounts happen to
    # match. The owner-row lock above makes this check serializable per shop.
    reused_reference_order = db.query(OnlineOrder.id).filter(
        OnlineOrder.shop_id == shop_id,
        OnlineOrder.payment_reference == reference,
        OnlineOrder.payment_status == "PAID",
        OnlineOrder.id != order.id,
    ).first()
    if reused_reference_order is not None:
        return {
            "matched": False,
            "requires_manual_review": True,
            "reason": "This transaction reference was already recorded on another order.",
        }

    order.payment_status = "PAID"
    order.payment_confirmation_source = "OWNER_DEVICE_NOTIFICATION_MATCH"
    order.payment_reference = reference
    order.payment_detection_key = detection_key
    order.payment_confirmed_at = utc_now_naive()

    order_payment_event = append_sync_event(db, {
        "event_id": str(uuid4()),
        "type": "order.payment_confirmed",
        "shop_id": shop_id,
        "order_id": order.id,
        "customer_id": order.customer_id,
        "amount": amount,
        "payment_method": "UPI",
        "payment_status": "PAID",
        "payment_confirmation_source": order.payment_confirmation_source,
        "payment_reference": order.payment_reference,
        "source": data.source,
    })

    # When invoice_number was provided, PaymentProcessingManager is already
    # responsible for the invoice write. Update only order state here to avoid
    # counting the same notification twice. Without a matched invoice, this
    # endpoint owns the invoice write if an accepted-order invoice exists.
    invoice_payment_delegated = bool(invoice_number)
    if linked_invoice is not None and not invoice_payment_delegated:
        outstanding = max(
            0.0,
            float(linked_invoice.total_amount or 0) - float(linked_invoice.paid_amount or 0),
        )
        if outstanding > 0.01:
            from invoices_billing import PaymentWriteRequest, _apply_payment_write
            payment_key = hashlib.sha256(
                f"online-order:{shop_id}:{order.id}:{detection_key}".encode()
            ).hexdigest()
            _apply_payment_write(
                data=PaymentWriteRequest(
                    invoice_number=linked_invoice.invoice_number,
                    amount=outstanding,
                    payment_method="ONLINE",
                    reference_id=reference,
                    idempotency_key=payment_key,
                    payer_name=data.payer_name,
                    source="PAYMENT_NOTIFICATION",
                    timestamp=data.timestamp,
                    notes=f"UPI notification matched to online order #{order.id}",
                ),
                db=db,
                shop_id=shop_id,
                mode="delta",
            )
        else:
            db.commit()
    else:
        # Paid before owner acceptance, or invoice-write will be handled by the
        # existing notification-to-invoice sync path.
        db.commit()

    publish_realtime_event(order_payment_event)
    return {
        "matched": True,
        "duplicate": False,
        "order_id": order.id,
        "payment_status": order.payment_status,
        "payment_confirmation_source": order.payment_confirmation_source,
        "payment_reference": order.payment_reference,
        "invoice_number": linked_invoice.invoice_number if linked_invoice else None,
        "invoice_payment_delegated_to_invoice_sync": invoice_payment_delegated,
    }


@router.get("/owner/orders/analytics")
def get_owner_order_analytics(
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    """Return shop-scoped order analytics with one aggregate SQL round trip.

    Keep unpaginated dashboard totals accurate while avoiding repeated COUNT/SUM
    queries. The previous implementation issued nine serial aggregate queries,
    each paying database network latency separately.
    """
    shop_id = int(current_user["user_id"])
    normalized_status = func.upper(
        func.coalesce(cast(OnlineOrder.order_status, String), "")
    )
    normalized_payment_status = func.upper(
        func.coalesce(OnlineOrder.payment_status, "")
    )

    # Store timestamps are UTC-naive. Use India-local calendar boundaries and
    # convert them to UTC-naive for the database comparisons.
    local_now = datetime.now(ZoneInfo("Asia/Kolkata"))
    local_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    local_end = local_start + timedelta(days=1)
    utc_start = local_start.astimezone(timezone.utc).replace(tzinfo=None)
    utc_end = local_end.astimezone(timezone.utc).replace(tzinfo=None)

    excluded_statuses = ("REJECTED", "CANCELLED", "RETURNED")
    eligible_status = normalized_status.notin_(excluded_statuses)
    today_eligible = and_(
        eligible_status,
        OnlineOrder.created_at >= utc_start,
        OnlineOrder.created_at < utc_end,
    )
    paid_status = normalized_payment_status == "PAID"

    def count_if(condition):
        return func.coalesce(func.sum(case((condition, 1), else_=0)), 0)

    # Conditional aggregation returns every dashboard metric in one SQL query.
    metrics = (
        db.query(
            func.count(OnlineOrder.id).label("total_count"),
            count_if(normalized_status == "PENDING").label("pending_count"),
            count_if(normalized_status == "REJECTED").label("rejected_count"),
            count_if(
                normalized_status.in_(("CANCELLED", "RETURNED"))
            ).label("cancelled_count"),
            count_if(paid_status).label("total_paid_count"),
            count_if(today_eligible).label("today_count"),
            count_if(and_(today_eligible, paid_status)).label("today_paid_count"),
            func.coalesce(
                func.sum(case((eligible_status, OnlineOrder.total_amount), else_=0)),
                0,
            ).label("total_revenue"),
            func.coalesce(
                func.sum(case((today_eligible, OnlineOrder.total_amount), else_=0)),
                0,
            ).label("today_revenue"),
        )
        .filter(OnlineOrder.shop_id == shop_id)
        .one()
    )

    today_paid_count = int(metrics.today_paid_count or 0)
    return {
        "pending": int(metrics.pending_count or 0),
        "todayCount": int(metrics.today_count or 0),
        "todayRevenue": round(float(metrics.today_revenue or 0), 2),
        "paidCount": today_paid_count,
        "todayPaidCount": today_paid_count,
        "totalCount": int(metrics.total_count or 0),
        "totalRevenue": round(float(metrics.total_revenue or 0), 2),
        "totalPaidCount": int(metrics.total_paid_count or 0),
        "rejectedCount": int(metrics.rejected_count or 0),
        "cancelledCount": int(metrics.cancelled_count or 0),
        "available": True,
    }


@router.get("/owner/orders")
def get_incoming_orders(
    status: Optional[str] = None,
    search: Optional[str] = Query(None, min_length=1, max_length=120),
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=200),
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    """Owner: View and search this shop's online order history.

    Search matches customer name or phone (case-insensitive/partial); a numeric
    search also matches an exact order ID. The total is counted before paging,
    so the UI can distinguish the number of matches from the returned page.
    """
    shop_id = int(current_user["user_id"])
    # Join the customer row to avoid N+1 queries while making customer history searchable.
    q = (
        db.query(OnlineOrder, OnlineCustomerAuth)
        .outerjoin(
            OnlineCustomerAuth,
            OnlineCustomerAuth.id == OnlineOrder.customer_id,
        )
        .filter(OnlineOrder.shop_id == shop_id)
    )
    if status:
        q = q.filter(OnlineOrder.order_status == status.upper())

    clean_search = (search or "").strip()
    if clean_search:
        pattern = f"%{clean_search}%"
        search_filters = [
            OnlineCustomerAuth.user_name.ilike(pattern),
            OnlineCustomerAuth.phone.ilike(pattern),
        ]
        # Also allow an exact numeric order ID, handy when searching from a receipt.
        if clean_search.isdigit():
            try:
                search_filters.append(OnlineOrder.id == int(clean_search))
            except (ValueError, OverflowError):
                pass
        q = q.filter(or_(*search_filters))

    total_matches = int(q.with_entities(func.count(OnlineOrder.id)).scalar() or 0)
    rows = (
        q.order_by(OnlineOrder.created_at.desc())
        .offset(skip)
        .limit(max(1, min(limit, 200)))
        .all()
    )

    result = [
        {
            "order_id": order.id,
            "customer_id": order.customer_id,
            "customer_name": customer.user_name if customer else "Guest",
            "customer_phone": customer.phone if customer else "",
            "status": order.order_status,
            "payment_method": order.payment_method or "COD",
            "payment_status": order.payment_status or "COD_DUE",
            "payment_confirmation_source": order.payment_confirmation_source,
            "payment_reference": order.payment_reference,
            "fulfillment_method": order.fulfillment_method or "DELIVERY",
            "total_amount": float(order.total_amount or 0),
            "delivery_address": order.delivery_address,
            "items": json.loads(order.items_json or "[]"),
            "created_at": str(order.created_at),
        }
        for order, customer in rows
    ]

    return {
        "orders": result,
        "total": total_matches,
        "returned": len(result),
        "skip": skip,
        "limit": limit,
        "search": clean_search or None,
    }



@router.post("/owner/orders/{order_id}/delivery-otp")
def request_order_delivery_otp(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    """Send a backend-generated OTP to the customer's registered email before delivery."""
    shop_id = current_user["user_id"]
    order = db.query(OnlineOrder).filter(
        OnlineOrder.id == order_id,
        OnlineOrder.shop_id == shop_id,
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")

    if order.order_status != "DISPATCHED":
        raise HTTPException(
            status_code=409,
            detail="Customer delivery OTP can only be requested for a dispatched order.",
        )

    customer = db.query(OnlineCustomerAuth).filter(
        OnlineCustomerAuth.id == order.customer_id,
    ).first()
    if not customer:
        raise HTTPException(
            status_code=404,
            detail="Customer account record for this order could not be found.",
        )

    customer_email = (customer.email or "").strip().lower()
    is_placeholder_email = (
        not customer_email
        or customer_email.endswith("@example.com")
        or customer_email.startswith("guest_")
    )

    now = utc_now_naive()
    latest = db.query(OnlineOrderDeliveryOtp).filter(
        OnlineOrderDeliveryOtp.order_id == order.id,
        OnlineOrderDeliveryOtp.customer_id == customer.id,
        OnlineOrderDeliveryOtp.used == False,
    ).order_by(OnlineOrderDeliveryOtp.id.desc()).first()
    if latest and latest.created_at and now - latest.created_at < timedelta(seconds=60):
        remaining = 60 - int((now - latest.created_at).total_seconds())
        raise HTTPException(
            status_code=429,
            detail=f"Please wait {max(1, remaining)} seconds before requesting another delivery OTP.",
        )

    # Invalidate every older challenge for this order before issuing a new one.
    db.query(OnlineOrderDeliveryOtp).filter(
        OnlineOrderDeliveryOtp.order_id == order.id,
        OnlineOrderDeliveryOtp.customer_id == customer.id,
        OnlineOrderDeliveryOtp.used == False,
    ).update({"used": True}, synchronize_session=False)

    otp = f"{secrets.randbelow(900000) + 100000:06d}"
    challenge = OnlineOrderDeliveryOtp(
        order_id=order.id,
        customer_id=customer.id,
        otp_hash=_delivery_otp_hash(otp),
        otp_ciphertext=_encrypt_delivery_otp(otp),
        otp_expires_at=now + timedelta(minutes=10),
        otp_attempts=0,
        used=False,
        created_at=now,
    )
    db.add(challenge)

    if is_placeholder_email:
        db.commit()
        return {
            "success": True,
            "delivery_channel": "order_tracking",
            "message": "Delivery OTP generated. Customer can view it on their order tracking screen.",
            "expires_in": 600,
        }

    if not EmailNotificationService:
        db.commit()
        return {
            "success": True,
            "delivery_channel": "order_tracking",
            "message": "Delivery OTP generated and available on the customer's order tracking screen.",
            "expires_in": 600,
        }

    subject, body, html_body = EmailNotificationService.send_otp_template(
        otp,
        f"Order #{order.id} Delivery Verification",
        name=getattr(customer, "user_name", None) or "there",
        email=customer_email,
        expiry_minutes=10,
    )

    try:
        sent = EmailNotificationService.send_email(
            recipient_email=customer_email,
            subject=subject,
            body=body,
            html_body=html_body,
        )
        if not sent:
            db.commit()
            return {
                "success": True,
                "delivery_channel": "order_tracking",
                "message": "Email delivery unavailable; delivery OTP is available on the customer's order tracking screen.",
                "expires_in": 600,
            }

        db.commit()
        return {
            "success": True,
            "delivery_channel": "email_and_tracking",
            "message": "Delivery OTP sent to the customer's registered email.",
            "email": _mask_delivery_email(customer_email),
            "expires_in": 600,
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        logger.exception(
            "Customer delivery OTP request failed for order_id=%s: %s",
            order.id,
            e,
        )
        raise HTTPException(
            status_code=503,
            detail="Customer delivery OTP email could not be delivered. Please try again.",
        )


def _mask_delivery_email(email: str) -> str:
    normalized = email.strip().lower()
    local, sep, domain = normalized.partition("@")
    if not sep or not local or not domain:
        return "***"
    if len(local) <= 2:
        masked_local = local[0] + "***"
    else:
        masked_local = local[0] + "***" + local[-1]
    return f"{masked_local}@{domain}"


@router.post("/owner/orders/{order_id}/action")
def update_order_status(
    order_id: int,
    action: str = Query(..., description="ACCEPT, DISPATCH, DELIVER, REJECT"),
    data: Optional[OwnerOrderAction] = None,
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    """Owner: Accept, Dispatch, Deliver, or Reject an order"""
    shop_id = current_user["user_id"]
    order = db.query(OnlineOrder).with_for_update().filter(
        OnlineOrder.id == order_id,
        OnlineOrder.shop_id == shop_id,
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")

    ACTION_MAP = {
        "ACCEPT": "ACCEPTED",
        "DISPATCH": "DISPATCHED",
        "DELIVER": "DELIVERED",
        "REJECT": "REJECTED",
    }
    new_status = ACTION_MAP.get(action.upper())
    if not new_status:
        raise HTTPException(status_code=400, detail=f"Invalid action. Choose from: {list(ACTION_MAP.keys())}")

    previous_status = order.order_status
    restored_inventory = []
    linked_invoice = None
    deleted_invoice_snapshots = []
    pending_payment_events = []

    current_status = str(
        getattr(order.order_status, "value", order.order_status)
    ).upper()
    allowed_previous_statuses = {
        "ACCEPTED": {"PENDING"},
        "DISPATCHED": {"ACCEPTED"},
        "DELIVERED": {"DISPATCHED"},
        "REJECTED": {"PENDING", "ACCEPTED"},
    }
    if current_status in {"DELIVERED", "REJECTED", "CANCELLED", "RETURNED"}:
        raise HTTPException(status_code=409, detail="Order is already finalized or cancelled.")
    if current_status not in allowed_previous_statuses[new_status]:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot change an order from {current_status} to {new_status}.",
        )

    # 🟢 On ACCEPT: record sales immediately in dashboard 🟢──────────────────
    if new_status == "ACCEPTED":
        items = json.loads(order.items_json)
        customer = db.query(OnlineCustomerAuth).filter(OnlineCustomerAuth.id == order.customer_id).first()
        customer_name = customer.user_name if customer else "Online Customer"
        customer_phone = customer.phone if customer else ""

        # Acceptance reserves the order and creates a pending invoice, but is
        # not a completed sale. Sales rows and the SALE journal entry are only
        # created at DELIVERED, so cancelled orders never inflate sales totals.

        # Create Invoice (ACCEPTED = order accepted, payment may still be pending)
        invoice_num = f"ONL-{order.id}-{int(datetime.now().timestamp())}"
        order_already_paid = (order.payment_status or "").upper() == "PAID"
        invoice = Invoice(
            user_id=shop_id,
            customer_name=customer_name,
            customer_phone=customer_phone,
            invoice_number=invoice_num,
            invoice_date=date.today(),
            due_date=date.today(),
            subtotal=float(order.total_amount),
            tax=0,
            total_amount=float(order.total_amount),
            paid_amount=float(order.total_amount) if order_already_paid else 0,
            status="PAID" if order_already_paid else "SENT",
            payment_status="PAID" if order_already_paid else "UNPAID",
            payment_method=(
                "ONLINE" if (order.payment_method or "COD").upper() in {"UPI", "ONLINE"}
                else "CASH"
            ),
            source="ONLINE_ORDER",
            notes=f"Online Order #{order.id} | Delivery: {order.delivery_address}"
        )
        db.add(invoice)
        db.flush()
        linked_invoice = invoice

        # 3. Create InvoiceLineItems
        for item in items:
            db_line = InvoiceLineItem(
                invoice_id=invoice.id,
                product_id=item.get("product_id"),
                description=item.get("product_name", "Item"),
                quantity=item.get("quantity", 1),
                unit_price=item.get("unit_price", 0),
                line_total=item.get("line_total", 0),
            )
            db.add(db_line)

        if order_already_paid:
            payment_key = hashlib.sha256(
                f"online-order:{shop_id}:{order.id}:{order.payment_detection_key or order.payment_reference}".encode()
            ).hexdigest()
            existing_payment = db.query(Payment).filter(
                Payment.invoice_id == invoice.id,
                Payment.idempotency_key == payment_key,
            ).first()
            if existing_payment is None:
                payment_date = order.payment_confirmed_at or utc_now_naive()
                db.add(Payment(
                    invoice_id=invoice.id,
                    payment_method=PaymentMethod.ONLINE,
                    amount=float(order.total_amount),
                    payment_date=payment_date,
                    reference_number=order.payment_reference,
                    notes="Online order payment matched from owner-device notification",
                    idempotency_key=payment_key,
                ))
                db.add(UniversalTransaction(
                    shop_id=shop_id,
                    tx_type="INCOME",
                    category="PAYMENT",
                    amount=float(order.total_amount),
                    reference_id=invoice.invoice_number,
                    description=f"Payment received for online order #{order.id}",
                    tx_date=payment_date,
                ))

    # Delivery OTP proves hand-off, not payment. A UPI order must have a
    # separately confirmed payment before it can be marked delivered.
    if new_status == "DELIVERED":
        payment_method = str(
            getattr(order.payment_method, "value", order.payment_method) or ""
        ).upper()
        payment_status = str(
            getattr(order.payment_status, "value", order.payment_status) or ""
        ).upper()
        if payment_method in {"UPI", "ONLINE"} and payment_status != "PAID":
            raise HTTPException(
                status_code=409,
                detail="UPI payment must be confirmed before delivering this order.",
            )

        customer_otp = (data.customer_otp if data else None)
        if not customer_otp:
            raise HTTPException(
                status_code=400,
                detail="Customer delivery OTP is required before marking this order delivered.",
            )

        challenge = db.query(OnlineOrderDeliveryOtp).filter(
            OnlineOrderDeliveryOtp.order_id == order.id,
            OnlineOrderDeliveryOtp.customer_id == order.customer_id,
            OnlineOrderDeliveryOtp.used == False,
            OnlineOrderDeliveryOtp.otp_expires_at > utc_now_naive(),
        ).order_by(OnlineOrderDeliveryOtp.id.desc()).with_for_update().first()

        if not challenge:
            raise HTTPException(
                status_code=400,
                detail="No valid customer delivery OTP was found. Send a new OTP and try again.",
            )

        if challenge.otp_attempts >= 5:
            challenge.used = True
            db.commit()
            raise HTTPException(
                status_code=429,
                detail="Too many incorrect OTP attempts. Send a new delivery OTP.",
            )

        expected_hash = _delivery_otp_hash(customer_otp)
        # Accept old SHA-256 challenges only until they expire; all newly
        # issued challenges use a keyed HMAC to prevent offline brute forcing.
        legacy_hash = hashlib.sha256(customer_otp.strip().encode("utf-8")).hexdigest()
        if challenge.otp_hash not in {expected_hash, legacy_hash}:
            challenge.otp_attempts += 1
            attempts_left = max(0, 5 - challenge.otp_attempts)
            if challenge.otp_attempts >= 5:
                challenge.used = True
            db.commit()
            raise HTTPException(
                status_code=400,
                detail=(
                    "Invalid customer delivery OTP."
                    if attempts_left == 0
                    else f"Invalid customer delivery OTP. {attempts_left} attempt(s) remaining."
                ),
            )

        # Consume the challenge in the same transaction as the delivery update.
        challenge.used = True
        challenge.verified_at = utc_now_naive()

        # Delivery OTP verifies fulfilment, not a UPI transfer. COD is
        # settled at hand-off; UPI is settled by the notification matcher.
        linked_invoice = db.query(Invoice).filter(
            Invoice.source == "ONLINE_ORDER",
            Invoice.notes.like(f"%Online Order #{order.id}%"),
            Invoice.user_id == shop_id,
        ).first()
        if (order.payment_method or "COD").upper() == "COD":
            order.payment_status = "PAID"
            order.payment_confirmed_at = utc_now_naive()
            
    # Delivery is the accounting settlement point for online orders.
    # Reconcile the canonical sale/invoice records here as well as at ACCEPT so
    # an order can never become DELIVERED without appearing in Sales/Dashboard.
    if new_status == "DELIVERED":
        items = json.loads(order.items_json)
        customer = db.query(OnlineCustomerAuth).filter(
            OnlineCustomerAuth.id == order.customer_id
        ).first()
        customer_name = customer.user_name if customer else "Online Customer"
        customer_phone = customer.phone if customer else ""
        delivery_date = date.today()

        # 1) Ensure exactly one legacy sales row exists for every delivered
        # online-order item. Existing ACCEPT-created rows are reused and their
        # business date is moved to the actual delivery date.
        for item in items:
            product_name = item.get("product_name", "Online Item")
            existing_sale = db.query(sales).filter(
                sales.shopkeeper_id == shop_id,
                sales.reference_order_id == order.id,
                sales.product_name == product_name,
            ).first()
            if existing_sale:
                existing_sale.sale_date = delivery_date
                existing_sale.price = item.get("unit_price", 0)
                existing_sale.quantity = item.get("quantity", 1)
                existing_sale.total = item.get("line_total", 0)
            else:
                db.add(sales(
                    shopkeeper_id=shop_id,
                    product_name=product_name,
                    price=item.get("unit_price", 0),
                    quantity=item.get("quantity", 1),
                    total=item.get("line_total", 0),
                    sale_date=delivery_date,
                    reference_order_id=order.id,
                ))

        # 2) Ensure the online order has a canonical invoice. This repairs
        # orders accepted by older deployments where invoice creation failed
        # or was skipped.
        if linked_invoice is None:
            linked_invoice = db.query(Invoice).filter(
                Invoice.user_id == shop_id,
                Invoice.source == "ONLINE_ORDER",
                Invoice.notes.like(f"%Online Order #{order.id}%"),
            ).first()

        if linked_invoice is None:
            invoice_num = f"ONL-{order.id}"
            linked_invoice = db.query(Invoice).filter(
                Invoice.user_id == shop_id,
                Invoice.invoice_number == invoice_num,
            ).first()
            if linked_invoice is None:
                linked_invoice = Invoice(
                    user_id=shop_id,
                    customer_name=customer_name,
                    customer_phone=customer_phone,
                    invoice_number=invoice_num,
                    invoice_date=delivery_date,
                    due_date=delivery_date,
                    subtotal=float(order.total_amount),
                    tax=0,
                    total_amount=float(order.total_amount),
                    paid_amount=0,
                    status="SENT",
                    payment_status="UNPAID",
                    payment_method=(
                        "ONLINE" if (order.payment_method or "COD").upper() in {"UPI", "ONLINE"}
                        else "CASH"
                    ),
                    source="ONLINE_ORDER",
                    notes=f"Online Order #{order.id} | Delivery: {order.delivery_address}",
                )
                db.add(linked_invoice)
                db.flush()

                for item in items:
                    db.add(InvoiceLineItem(
                        invoice_id=linked_invoice.id,
                        product_id=item.get("product_id"),
                        description=item.get("product_name", "Item"),
                        quantity=item.get("quantity", 1),
                        unit_price=item.get("unit_price", 0),
                        line_total=item.get("line_total", 0),
                    ))

        # Keep legacy invoices visible in the correct payment tab. Invoice.payment_method
        # is a display/filter value, while OnlineOrder.payment_method is the order choice.
        if not linked_invoice.payment_method:
            linked_invoice.payment_method = (
                "ONLINE" if (order.payment_method or "COD").upper() in {"UPI", "ONLINE"}
                else "CASH"
            )

        # 3) Delivery closes fulfilment, but payment is written through the
        # canonical invoice payment service. A delivery OTP is not a UPI receipt.
        linked_invoice.invoice_date = delivery_date
        if (
            (order.payment_method or "COD").upper() == "COD"
            and (order.payment_status or "").upper() == "PAID"
        ):
            outstanding = round(
                max(
                    0.0,
                    float(linked_invoice.total_amount or 0)
                    - float(linked_invoice.paid_amount or 0),
                ),
                2,
            )
            if outstanding > 0.01:
                from invoices_billing import PaymentWriteRequest, _apply_payment_write

                cod_payment_key = hashlib.sha256(
                    f"online-order-cod-delivered:{shop_id}:{order.id}".encode("utf-8")
                ).hexdigest()
                try:
                    payment_result = _apply_payment_write(
                        data=PaymentWriteRequest(
                            invoice_number=linked_invoice.invoice_number,
                            amount=outstanding,
                            payment_method="CASH",
                            reference_id=f"ONL-{order.id}-COD",
                            idempotency_key=cod_payment_key,
                            source="ONLINE_ORDER_COD_DELIVERY",
                            timestamp=(order.payment_confirmed_at or utc_now_naive()).isoformat(),
                            notes=f"Cash collected at delivery for online order #{order.id}",
                        ),
                        db=db,
                        shop_id=shop_id,
                        mode="delta",
                        commit_transaction=False,
                    )
                    pending_payment_events.extend(payment_result.get("events", []))
                except Exception as payment_error:
                    db.rollback()
                    logger.exception(
                        "Failed to record COD payment for order_id=%s invoice=%s: %s",
                        order.id,
                        linked_invoice.invoice_number,
                        payment_error,
                    )
                    raise HTTPException(
                        status_code=500,
                        detail="Delivery was not completed because the COD payment could not be recorded.",
                    ) from payment_error

        # 4) Ensure the dashboard/P&L journal has one SALE entry.
        sale_reference = f"ONL-{order.id}"
        existing_sale_tx = db.query(UniversalTransaction).filter(
            UniversalTransaction.shop_id == shop_id,
            UniversalTransaction.reference_id == sale_reference,
            UniversalTransaction.category == "SALE",
        ).first()
        if existing_sale_tx is None:
            db.add(UniversalTransaction(
                shop_id=shop_id,
                tx_type="INCOME",
                category="SALE",
                amount=float(order.total_amount),
                reference_id=sale_reference,
                description=f"Online Order Delivered: #{order.id} | {customer_name}",
                tx_date=datetime.now(),
            ))

    # Rejecting an order reverses prior accepted sales/invoice rows and
    # restores reserved stock through the same helper as customer cancellation.
    if new_status == "REJECTED":
        restored_inventory, deleted_invoice_snapshots = _reverse_online_order_financials(
            db, order, shop_id, "Owner rejected order"
        )

    order.order_status = new_status
    realtime_events = [{
        "event_id": str(uuid4()),
        "type": "order.status_changed",
        "shop_id": shop_id,
        "order_id": order.id,
        "customer_id": order.customer_id,
        "previous_status": previous_status,
        "status": new_status,
        "payment_status": order.payment_status,
        "total_amount": float(order.total_amount),
        "analytics_invalidated": True,
        "authoritative_refresh_required": True,
    }]
    if new_status == "ACCEPTED" and linked_invoice is not None:
        realtime_events.append({
            "event_id": str(uuid4()),
            "type": "invoice.created",
            "shop_id": shop_id,
            "invoice_id": linked_invoice.id,
            "invoice_number": linked_invoice.invoice_number,
            "total_amount": float(linked_invoice.total_amount or order.total_amount),
            "paid_amount": float(linked_invoice.paid_amount or 0),
            "payment_status": str(linked_invoice.payment_status),
            "status": str(linked_invoice.status),
            "source": "ONLINE_ORDER",
            "reference_id": f"ONL-{order.id}",
            "counts_as_sale": False,
            "financial_state": "PROVISIONAL_UNTIL_DELIVERED",
        })
    if new_status == "REJECTED":
        for deleted_invoice in deleted_invoice_snapshots:
            realtime_events.append({
                "event_id": str(uuid4()),
                "type": "invoice.deleted",
                "shop_id": shop_id,
                "invoice_id": deleted_invoice["id"],
                "invoice_number": deleted_invoice["invoice_number"],
                "total_amount": deleted_invoice["total_amount"],
                "source": "ONLINE_ORDER_REJECTION",
                "reference_id": f"ONL-{order.id}",
            })
    if new_status in {"DELIVERED", "REJECTED"}:
        realtime_events.append(
            _online_order_sales_updated_event(
                shop_id,
                order,
                "ORDER_DELIVERED" if new_status == "DELIVERED" else "OWNER_REJECTION",
            )
        )
    if linked_invoice is not None and new_status == "DELIVERED":
        if order.payment_status == "PAID":
            realtime_events.append({
                "event_id": str(uuid4()),
                "type": "payment.updated",
                "shop_id": shop_id,
                "invoice_id": linked_invoice.id,
                "invoice_number": linked_invoice.invoice_number,
                "amount": float(order.total_amount),
                "paid_amount": float(linked_invoice.paid_amount or 0),
                "payment_status": "PAID",
                "source": "ONLINE_ORDER_SETTLEMENT",
                "reference_id": order.payment_reference or f"ONL-{order.id}",
            })
        realtime_events.append({
            "event_id": str(uuid4()),
            "type": "invoice.updated",
            "shop_id": shop_id,
            "invoice_id": linked_invoice.id,
            "invoice_number": linked_invoice.invoice_number,
            "status": str(linked_invoice.status),
            "payment_status": str(linked_invoice.payment_status),
            "paid_amount": float(linked_invoice.paid_amount or 0),
            "total_amount": float(linked_invoice.total_amount or 0),
            "source": "ONLINE_ORDER_DELIVERY",
            "reference_id": f"ONL-{order.id}",
        })
    if restored_inventory:
        realtime_events.append({
            "event_id": str(uuid4()),
            "type": "inventory.changed",
            "shop_id": shop_id,
            "reference_type": "ONLINE_ORDER_REJECT",
            "reference_id": str(order.id),
            "changes": restored_inventory,
        })

    try:
        durable_events = [append_sync_event(db, event) for event in realtime_events]
        db.commit()
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Failed to update order status')
        raise HTTPException(status_code=500, detail="Failed to update order status. Please try again.")

    # An order state transition can change pending-order summaries; delivery
    # and rejection can also change revenue. Invalidate only after commit.
    _invalidate_online_order_caches(shop_id, order.id, f"OWNER_{new_status}")

    loyalty_points_awarded = 0
    if new_status == "DELIVERED":
        try:
            from growth_suite import _award_delivery_points
            loyalty_points_awarded = int(_award_delivery_points(db, order) or 0)
            db.commit()
        except Exception as loyalty_error:
            db.rollback()
            logger.warning(
                "Online order loyalty award failed after delivery: %s",
                loyalty_error,
            )

    try:
        AuditService.log_action(
            db=db,
            user_id=shop_id,
            action=AuditAction.UPDATE,
            table_name="online_orders",
            record_id=order.id,
            old_values={"status": previous_status},
            new_values={"status": new_status},
            description=f"Online order #{order.id} changed from {previous_status} to {new_status}",
        )
        if linked_invoice is not None and new_status == "DELIVERED":
            AuditService.log_action(
                db=db,
                user_id=shop_id,
                action=AuditAction.UPDATE,
                table_name="invoices",
                record_id=linked_invoice.id,
                new_values={
                    "payment_status": str(linked_invoice.payment_status),
                    "paid_amount": float(linked_invoice.paid_amount or 0),
                },
                description=(
                    f"Online order #{order.id} delivery reconciliation; "
                    f"invoice payment status is {linked_invoice.payment_status}"
                ),
            )
        elif new_status == "REJECTED":
            for deleted_invoice in deleted_invoice_snapshots:
                AuditService.log_action(
                    db=db,
                    user_id=shop_id,
                    action=AuditAction.DELETE,
                    table_name="invoices",
                    record_id=deleted_invoice["id"],
                    old_values=deleted_invoice,
                    description=f"Invoice deleted for rejected online order #{order.id}",
                )
    except Exception as audit_error:
        logger.warning(
            "Online order audit logging failed after commit: %s",
            audit_error,
        )

    # The canonical payment writer created these rows/events inside the
    # same delivery transaction. Publish only after the final commit succeeds.
    for event in pending_payment_events:
        publish_realtime_event(event)
    for event in durable_events:
        publish_realtime_event(event)

    return {
        "message": f"Order #{order_id} status updated to {new_status}.",
        "order_id": order_id,
        "new_status": new_status,
        "loyalty_points_awarded": loyalty_points_awarded,
    }