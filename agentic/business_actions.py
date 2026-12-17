"""Owner-confirmed business actions for invoices, products, customers, purchases, expenses, and multi-action plans."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from models import (
    AgentPendingAction,
    Customer,
    Invoice,
    InvoiceLineItem,
    InvoiceStatus,
    KhataBalance,
    KhataHistory,
    Payment,
    PaymentStatus,
    Product,
    PurchaseOrder,
    PurchaseOrderStatus,
    ShopExpense,
    StockMovementType,
    UniversalTransaction,
    UniversalTransactionType,
    Worker,
)
from stock_service import StockService
from worker_pins import ensure_unique_worker_pin

from .preview_policy import expired_preview_detail, preview_expires_at, preview_ttl_seconds

_INDIAN_MOBILE_RE = re.compile(r"^[6-9]\d{9}$")
_MAX_MONEY = Decimal("100000000.00")
_MAX_STOCK = Decimal("100000000.000")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _digest(action_id: str, shop_id: int, preview: dict, payload: dict) -> str:
    material = {
        "action_id": action_id,
        "shop_id": int(shop_id),
        "preview": preview,
        "payload": payload,
    }
    return hashlib.sha256(_canonical(material).encode("utf-8")).hexdigest()


def _clean_text(value: Any, limit: int = 200) -> str | None:
    text = " ".join(str(value or "").split())[:limit]
    return text or None


def _money(value: Any, *, allow_zero: bool = False) -> Decimal:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("Enter a valid amount") from exc
    if not amount.is_finite():
        raise ValueError("Enter a valid amount")
    amount = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if amount < 0 or (amount == 0 and not allow_zero) or amount > _MAX_MONEY:
        raise ValueError("Amount is outside the supported range")
    return amount


def _stock_qty(value: Any, *, allow_zero: bool = False) -> Decimal:
    try:
        qty = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("Enter a valid quantity") from exc
    if not qty.is_finite():
        raise ValueError("Enter a valid quantity")
    qty = qty.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    if qty < 0 or (qty == 0 and not allow_zero) or qty > _MAX_STOCK:
        raise ValueError("Quantity is outside the supported range")
    return qty


def _normalize_phone(value: Any) -> str | None:
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if not _INDIAN_MOBILE_RE.match(digits):
        return None
    return digits


def _persist_pending_action(
    db: Session,
    *,
    shop_id: int,
    conversation_id: str,
    action_type: str,
    request_text: str,
    preview: dict,
    payload: dict,
    invoice_number: str | None = None,
) -> dict:
    if not conversation_id:
        raise ValueError("A saved conversation is required to prepare this action")

    normalized_request = " ".join(str(request_text or "").split()).casefold()[:1000]
    key = hashlib.sha256(_canonical({
        "shop_id": int(shop_id),
        "conversation_id": str(conversation_id),
        "action_type": action_type,
        "request_text": normalized_request,
        "payload": payload,
    }).encode("utf-8")).hexdigest()

    prior = db.query(AgentPendingAction).filter(
        AgentPendingAction.user_id == int(shop_id),
        AgentPendingAction.idempotency_key == key,
    ).first()
    if prior and prior.status in {"PENDING", "EXECUTING", "COMPLETED"}:
        return {
            "success": True,
            "duplicate_request": True,
            "action_id": prior.id,
            "status": prior.status,
            "preview_hash": prior.preview_hash,
            "preview": prior.preview,
            "expires_in_seconds": preview_ttl_seconds(),
        }

    action_id = str(uuid.uuid4())
    preview_hash = _digest(action_id, int(shop_id), preview, payload)
    action = AgentPendingAction(
        id=action_id,
        user_id=int(shop_id),
        conversation_id=str(conversation_id),
        action_type=action_type,
        status="PENDING",
        idempotency_key=key,
        preview=preview,
        payload=payload,
        preview_hash=preview_hash,
        invoice_number=invoice_number,
        expires_at=preview_expires_at(),
    )
    db.add(action)
    db.flush()
    return {
        "success": True,
        "action_id": action_id,
        "status": "PENDING",
        "preview_hash": preview_hash,
        "preview": preview,
        "expires_in_seconds": preview_ttl_seconds(),
    }


def _lock_and_verify_action(
    db: Session,
    *,
    shop_id: int,
    action_id: str,
    action_type: str,
    supplied_preview_hash: str,
    subject: str,
) -> tuple[AgentPendingAction | None, dict | None]:
    action = db.query(AgentPendingAction).filter(
        AgentPendingAction.id == str(action_id),
        AgentPendingAction.user_id == int(shop_id),
        AgentPendingAction.action_type == action_type,
    ).with_for_update().first()
    if not action:
        raise HTTPException(status_code=404, detail=f"{subject} preview not found.")
    if action.status == "COMPLETED" and action.result:
        return None, action.result
    if action.status != "PENDING":
        raise HTTPException(status_code=409, detail=f"This {subject.lower()} preview is {action.status}.")
    if action.expires_at and action.expires_at < _utcnow():
        action.status = "EXPIRED"
        action.error_code = "EXPIRED"
        db.commit()
        raise HTTPException(status_code=409, detail=expired_preview_detail(action.id, subject))

    expected_hash = _digest(action.id, int(shop_id), action.preview or {}, action.payload or {})
    if not hmac.compare_digest(action.preview_hash, expected_hash) or not hmac.compare_digest(
        str(supplied_preview_hash or ""), action.preview_hash
    ):
        raise HTTPException(status_code=409, detail="The preview changed or did not match. Please prepare a new preview.")

    action.status = "EXECUTING"
    action.started_at = _utcnow()
    db.flush()
    return action, None


def _finish_action(db: Session, action: AgentPendingAction, result: dict) -> dict:
    action.status = "COMPLETED"
    action.completed_at = _utcnow()
    action.result = result
    action.error_code = None
    # Keep a surrounding multi-action savepoint intact; standalone actions commit normally.
    if db.in_nested_transaction():
        db.flush()
    else:
        db.commit()
    return result


# --------------------------------------------------------------------------- Invoice Update & Cancel
def prepare_invoice_update(
    db: Session,
    *,
    shop_id: int,
    conversation_id: str,
    request_text: str,
    invoice_id: int,
    customer_name: str | None = None,
    customer_phone: str | None = None,
    notes: str | None = None,
    status: str | None = None,
) -> dict:
    inv = db.query(Invoice).filter(
        Invoice.id == int(invoice_id),
        Invoice.user_id == int(shop_id),
    ).first()
    if inv is None:
        raise ValueError("Invoice not found in this shop")
    if inv.status == InvoiceStatus.CANCELLED:
        raise ValueError("Cancelled invoices cannot be edited")

    updates: dict[str, Any] = {}
    if customer_name is not None:
        clean_name = _clean_text(customer_name, 100)
        if clean_name:
            updates["customer_name"] = clean_name
    if customer_phone is not None:
        raw_phone = _clean_text(customer_phone, 20)
        if raw_phone:
            norm = _normalize_phone(raw_phone)
            if not norm:
                raise ValueError("Enter a valid 10-digit mobile number starting with 6-9")
            updates["customer_phone"] = norm
    if notes is not None:
        updates["notes"] = _clean_text(notes, 500)
    if status is not None:
        st = str(status).strip().upper()
        if st not in {"DRAFT", "SENT"}:
            raise ValueError("Invoice status can only be updated to DRAFT or SENT")
        updates["status"] = st
    if not updates:
        raise ValueError("Provide at least one invoice field to update")

    preview = {
        "operation": "UPDATE_INVOICE",
        "invoice_id": int(inv.id),
        "invoice_number": inv.invoice_number,
        "current_customer": inv.customer_name,
        "updates": updates,
        "total_amount": float(inv.total_amount or 0),
        "confirmation_required": True,
    }
    return _persist_pending_action(
        db,
        shop_id=shop_id,
        conversation_id=conversation_id,
        action_type="UPDATE_INVOICE",
        request_text=request_text,
        preview=preview,
        payload={"invoice_id": int(inv.id), "updates": updates},
        invoice_number=inv.invoice_number,
    )


def confirm_invoice_update(
    db: Session,
    *,
    shop_id: int,
    action_id: str,
    supplied_preview_hash: str,
) -> dict:
    action, prior = _lock_and_verify_action(
        db,
        shop_id=shop_id,
        action_id=action_id,
        action_type="UPDATE_INVOICE",
        supplied_preview_hash=supplied_preview_hash,
        subject="Invoice update",
    )
    if prior is not None:
        return prior
    assert action is not None
    payload = action.payload or {}
    inv = db.query(Invoice).filter(
        Invoice.id == int(payload["invoice_id"]),
        Invoice.user_id == int(shop_id),
    ).with_for_update().first()
    if inv is None:
        action.status = "FAILED"
        action.error_code = "INVOICE_NOT_FOUND"
        db.commit()
        raise HTTPException(status_code=404, detail="Invoice not found.")
    updates = payload.get("updates") or {}
    if "customer_name" in updates:
        inv.customer_name = updates["customer_name"]
    if "customer_phone" in updates:
        inv.customer_phone = updates["customer_phone"]
    if "notes" in updates:
        inv.notes = updates["notes"]
    if "status" in updates:
        inv.status = InvoiceStatus[updates["status"]]
    inv.updated_at = _utcnow()
    result = {
        "success": True,
        "action_id": action.id,
        "invoice_id": int(inv.id),
        "invoice_number": inv.invoice_number,
        "message": f"Updated invoice {inv.invoice_number}.",
    }
    return _finish_action(db, action, result)


def prepare_invoice_cancellation(
    db: Session,
    *,
    shop_id: int,
    conversation_id: str,
    request_text: str,
    invoice_id: int,
    reason: str | None = None,
) -> dict:
    inv = db.query(Invoice).filter(
        Invoice.id == int(invoice_id),
        Invoice.user_id == int(shop_id),
    ).first()
    if inv is None:
        raise ValueError("Invoice not found in this shop")
    if inv.status == InvoiceStatus.CANCELLED:
        raise ValueError("This invoice is already cancelled")
    if Decimal(str(inv.paid_amount or 0)) > 0:
        raise ValueError("This invoice has recorded payments. Use the refund workflow before cancellation.")

    clean_reason = _clean_text(reason, 200) or "Cancelled via Retail Mind AI assistant"
    preview = {
        "operation": "CANCEL_INVOICE",
        "invoice_id": int(inv.id),
        "invoice_number": inv.invoice_number,
        "customer_name": inv.customer_name,
        "total_amount": float(inv.total_amount or 0),
        "paid_amount": float(inv.paid_amount or 0),
        "reason": clean_reason,
        "warning": "Cancelling restores deducted inventory stock and reverses recorded invoice income.",
        "confirmation_required": True,
    }
    return _persist_pending_action(
        db,
        shop_id=shop_id,
        conversation_id=conversation_id,
        action_type="CANCEL_INVOICE",
        request_text=request_text,
        preview=preview,
        payload={"invoice_id": int(inv.id), "reason": clean_reason},
        invoice_number=inv.invoice_number,
    )


def confirm_invoice_cancellation(
    db: Session,
    *,
    shop_id: int,
    action_id: str,
    supplied_preview_hash: str,
) -> dict:
    action, prior = _lock_and_verify_action(
        db,
        shop_id=shop_id,
        action_id=action_id,
        action_type="CANCEL_INVOICE",
        supplied_preview_hash=supplied_preview_hash,
        subject="Invoice cancellation",
    )
    if prior is not None:
        return prior
    assert action is not None
    payload = action.payload or {}
    inv = db.query(Invoice).filter(
        Invoice.id == int(payload["invoice_id"]),
        Invoice.user_id == int(shop_id),
    ).with_for_update().first()
    if inv is None:
        action.status = "FAILED"
        action.error_code = "INVOICE_NOT_FOUND"
        db.commit()
        raise HTTPException(status_code=404, detail="Invoice not found.")
    if inv.status == InvoiceStatus.CANCELLED:
        return _finish_action(db, action, {
            "success": True,
            "action_id": action.id,
            "invoice_id": int(inv.id),
            "invoice_number": inv.invoice_number,
            "message": f"Invoice {inv.invoice_number} was already cancelled.",
        })

    line_items = db.query(InvoiceLineItem).filter(InvoiceLineItem.invoice_id == inv.id).all()
    restored_items = 0
    for item in line_items:
        if item.product_id:
            StockService.update_stock(
                db=db,
                product_id=int(item.product_id),
                quantity=Decimal(str(item.quantity or 0)),
                movement_type=StockMovementType.IN,
                user_id=int(shop_id),
                reference_id=inv.invoice_number,
                reference_type="INVOICE_CANCELLED",
                notes=f"Restored on agent invoice cancellation {inv.invoice_number}",
                auto_commit=False,
            )
            restored_items += 1

    db.query(UniversalTransaction).filter(
        UniversalTransaction.shop_id == int(shop_id),
        UniversalTransaction.reference_id == inv.invoice_number,
        UniversalTransaction.tx_type == UniversalTransactionType.INCOME,
    ).delete(synchronize_session=False)

    inv.status = InvoiceStatus.CANCELLED
    inv.notes = _clean_text(
        f"{inv.notes or ''} | Cancelled: {payload.get('reason') or ''}".strip(" |"),
        500,
    )
    inv.updated_at = _utcnow()

    result = {
        "success": True,
        "action_id": action.id,
        "invoice_id": int(inv.id),
        "invoice_number": inv.invoice_number,
        "restored_items": restored_items,
        "message": f"Cancelled invoice {inv.invoice_number} and restored stock for {restored_items} product(s).",
    }
    return _finish_action(db, action, result)


# --------------------------------------------------------------------------- Product CRUD
def prepare_create_product(
    db: Session,
    *,
    shop_id: int,
    conversation_id: str,
    request_text: str,
    product_name: str,
    unit_price: Any,
    purchase_price: Any = None,
    current_stock: Any = 0,
    min_stock: Any = 5,
    unit: str | None = "pcs",
    category: str | None = "General",
    sku: str | None = None,
) -> dict:
    name = _clean_text(product_name, 120)
    if not name:
        raise ValueError("Product name is required")
    existing = db.query(Product).filter(
        Product.user_id == int(shop_id),
        Product.is_active.is_(True),
        func.lower(Product.product_name) == name.lower(),
    ).first()
    if existing is not None:
        raise ValueError(f"Active product '{existing.product_name}' already exists (ID {existing.id})")

    sell = _money(unit_price)
    cost = _money(purchase_price, allow_zero=True) if purchase_price is not None else Decimal("0.00")
    stock = _stock_qty(current_stock if current_stock is not None else 0, allow_zero=True)
    min_s = _stock_qty(min_stock if min_stock is not None else 5, allow_zero=True)
    clean_unit = _clean_text(unit, 20) or "pcs"
    clean_cat = _clean_text(category, 60) or "General"
    clean_sku = _clean_text(sku, 40) or (
        re.sub(r"[^A-Z0-9]", "", name.upper())[:6] or "ITEM"
    ) + "-" + uuid.uuid4().hex[:5].upper()

    payload = {
        "product_name": name,
        "unit_price": str(sell),
        "purchase_price": str(cost),
        "current_stock": str(stock),
        "min_stock": str(min_s),
        "unit": clean_unit,
        "category": clean_cat,
        "sku": clean_sku,
    }
    preview = {
        "operation": "CREATE_PRODUCT",
        **payload,
        "confirmation_required": True,
    }
    return _persist_pending_action(
        db,
        shop_id=shop_id,
        conversation_id=conversation_id,
        action_type="CREATE_PRODUCT",
        request_text=request_text,
        preview=preview,
        payload=payload,
    )


def confirm_create_product(
    db: Session,
    *,
    shop_id: int,
    action_id: str,
    supplied_preview_hash: str,
) -> dict:
    action, prior = _lock_and_verify_action(
        db,
        shop_id=shop_id,
        action_id=action_id,
        action_type="CREATE_PRODUCT",
        supplied_preview_hash=supplied_preview_hash,
        subject="Product creation",
    )
    if prior is not None:
        return prior
    assert action is not None
    p = action.payload or {}
    existing = db.query(Product).filter(
        Product.user_id == int(shop_id),
        Product.is_active.is_(True),
        func.lower(Product.product_name) == str(p["product_name"]).lower(),
    ).first()
    if existing is not None:
        return _finish_action(db, action, {
            "success": True,
            "action_id": action.id,
            "product_id": int(existing.id),
            "product_name": existing.product_name,
            "message": f"Product '{existing.product_name}' already exists.",
        })

    product = Product(
        user_id=int(shop_id),
        product_name=p["product_name"],
        sku=p["sku"],
        unit_price=Decimal(str(p["unit_price"])),
        purchase_price=Decimal(str(p.get("purchase_price") or "0.00")),
        current_stock=Decimal(str(p.get("current_stock") or "0")),
        min_stock=Decimal(str(p.get("min_stock") or "5")),
        unit=p.get("unit") or "pcs",
        category=p.get("category") or "General",
        is_active=True,
    )
    db.add(product)
    db.flush()
    result = {
        "success": True,
        "action_id": action.id,
        "product_id": int(product.id),
        "product_name": product.product_name,
        "sku": product.sku,
        "unit_price": float(product.unit_price),
        "message": f"Created product '{product.product_name}' at ₹{product.unit_price}/{product.unit}.",
    }
    return _finish_action(db, action, result)


def prepare_update_product(
    db: Session,
    *,
    shop_id: int,
    conversation_id: str,
    request_text: str,
    product_id: int,
    product_name: str | None = None,
    unit_price: Any = None,
    purchase_price: Any = None,
    min_stock: Any = None,
    unit: str | None = None,
    category: str | None = None,
) -> dict:
    product = db.query(Product).filter(
        Product.id == int(product_id),
        Product.user_id == int(shop_id),
        Product.is_active.is_(True),
    ).first()
    if product is None:
        raise ValueError("Active product not found in this shop")

    updates: dict[str, Any] = {}
    if product_name is not None:
        clean_name = _clean_text(product_name, 120)
        if clean_name:
            updates["product_name"] = clean_name
    if unit_price is not None and str(unit_price).strip() != "":
        updates["unit_price"] = str(_money(unit_price))
    if purchase_price is not None and str(purchase_price).strip() != "":
        updates["purchase_price"] = str(_money(purchase_price, allow_zero=True))
    if min_stock is not None and str(min_stock).strip() != "":
        updates["min_stock"] = str(_stock_qty(min_stock, allow_zero=True))
    if unit is not None and str(unit).strip() != "":
        updates["unit"] = _clean_text(unit, 20)
    if category is not None and str(category).strip() != "":
        updates["category"] = _clean_text(category, 60)
    if not updates:
        raise ValueError("Provide at least one product field to update")

    preview = {
        "operation": "UPDATE_PRODUCT",
        "product_id": int(product.id),
        "product_name": product.product_name,
        "current_unit_price": float(product.unit_price or 0),
        "current_purchase_price": float(product.purchase_price or 0),
        "updates": updates,
        "confirmation_required": True,
    }
    return _persist_pending_action(
        db,
        shop_id=shop_id,
        conversation_id=conversation_id,
        action_type="UPDATE_PRODUCT",
        request_text=request_text,
        preview=preview,
        payload={"product_id": int(product.id), "updates": updates},
    )


def confirm_update_product(
    db: Session,
    *,
    shop_id: int,
    action_id: str,
    supplied_preview_hash: str,
) -> dict:
    action, prior = _lock_and_verify_action(
        db,
        shop_id=shop_id,
        action_id=action_id,
        action_type="UPDATE_PRODUCT",
        supplied_preview_hash=supplied_preview_hash,
        subject="Product update",
    )
    if prior is not None:
        return prior
    assert action is not None
    payload = action.payload or {}
    product = db.query(Product).filter(
        Product.id == int(payload["product_id"]),
        Product.user_id == int(shop_id),
        Product.is_active.is_(True),
    ).with_for_update().first()
    if product is None:
        action.status = "FAILED"
        action.error_code = "PRODUCT_NOT_FOUND"
        db.commit()
        raise HTTPException(status_code=404, detail="Product not found.")

    updates = payload.get("updates") or {}
    if "product_name" in updates:
        product.product_name = updates["product_name"]
    if "unit_price" in updates:
        product.unit_price = Decimal(str(updates["unit_price"]))
    if "purchase_price" in updates:
        product.purchase_price = Decimal(str(updates["purchase_price"]))
    if "min_stock" in updates:
        product.min_stock = Decimal(str(updates["min_stock"]))
    if "unit" in updates:
        product.unit = updates["unit"]
    if "category" in updates:
        product.category = updates["category"]

    result = {
        "success": True,
        "action_id": action.id,
        "product_id": int(product.id),
        "product_name": product.product_name,
        "unit_price": float(product.unit_price or 0),
        "message": f"Updated product '{product.product_name}'.",
    }
    return _finish_action(db, action, result)


def prepare_delete_product(
    db: Session,
    *,
    shop_id: int,
    conversation_id: str,
    request_text: str,
    product_id: int,
) -> dict:
    product = db.query(Product).filter(
        Product.id == int(product_id),
        Product.user_id == int(shop_id),
        Product.is_active.is_(True),
    ).first()
    if product is None:
        raise ValueError("Active product not found in this shop")

    preview = {
        "operation": "DELETE_PRODUCT",
        "product_id": int(product.id),
        "product_name": product.product_name,
        "sku": product.sku,
        "current_stock": float(product.current_stock or 0),
        "warning": "This will archive the product from your active catalogue.",
        "confirmation_required": True,
    }
    return _persist_pending_action(
        db,
        shop_id=shop_id,
        conversation_id=conversation_id,
        action_type="DELETE_PRODUCT",
        request_text=request_text,
        preview=preview,
        payload={"product_id": int(product.id)},
    )


def confirm_delete_product(
    db: Session,
    *,
    shop_id: int,
    action_id: str,
    supplied_preview_hash: str,
) -> dict:
    action, prior = _lock_and_verify_action(
        db,
        shop_id=shop_id,
        action_id=action_id,
        action_type="DELETE_PRODUCT",
        supplied_preview_hash=supplied_preview_hash,
        subject="Product deletion",
    )
    if prior is not None:
        return prior
    assert action is not None
    payload = action.payload or {}
    product = db.query(Product).filter(
        Product.id == int(payload["product_id"]),
        Product.user_id == int(shop_id),
    ).with_for_update().first()
    if product is None:
        action.status = "FAILED"
        action.error_code = "PRODUCT_NOT_FOUND"
        db.commit()
        raise HTTPException(status_code=404, detail="Product not found.")
    product.is_active = False
    result = {
        "success": True,
        "action_id": action.id,
        "product_id": int(product.id),
        "product_name": product.product_name,
        "message": f"Archived product '{product.product_name}'.",
    }
    return _finish_action(db, action, result)


# --------------------------------------------------------------------------- Customer CRUD
def prepare_create_customer(
    db: Session,
    *,
    shop_id: int,
    conversation_id: str,
    request_text: str,
    customer_name: str,
    phone: str,
    email: str | None = None,
    address: str | None = None,
) -> dict:
    name = _clean_text(customer_name, 100)
    if not name or re.search(r"\d", name):
        raise ValueError("Enter a valid customer name without digits")
    norm_phone = _normalize_phone(phone)
    if not norm_phone:
        raise ValueError("Enter a valid 10-digit mobile number starting with 6-9")

    existing = db.query(Customer).filter(
        Customer.user_id == int(shop_id),
        Customer.phone == norm_phone,
        Customer.is_active.is_(True),
    ).first()
    if existing is not None:
        raise ValueError(f"Customer '{existing.customer_name}' with phone {norm_phone} already exists")

    payload = {
        "customer_name": name,
        "phone": norm_phone,
        "email": _clean_text(email, 120),
        "address": _clean_text(address, 250),
    }
    preview = {
        "operation": "CREATE_CUSTOMER",
        **payload,
        "confirmation_required": True,
    }
    return _persist_pending_action(
        db,
        shop_id=shop_id,
        conversation_id=conversation_id,
        action_type="CREATE_CUSTOMER",
        request_text=request_text,
        preview=preview,
        payload=payload,
    )


def confirm_create_customer(
    db: Session,
    *,
    shop_id: int,
    action_id: str,
    supplied_preview_hash: str,
) -> dict:
    action, prior = _lock_and_verify_action(
        db,
        shop_id=shop_id,
        action_id=action_id,
        action_type="CREATE_CUSTOMER",
        supplied_preview_hash=supplied_preview_hash,
        subject="Customer creation",
    )
    if prior is not None:
        return prior
    assert action is not None
    p = action.payload or {}
    existing = db.query(Customer).filter(
        Customer.user_id == int(shop_id),
        Customer.phone == p["phone"],
        Customer.is_active.is_(True),
    ).first()
    if existing is not None:
        return _finish_action(db, action, {
            "success": True,
            "action_id": action.id,
            "customer_id": int(existing.id),
            "customer_name": existing.customer_name,
            "message": f"Customer '{existing.customer_name}' already exists.",
        })

    customer = Customer(
        user_id=int(shop_id),
        customer_name=p["customer_name"],
        phone=p["phone"],
        whatsapp_number=p["phone"],
        email=p.get("email"),
        address=p.get("address"),
        is_active=True,
    )
    db.add(customer)
    db.flush()
    result = {
        "success": True,
        "action_id": action.id,
        "customer_id": int(customer.id),
        "customer_name": customer.customer_name,
        "phone": customer.phone,
        "message": f"Added customer '{customer.customer_name}' ({customer.phone}).",
    }
    return _finish_action(db, action, result)


def prepare_create_worker(
    db: Session,
    *,
    shop_id: int,
    conversation_id: str,
    request_text: str,
    name: str,
    salary: Any,
    phone: str | None = None,
    address: str | None = None,
    assigned_work: str | None = None,
    position: str | None = "Staff",
) -> dict:
    """Prepare a shop-scoped, owner-confirmed staff creation preview."""
    clean_name = _clean_text(name, 100)
    if not clean_name or len(clean_name) < 2 or re.search(r"\d", clean_name):
        raise ValueError("Enter a valid worker name without numbers")
    raw_phone = _clean_text(phone, 20)
    normalized_phone = _normalize_phone(raw_phone) if raw_phone else None
    if raw_phone and not normalized_phone:
        raise ValueError("Enter a valid 10-digit worker mobile number starting with 6-9")
    if salary is None or str(salary).strip() == "":
        raise ValueError("Enter the worker's monthly salary")
    monthly_salary = _money(salary, allow_zero=False)
    if monthly_salary > Decimal("99999999.99"):
        raise ValueError("Monthly salary exceeds the supported worker salary range")
    clean_position = _clean_text(position, 100) or "Staff"
    clean_work = _clean_text(assigned_work, 200)
    clean_address = _clean_text(address, 250)

    if normalized_phone:
        duplicate = db.query(Worker).filter(
            Worker.shopkeeper_id == int(shop_id), Worker.phone == normalized_phone,
            func.lower(Worker.status) == "active",
        ).first()
    else:
        duplicate = db.query(Worker).filter(
            Worker.shopkeeper_id == int(shop_id),
            func.lower(func.trim(Worker.name)) == clean_name.casefold(),
            func.lower(Worker.status) == "active",
        ).first()
    if duplicate is not None:
        raise ValueError(
            f"An active worker named '{duplicate.name}' or with this phone already exists. "
            "Open Worker Management to update the existing record, or provide a distinct phone number for a different person."
        )

    payload = {
        "name": clean_name, "salary": str(monthly_salary),
        "phone": normalized_phone, "address": clean_address,
        "assigned_work": clean_work, "position": clean_position,
    }
    preview = {
        "operation": "CREATE_WORKER",
        "worker_name": clean_name,
        "salary_monthly": float(monthly_salary),
        "position": clean_position,
        "assigned_work": clean_work,
        "phone_last4": normalized_phone[-4:] if normalized_phone else None,
        "confirmation_required": True,
        "worker_pin_required": True,
        "warning": (
            "A 4-digit attendance PIN is required in the separate owner-only confirmation field. "
            "The PIN is never included in the AI prompt, chat history, or pending preview."
        ),
    }
    return _persist_pending_action(
        db, shop_id=shop_id, conversation_id=conversation_id,
        action_type="CREATE_WORKER", request_text=request_text,
        preview=preview, payload=payload,
    )


def confirm_create_worker(
    db: Session,
    *,
    shop_id: int,
    action_id: str,
    supplied_preview_hash: str,
    worker_pin: str | None = None,
) -> dict:
    # Keep successful confirmations idempotent: a retry of an already-created
    # worker can return its prior result without asking the owner to re-enter PIN.
    existing_action = db.query(AgentPendingAction).filter(
        AgentPendingAction.id == str(action_id),
        AgentPendingAction.user_id == int(shop_id),
        AgentPendingAction.action_type == "CREATE_WORKER",
    ).first()
    if existing_action is None:
        raise HTTPException(status_code=404, detail="Worker creation preview not found.")
    if existing_action.status == "COMPLETED" and existing_action.result:
        expected_hash = _digest(
            existing_action.id,
            int(shop_id),
            existing_action.preview or {},
            existing_action.payload or {},
        )
        if (
            not hmac.compare_digest(existing_action.preview_hash, expected_hash)
            or not hmac.compare_digest(
                str(supplied_preview_hash or ""), existing_action.preview_hash
            )
        ):
            raise HTTPException(
                status_code=409,
                detail="The worker preview changed or did not match. Prepare a new preview.",
            )
        return existing_action.result

    # Validate before locking/changing a pending action so a missing PIN
    # does not leave the preview stuck in EXECUTING.
    normalized_pin = str(worker_pin or "").strip()
    if (
        len(normalized_pin) != 4
        or not normalized_pin.isascii()
        or not normalized_pin.isdigit()
    ):
        raise HTTPException(
            status_code=422,
            detail="Enter a 4-digit attendance PIN in the confirmation form before creating this worker.",
        )

    action, prior = _lock_and_verify_action(
        db, shop_id=shop_id, action_id=action_id,
        action_type="CREATE_WORKER", supplied_preview_hash=supplied_preview_hash,
        subject="Worker creation",
    )
    if prior is not None:
        return prior
    assert action is not None
    payload = action.payload or {}
    if payload.get("phone"):
        duplicate = db.query(Worker).filter(
            Worker.shopkeeper_id == int(shop_id), Worker.phone == payload["phone"],
            func.lower(Worker.status) == "active",
        ).first()
    else:
        duplicate = db.query(Worker).filter(
            Worker.shopkeeper_id == int(shop_id),
            func.lower(func.trim(Worker.name)) == str(payload["name"]).casefold(),
            func.lower(Worker.status) == "active",
        ).first()
    if duplicate is not None:
        raise HTTPException(
            status_code=409,
            detail="A matching active worker was added after this preview. Refresh Worker Management before retrying.",
        )
    # The owner enters this PIN in a separate secure confirmation field; it
    # must also be unique among every worker belonging to this shop.
    normalized_pin = ensure_unique_worker_pin(
        db, shop_id=int(shop_id), pin=normalized_pin
    )
    worker = Worker(
        shopkeeper_id=int(shop_id), name=str(payload["name"]),
        phone=payload.get("phone") or "", address=payload.get("address") or "",
        salary=Decimal(str(payload["salary"])),
        assigned_work=payload.get("assigned_work") or "",
        position=payload.get("position") or "Staff",
        pin=normalized_pin,
        status="active",
    )
    db.add(worker)
    db.flush()
    result = {
        "success": True, "action_id": action.id, "worker_id": int(worker.id),
        "worker_name": str(worker.name), "salary_monthly": float(worker.salary or 0),
        "position": str(worker.position or "Staff"),
        "message": (
            f"Created active worker '{worker.name}' with monthly salary "
            f"₹{Decimal(str(worker.salary or 0)):.2f}. A 4-digit attendance PIN was set during confirmation."
        ),
    }
    return _finish_action(db, action, result)


def prepare_update_customer(
    db: Session,
    *,
    shop_id: int,
    conversation_id: str,
    request_text: str,
    customer_id: int,
    customer_name: str | None = None,
    phone: str | None = None,
    email: str | None = None,
    address: str | None = None,
) -> dict:
    customer = db.query(Customer).filter(
        Customer.id == int(customer_id),
        Customer.user_id == int(shop_id),
        Customer.is_active.is_(True),
    ).first()
    if customer is None:
        raise ValueError("Active customer not found in this shop")

    updates: dict[str, Any] = {}
    if customer_name is not None and str(customer_name).strip():
        clean_name = _clean_text(customer_name, 100)
        if not clean_name or re.search(r"\d", clean_name):
            raise ValueError("Customer name cannot contain digits")
        updates["customer_name"] = clean_name
    if phone is not None and str(phone).strip():
        norm_phone = _normalize_phone(phone)
        if not norm_phone:
            raise ValueError("Enter a valid 10-digit mobile number starting with 6-9")
        updates["phone"] = norm_phone
    if email is not None and str(email).strip():
        updates["email"] = _clean_text(email, 120)
    if address is not None and str(address).strip():
        updates["address"] = _clean_text(address, 250)
    if not updates:
        raise ValueError("Provide at least one customer field to update")

    preview = {
        "operation": "UPDATE_CUSTOMER",
        "customer_id": int(customer.id),
        "current_name": customer.customer_name,
        "current_phone": customer.phone,
        "updates": updates,
        "confirmation_required": True,
    }
    return _persist_pending_action(
        db,
        shop_id=shop_id,
        conversation_id=conversation_id,
        action_type="UPDATE_CUSTOMER",
        request_text=request_text,
        preview=preview,
        payload={"customer_id": int(customer.id), "updates": updates},
    )


def confirm_update_customer(
    db: Session,
    *,
    shop_id: int,
    action_id: str,
    supplied_preview_hash: str,
) -> dict:
    action, prior = _lock_and_verify_action(
        db,
        shop_id=shop_id,
        action_id=action_id,
        action_type="UPDATE_CUSTOMER",
        supplied_preview_hash=supplied_preview_hash,
        subject="Customer update",
    )
    if prior is not None:
        return prior
    assert action is not None
    payload = action.payload or {}
    customer = db.query(Customer).filter(
        Customer.id == int(payload["customer_id"]),
        Customer.user_id == int(shop_id),
        Customer.is_active.is_(True),
    ).with_for_update().first()
    if customer is None:
        action.status = "FAILED"
        action.error_code = "CUSTOMER_NOT_FOUND"
        db.commit()
        raise HTTPException(status_code=404, detail="Customer not found.")
    updates = payload.get("updates") or {}
    for field in ("customer_name", "phone", "email", "address"):
        if field in updates:
            setattr(customer, field, updates[field])
    customer.updated_at = _utcnow()
    result = {
        "success": True,
        "action_id": action.id,
        "customer_id": int(customer.id),
        "customer_name": customer.customer_name,
        "message": f"Updated customer '{customer.customer_name}'.",
    }
    return _finish_action(db, action, result)


# --------------------------------------------------------------------------- Purchase Orders
def prepare_create_purchase_order(
    db: Session,
    *,
    shop_id: int,
    conversation_id: str,
    request_text: str,
    supplier_name: str,
    items: list[dict],
    expected_delivery: str | None = None,
) -> dict:
    supplier = _clean_text(supplier_name, 120)
    if not supplier:
        raise ValueError("Supplier name is required")
    if not isinstance(items, list) or not items:
        raise ValueError("Add at least one item to the purchase order")

    normalized_items = []
    total_cost = Decimal("0.00")
    for row in items[:30]:
        if not isinstance(row, dict):
            continue
        pname = _clean_text(row.get("product_name"), 120)
        if not pname:
            raise ValueError("Each purchase item must have a product name")
        qty = _stock_qty(row.get("quantity"))
        cost = _money(row.get("unit_cost"))
        product_id = row.get("product_id")
        if product_id is not None:
            prod = db.query(Product).filter(
                Product.id == int(product_id),
                Product.user_id == int(shop_id),
                Product.is_active.is_(True),
            ).first()
            if prod is None:
                raise ValueError(f"Product ID {product_id} was not found in this shop")
            pname = prod.product_name
        line_total = (qty * cost).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        total_cost += line_total
        normalized_items.append({
            "product_id": int(product_id) if product_id is not None else None,
            "product_name": pname,
            "quantity": float(qty),
            "unit_cost": float(cost),
            "line_total": float(line_total),
        })
    if not normalized_items:
        raise ValueError("Add at least one valid item")

    exp_date = None
    if expected_delivery:
        try:
            exp_date = datetime.strptime(str(expected_delivery).strip()[:10], "%Y-%m-%d").date().isoformat()
        except ValueError as exc:
            raise ValueError("Expected delivery must use YYYY-MM-DD format") from exc

    payload = {
        "supplier_name": supplier,
        "expected_delivery": exp_date,
        "items": normalized_items,
        "total_cost": float(total_cost),
    }
    preview = {
        "operation": "CREATE_PURCHASE_ORDER",
        "supplier_name": supplier,
        "expected_delivery": exp_date,
        "items": normalized_items,
        "total_amount": float(total_cost),
        "confirmation_required": True,
    }
    return _persist_pending_action(
        db,
        shop_id=shop_id,
        conversation_id=conversation_id,
        action_type="CREATE_PURCHASE_ORDER",
        request_text=request_text,
        preview=preview,
        payload=payload,
    )


def confirm_create_purchase_order(
    db: Session,
    *,
    shop_id: int,
    action_id: str,
    supplied_preview_hash: str,
) -> dict:
    action, prior = _lock_and_verify_action(
        db,
        shop_id=shop_id,
        action_id=action_id,
        action_type="CREATE_PURCHASE_ORDER",
        supplied_preview_hash=supplied_preview_hash,
        subject="Purchase order",
    )
    if prior is not None:
        return prior
    assert action is not None
    p = action.payload or {}
    exp_dt = None
    if p.get("expected_delivery"):
        exp_dt = datetime.strptime(p["expected_delivery"], "%Y-%m-%d")

    po = PurchaseOrder(
        shop_id=int(shop_id),
        supplier_name=p["supplier_name"],
        status=PurchaseOrderStatus.DRAFT,
        total_cost=Decimal(str(p["total_cost"])),
        items_json=p["items"],
        idempotency_key=f"agent-po-{action.id}",
        expected_delivery=exp_dt,
    )
    db.add(po)
    db.flush()
    result = {
        "success": True,
        "action_id": action.id,
        "purchase_order_id": int(po.id),
        "supplier_name": po.supplier_name,
        "total_cost": float(po.total_cost or 0),
        "message": f"Created purchase order #{po.id} for {po.supplier_name} (₹{po.total_cost:.2f}).",
    }
    return _finish_action(db, action, result)


def prepare_receive_purchase_order(
    db: Session,
    *,
    shop_id: int,
    conversation_id: str,
    request_text: str,
    purchase_order_id: int,
) -> dict:
    po = db.query(PurchaseOrder).filter(
        PurchaseOrder.id == int(purchase_order_id),
        PurchaseOrder.shop_id == int(shop_id),
    ).first()
    if po is None:
        raise ValueError("Purchase order not found in this shop")
    st = str(getattr(po.status, "value", po.status) or "").upper()
    if st in {"DELIVERED", "CANCELLED"}:
        raise ValueError(f"Purchase order #{po.id} is already {st}")

    preview = {
        "operation": "RECEIVE_PURCHASE_ORDER",
        "purchase_order_id": int(po.id),
        "supplier_name": po.supplier_name,
        "current_status": st,
        "items": (json.loads(po.items_json) if isinstance(po.items_json, str) else (po.items_json or [])),
        "total_amount": float(po.total_cost or 0),
        "confirmation_required": True,
    }
    return _persist_pending_action(
        db,
        shop_id=shop_id,
        conversation_id=conversation_id,
        action_type="RECEIVE_PURCHASE_ORDER",
        request_text=request_text,
        preview=preview,
        payload={"purchase_order_id": int(po.id)},
    )


def confirm_receive_purchase_order(
    db: Session,
    *,
    shop_id: int,
    action_id: str,
    supplied_preview_hash: str,
) -> dict:
    action, prior = _lock_and_verify_action(
        db,
        shop_id=shop_id,
        action_id=action_id,
        action_type="RECEIVE_PURCHASE_ORDER",
        supplied_preview_hash=supplied_preview_hash,
        subject="Purchase order receipt",
    )
    if prior is not None:
        return prior
    assert action is not None
    po_id = int((action.payload or {})["purchase_order_id"])
    po = db.query(PurchaseOrder).filter(
        PurchaseOrder.id == po_id,
        PurchaseOrder.shop_id == int(shop_id),
    ).with_for_update().first()
    if po is None:
        action.status = "FAILED"
        action.error_code = "PO_NOT_FOUND"
        db.commit()
        raise HTTPException(status_code=404, detail="Purchase order not found.")

    from purchase_orders import _receive_po_items
    raw_items = po.items_json or []
    if isinstance(raw_items, str):
        try:
            raw_items = json.loads(raw_items)
        except (TypeError, ValueError):
            raw_items = []
    if not isinstance(raw_items, list):
        raw_items = []
    requested_items = [
        {"product_id": row.get("product_id"), "received_qty": row.get("quantity")}
        for row in raw_items
        if isinstance(row, dict) and row.get("product_id")
    ]
    if requested_items:
        _receive_po_items(
            db,
            int(shop_id),
            po_id,
            idempotency_key=f"agent-po-recv-{action.id}",
            requested_items=requested_items,
        )
    else:
        po.status = PurchaseOrderStatus.DELIVERED
    result = {
        "success": True,
        "action_id": action.id,
        "purchase_order_id": int(po.id),
        "message": f"Marked purchase order #{po.id} as received and updated inventory.",
    }
    return _finish_action(db, action, result)


def prepare_cancel_purchase_order(
    db: Session,
    *,
    shop_id: int,
    conversation_id: str,
    request_text: str,
    purchase_order_id: int,
) -> dict:
    po = db.query(PurchaseOrder).filter(
        PurchaseOrder.id == int(purchase_order_id),
        PurchaseOrder.shop_id == int(shop_id),
    ).first()
    if po is None:
        raise ValueError("Purchase order not found in this shop")
    st = str(getattr(po.status, "value", po.status) or "").upper()
    if st in {"DELIVERED", "CANCELLED"}:
        raise ValueError(f"Purchase order #{po.id} cannot be cancelled because it is {st}")

    preview = {
        "operation": "CANCEL_PURCHASE_ORDER",
        "purchase_order_id": int(po.id),
        "supplier_name": po.supplier_name,
        "current_status": st,
        "total_amount": float(po.total_cost or 0),
        "confirmation_required": True,
    }
    return _persist_pending_action(
        db,
        shop_id=shop_id,
        conversation_id=conversation_id,
        action_type="CANCEL_PURCHASE_ORDER",
        request_text=request_text,
        preview=preview,
        payload={"purchase_order_id": int(po.id)},
    )


def confirm_cancel_purchase_order(
    db: Session,
    *,
    shop_id: int,
    action_id: str,
    supplied_preview_hash: str,
) -> dict:
    action, prior = _lock_and_verify_action(
        db,
        shop_id=shop_id,
        action_id=action_id,
        action_type="CANCEL_PURCHASE_ORDER",
        supplied_preview_hash=supplied_preview_hash,
        subject="Purchase order cancellation",
    )
    if prior is not None:
        return prior
    assert action is not None
    po_id = int((action.payload or {})["purchase_order_id"])
    po = db.query(PurchaseOrder).filter(
        PurchaseOrder.id == po_id,
        PurchaseOrder.shop_id == int(shop_id),
    ).with_for_update().first()
    if po is None:
        action.status = "FAILED"
        action.error_code = "PO_NOT_FOUND"
        db.commit()
        raise HTTPException(status_code=404, detail="Purchase order not found.")
    po.status = PurchaseOrderStatus.CANCELLED
    result = {
        "success": True,
        "action_id": action.id,
        "purchase_order_id": int(po.id),
        "message": f"Cancelled purchase order #{po.id}.",
    }
    return _finish_action(db, action, result)


# --------------------------------------------------------------------------- Expenses
def prepare_create_expense(
    db: Session,
    *,
    shop_id: int,
    conversation_id: str,
    request_text: str,
    category: str,
    amount: Any,
    description: str | None = None,
    payment_method: str | None = "CASH",
    expense_date: str | None = None,
) -> dict:
    clean_cat = _clean_text(category, 60)
    if not clean_cat:
        raise ValueError("Expense category is required")
    money = _money(amount)
    method = str(payment_method or "CASH").strip().upper()
    if method not in {"CASH", "UPI", "CARD", "TRANSFER", "BANK"}:
        raise ValueError("Choose CASH, UPI, CARD, TRANSFER, or BANK")
    exp_date = None
    if expense_date:
        try:
            exp_date = datetime.strptime(str(expense_date).strip()[:10], "%Y-%m-%d").date().isoformat()
        except ValueError as exc:
            raise ValueError("Expense date must use YYYY-MM-DD format") from exc
    else:
        exp_date = date.today().isoformat()

    payload = {
        "category": clean_cat,
        "amount": str(money),
        "description": _clean_text(description, 250) or f"{clean_cat} expense",
        "payment_method": method,
        "expense_date": exp_date,
    }
    preview = {
        "operation": "CREATE_EXPENSE",
        **payload,
        "confirmation_required": True,
    }
    return _persist_pending_action(
        db,
        shop_id=shop_id,
        conversation_id=conversation_id,
        action_type="CREATE_EXPENSE",
        request_text=request_text,
        preview=preview,
        payload=payload,
    )


def confirm_create_expense(
    db: Session,
    *,
    shop_id: int,
    action_id: str,
    supplied_preview_hash: str,
) -> dict:
    action, prior = _lock_and_verify_action(
        db,
        shop_id=shop_id,
        action_id=action_id,
        action_type="CREATE_EXPENSE",
        supplied_preview_hash=supplied_preview_hash,
        subject="Expense",
    )
    if prior is not None:
        return prior
    assert action is not None
    p = action.payload or {}
    idem = f"agent-exp-{action.id}"
    existing = db.query(ShopExpense).filter(
        ShopExpense.shop_id == int(shop_id),
        ShopExpense.idempotency_key == idem,
    ).first()
    if existing is not None:
        return _finish_action(db, action, {
            "success": True,
            "action_id": action.id,
            "expense_id": int(existing.id),
            "message": f"Recorded ₹{existing.amount:.2f} expense under {existing.category}.",
        })

    exp_dt = datetime.strptime(p["expense_date"], "%Y-%m-%d")
    expense = ShopExpense(
        shop_id=int(shop_id),
        category=p["category"],
        amount=Decimal(str(p["amount"])),
        description=p.get("description"),
        expense_date=exp_dt,
        payment_method=p.get("payment_method") or "CASH",
        idempotency_key=idem,
    )
    db.add(expense)
    db.flush()
    db.add(UniversalTransaction(
        shop_id=int(shop_id),
        tx_type=UniversalTransactionType.EXPENSE,
        category=p["category"],
        amount=Decimal(str(p["amount"])),
        reference_id=f"EXP-{expense.id}",
        description=p.get("description") or p["category"],
        tx_date=exp_dt,
    ))
    result = {
        "success": True,
        "action_id": action.id,
        "expense_id": int(expense.id),
        "category": expense.category,
        "amount": float(expense.amount),
        "message": f"Recorded ₹{expense.amount:.2f} expense under {expense.category}.",
    }
    return _finish_action(db, action, result)


# --------------------------------------------------------------------------- Multi-Action Plan
def prepare_multi_action_plan(
    db: Session,
    *,
    shop_id: int,
    conversation_id: str,
    request_text: str,
    steps: list[dict],
) -> dict:
    if not isinstance(steps, list) or len(steps) < 2 or len(steps) > 8:
        raise ValueError("A multi-action plan requires 2 to 8 steps")

    normalized_steps: list[dict[str, Any]] = []
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            raise ValueError(f"Step {idx + 1} is invalid")
        workflow = str(step.get("workflow") or "").strip().lower()
        if workflow not in {
            "create_invoice",
            "invoice_payment",
            "khata_ledger",
            "inventory_stock",
            "create_expense",
            "create_product",
            "update_product",
            "create_customer",
        }:
            raise ValueError(f"Unsupported multi-action step workflow: {workflow}")
        normalized_steps.append({
            "step_index": idx + 1,
            "workflow": workflow,
            "values": step.get("values") if isinstance(step.get("values"), dict) else {},
            "items": step.get("items") if isinstance(step.get("items"), list) else [],
        })

    preview = {
        "operation": "MULTI_ACTION",
        "step_count": len(normalized_steps),
        "steps": [
            {"step_index": s["step_index"], "workflow": s["workflow"], "values": s["values"], "items": s["items"]}
            for s in normalized_steps
        ],
        "confirmation_required": True,
    }
    return _persist_pending_action(
        db,
        shop_id=shop_id,
        conversation_id=conversation_id,
        action_type="MULTI_ACTION",
        request_text=request_text,
        preview=preview,
        payload={"steps": normalized_steps},
    )


def confirm_multi_action_plan(
    db: Session,
    *,
    shop_id: int,
    current_user: dict,
    action_id: str,
    supplied_preview_hash: str,
) -> dict:
    """Execute multi-step operations atomically inside a single transaction."""
    action, prior = _lock_and_verify_action(
        db,
        shop_id=shop_id,
        action_id=action_id,
        action_type="MULTI_ACTION",
        supplied_preview_hash=supplied_preview_hash,
        subject="Multi-action plan",
    )
    if prior is not None:
        return prior
    assert action is not None

    from . import service as agent_service
    from . import tools as agent_tools

    steps = (action.payload or {}).get("steps") or []
    step_results: list[dict[str, Any]] = []
    created_invoice_id: int | None = None
    created_invoice_number: str | None = None
    last_customer_name: str | None = None
    last_customer_phone: str | None = None

    try:
        with db.begin_nested():
            for step in steps:
                wf = str(step.get("workflow") or "").lower()
                vals = dict(step.get("values") or {})
                items = list(step.get("items") or [])

                if wf == "create_invoice":
                    if vals.get("customer_name"):
                        last_customer_name = vals["customer_name"]
                    if vals.get("customer_phone"):
                        last_customer_phone = vals["customer_phone"]
                    bill_res = agent_tools.build_bill_from_fields(
                        db,
                        shop_id,
                        action.conversation_id,
                        {
                            "customer_name": vals.get("customer_name"),
                            "customer_phone": vals.get("customer_phone"),
                            "items": items,
                        },
                    )
                    if not bill_res.get("success"):
                        raise ValueError(bill_res.get("message") or "Invalid invoice step")
                    inv_exec = agent_service.confirm_invoice_action(
                        db,
                        shop_id=shop_id,
                        current_user=current_user,
                        action_id=bill_res["action_id"],
                        supplied_preview_hash=bill_res["preview_hash"],
                    )
                    created_invoice_id = inv_exec.get("invoice_id")
                    created_invoice_number = inv_exec.get("invoice_number")
                    step_results.append({"workflow": wf, "status": "completed", "result": inv_exec})

                elif wf == "invoice_payment":
                    target_inv_id = vals.get("invoice_id") or created_invoice_id
                    if not target_inv_id:
                        raise ValueError("Invoice ID is required for payment step")
                    pay_args = agent_tools.KhataPaymentPreviewArgs.model_validate({
                        "invoice_id": int(target_inv_id),
                        "amount": vals.get("amount"),
                        "payment_method": str(vals.get("payment_method") or "CASH").upper(),
                    })
                    pay_prep = agent_tools._prepare_khata_payment(
                        db, shop_id, action.conversation_id, f"MULTI:{action.id}:{step['step_index']}", pay_args
                    )
                    pay_exec = agent_service.confirm_khata_payment_action(
                        db,
                        shop_id=shop_id,
                        action_id=pay_prep["action_id"],
                        supplied_preview_hash=pay_prep["preview_hash"],
                    )
                    step_results.append({"workflow": wf, "status": "completed", "result": pay_exec})

                elif wf == "khata_ledger":
                    from .khata_actions import confirm_khata_ledger_movement, prepare_khata_ledger_movement
                    kh_prep = prepare_khata_ledger_movement(
                        db,
                        shop_id=shop_id,
                        conversation_id=action.conversation_id,
                        request_text=f"MULTI:{action.id}:{step['step_index']}",
                        operation=str(vals.get("operation") or "CREDIT").upper(),
                        customer_phone=vals.get("customer_phone") or last_customer_phone,
                        customer_name=vals.get("customer_name") or last_customer_name,
                        amount=vals.get("amount"),
                        description=vals.get("description"),
                    )
                    kh_exec = confirm_khata_ledger_movement(
                        db,
                        shop_id=shop_id,
                        action_id=kh_prep["action_id"],
                        supplied_preview_hash=kh_prep["preview_hash"],
                    )
                    step_results.append({"workflow": wf, "status": "completed", "result": kh_exec})

                elif wf == "inventory_stock":
                    from .inventory_actions import confirm_inventory_stock_movement, prepare_inventory_stock_movement
                    st_prep = prepare_inventory_stock_movement(
                        db,
                        shop_id=shop_id,
                        conversation_id=action.conversation_id,
                        request_text=f"MULTI:{action.id}:{step['step_index']}",
                        product_id=int(vals["product_id"]),
                        movement_type=str(vals.get("movement_type") or "IN").upper(),
                        quantity=vals.get("quantity"),
                        reason=vals.get("reason"),
                    )
                    st_exec = confirm_inventory_stock_movement(
                        db,
                        shop_id=shop_id,
                        action_id=st_prep["action_id"],
                        supplied_preview_hash=st_prep["preview_hash"],
                    )
                    step_results.append({"workflow": wf, "status": "completed", "result": st_exec})

                elif wf == "create_expense":
                    exp_prep = prepare_create_expense(
                        db,
                        shop_id=shop_id,
                        conversation_id=action.conversation_id,
                        request_text=f"MULTI:{action.id}:{step['step_index']}",
                        category=vals.get("category") or "",
                        amount=vals.get("amount"),
                        description=vals.get("description"),
                        payment_method=vals.get("payment_method") or "CASH",
                        expense_date=vals.get("expense_date"),
                    )
                    exp_exec = confirm_create_expense(
                        db,
                        shop_id=shop_id,
                        action_id=exp_prep["action_id"],
                        supplied_preview_hash=exp_prep["preview_hash"],
                    )
                    step_results.append({"workflow": wf, "status": "completed", "result": exp_exec})

                elif wf == "create_product":
                    pr_prep = prepare_create_product(
                        db,
                        shop_id=shop_id,
                        conversation_id=action.conversation_id,
                        request_text=f"MULTI:{action.id}:{step['step_index']}",
                        product_name=vals.get("product_name") or "",
                        unit_price=vals.get("unit_price"),
                        purchase_price=vals.get("purchase_price"),
                        current_stock=vals.get("current_stock"),
                        min_stock=vals.get("min_stock"),
                        unit=vals.get("unit"),
                        category=vals.get("category"),
                        sku=vals.get("sku"),
                    )
                    pr_exec = confirm_create_product(
                        db,
                        shop_id=shop_id,
                        action_id=pr_prep["action_id"],
                        supplied_preview_hash=pr_prep["preview_hash"],
                    )
                    step_results.append({"workflow": wf, "status": "completed", "result": pr_exec})

                elif wf == "update_product":
                    product_prep = prepare_update_product(
                        db,
                        shop_id=shop_id,
                        conversation_id=action.conversation_id,
                        request_text=f"MULTI:{action.id}:{step['step_index']}",
                        product_id=int(vals["product_id"]),
                        product_name=vals.get("product_name"),
                        unit_price=vals.get("unit_price"),
                        purchase_price=vals.get("purchase_price"),
                        min_stock=vals.get("min_stock"),
                        unit=vals.get("unit"),
                        category=vals.get("category"),
                    )
                    product_exec = confirm_update_product(
                        db,
                        shop_id=shop_id,
                        action_id=product_prep["action_id"],
                        supplied_preview_hash=product_prep["preview_hash"],
                    )
                    step_results.append({"workflow": wf, "status": "completed", "result": product_exec})

                elif wf == "create_customer":
                    cu_prep = prepare_create_customer(
                        db,
                        shop_id=shop_id,
                        conversation_id=action.conversation_id,
                        request_text=f"MULTI:{action.id}:{step['step_index']}",
                        customer_name=vals.get("customer_name") or "",
                        phone=vals.get("phone") or "",
                        email=vals.get("email"),
                        address=vals.get("address"),
                    )
                    cu_exec = confirm_create_customer(
                        db,
                        shop_id=shop_id,
                        action_id=cu_prep["action_id"],
                        supplied_preview_hash=cu_prep["preview_hash"],
                    )
                    step_results.append({"workflow": wf, "status": "completed", "result": cu_exec})
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)[:300] or "Multi-action execution failed and was rolled back.") from exc

    result = {
        "success": True,
        "action_id": action.id,
        "invoice_id": created_invoice_id,
        "invoice_number": created_invoice_number,
        "steps": step_results,
        "message": f"Completed {len(step_results)} action(s) in one atomic transaction.",
    }
    return _finish_action(db, action, result)
