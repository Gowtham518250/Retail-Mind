"""Universal Agent Draft, Validation & Execution Engine.

Supports all Retail Mind agent workflows with:
- Unified draft schema (draft_id, workflow, status, fields, missing_fields,
  ambiguous_fields, validation_errors, requires_confirmation, created_at, expires_at)
- Field-level states: valid | missing | needs_check | ambiguous | invalid | optional
- Persistent shop-scoped storage (AgentDraft + AgentDraftAudit)
- Separate create -> update -> validate -> approve -> execute -> cancel lifecycle
- Idempotent execution & duplicate-submission protection
- Backward compatibility with build_draft_for_tool() and submit_draft()
"""
from __future__ import annotations

import difflib
import hashlib
import json
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import func
from sqlalchemy.orm import Session

from models import (
    AgentDraft,
    AgentDraftAudit,
    AgentPendingAction,
    Customer,
    Invoice,
    InvoiceStatus,
    KhataBalance,
    OnlineOrder,
    Product,
    PurchaseOrder,
    Worker,
)

IST = ZoneInfo("Asia/Kolkata")
_MAX_OPTIONS = 200
_DEFAULT_DRAFT_TTL_HOURS = 24
_INDIAN_MOBILE_RE = re.compile(r"^[6-9]\d{9}$")

WORKFLOW_TO_DRAFT_TYPE = {
    "create_invoice": "CREATE_INVOICE",
    "update_invoice": "UPDATE_INVOICE",
    "cancel_invoice": "CANCEL_INVOICE",
    "invoice_payment": "INVOICE_PAYMENT",
    "khata_ledger": "KHATA_LEDGER",
    "create_product": "CREATE_PRODUCT",
    "create_worker": "CREATE_WORKER",
    "update_product": "UPDATE_PRODUCT",
    "delete_product": "DELETE_PRODUCT",
    "inventory_stock": "INVENTORY_STOCK",
    "create_customer": "CREATE_CUSTOMER",
    "update_customer": "UPDATE_CUSTOMER",
    "create_purchase_order": "CREATE_PURCHASE_ORDER",
    "receive_purchase_order": "RECEIVE_PURCHASE_ORDER",
    "cancel_purchase_order": "CANCEL_PURCHASE_ORDER",
    "create_expense": "CREATE_EXPENSE",
    "attendance_record": "ATTENDANCE_RECORD",
    "order_transition": "ORDER_TRANSITION",
    "multi_action": "MULTI_ACTION",
}
DRAFT_TYPE_TO_WORKFLOW = {v: k for k, v in WORKFLOW_TO_DRAFT_TYPE.items()}
DRAFT_TYPE_TO_WORKFLOW["KHATA_PAYMENT"] = "invoice_payment"
DRAFT_TYPE_TO_WORKFLOW["KHATA_LEDGER_MOVEMENT"] = "khata_ledger"
DRAFT_TYPE_TO_WORKFLOW["INVENTORY_STOCK_MOVEMENT"] = "inventory_stock"


class DraftError(Exception):
    """A user-correctable problem with submitted draft values."""

    def __init__(self, message: str, field_errors: Optional[dict] = None):
        super().__init__(message)
        self.message = message
        self.field_errors = field_errors or {}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso_utc(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat().replace("+00:00", "Z")


def _clean(value: Any, limit: int = 200) -> Optional[str]:
    text = " ".join(str(value or "").split())[:limit]
    return text or None


def _positive_decimal(value: Any, maximum: Decimal) -> Optional[Decimal]:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not number.is_finite() or number <= 0 or number > maximum:
        return None
    return number


def _non_negative_decimal(value: Any, maximum: Decimal) -> Optional[Decimal]:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not number.is_finite() or number < 0 or number > maximum:
        return None
    return number


def _num_str(value: Optional[Decimal]) -> Optional[str]:
    return None if value is None else format(value.normalize(), "f")


def _json_safe(value: Any) -> Any:
    """Convert rich Python values to JSON-compatible values for draft JSON columns."""
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, Enum):
        return _json_safe(value.value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _normalize_phone(value: Any) -> Optional[str]:
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits if _INDIAN_MOBILE_RE.match(digits) else None


def _field(
    key: str,
    label: str,
    ftype: str,
    *,
    required: bool = True,
    value: Any = None,
    options: Optional[list] = None,
    candidates: Optional[list] = None,
    hint: Optional[str] = None,
    error: Optional[str] = None,
    state: Optional[str] = None,
) -> dict:
    has_val = value is not None and str(value).strip() != ""
    if state is None:
        if error:
            state = "invalid"
        elif candidates and len(candidates) > 1:
            state = "ambiguous"
        elif has_val:
            state = "valid"
        elif required:
            state = "missing"
        else:
            state = "optional"

    field: dict[str, Any] = {
        "key": key,
        "label": label,
        "type": ftype,  # text | phone | number | money | date | select | multiline
        "required": required,
        "value": value,
        "state": state,
    }
    if options is not None:
        field["options"] = options
    if candidates is not None:
        field["candidates"] = candidates
    if hint:
        field["hint"] = hint
    if error:
        field["error"] = error
    return field


def _select_value(value: Any, options: list[dict]) -> Optional[str]:
    text = str(value if value is not None else "").strip()
    return text if any(o["value"] == text for o in options) else None


def _draft(
    draft_type: str,
    title: str,
    fields: list[dict],
    note: Optional[str] = None,
    *,
    items: Optional[list[dict]] = None,
    steps: Optional[list[dict]] = None,
    extra_errors: Optional[list[dict]] = None,
    requires_confirmation: bool = True,
) -> dict:
    missing: list[str] = []
    ambiguous: list[dict[str, Any]] = []
    validation_errors: list[dict[str, Any]] = list(extra_errors or [])

    for f in fields:
        st = f.get("state")
        if st == "missing" or (
            f.get("required") and (f.get("value") is None or str(f.get("value")).strip() == "")
        ):
            if f["key"] not in missing:
                missing.append(f["key"])
        if st in {"ambiguous", "needs_check"}:
            ambiguous.append({
                "field": f["key"],
                "label": f["label"],
                "state": st,
                "candidates": f.get("candidates") or [],
                "message": f.get("hint") or f"Multiple matches found for {f['label']}.",
            })
        if st == "invalid" or f.get("error"):
            validation_errors.append({
                "field": f["key"],
                "label": f["label"],
                "message": f.get("error") or f"Invalid {f['label']}.",
            })

    if items is not None:
        if not items:
            missing.append("items")
        else:
            for idx, item in enumerate(items):
                if not isinstance(item, dict):
                    continue
                for mkey in item.get("missing") or []:
                    key_path = f"items.{idx}.{mkey}"
                    if mkey not in missing:
                        missing.append(mkey)
                    if key_path not in missing and mkey not in {"product_name", "quantity", "unit_price"}:
                        missing.append(key_path)
                if item.get("candidates") and len(item["candidates"]) > 1:
                    ambiguous.append({
                        "field": f"items.{idx}.product_name",
                        "label": f"Item {idx + 1}",
                        "state": "needs_check",
                        "candidates": item["candidates"],
                        "message": f"Multiple catalogue items match '{item.get('product_name')}'.",
                    })

    status = "needs_input" if (missing or ambiguous or validation_errors) else "ready"
    workflow = DRAFT_TYPE_TO_WORKFLOW.get(draft_type, draft_type.lower())
    payload: dict[str, Any] = {
        "workflow": workflow,
        "draft_type": draft_type,
        "title": title,
        "note": note,
        "status": status,
        "fields": fields,
        "missing_fields": missing,
        "ambiguous_fields": ambiguous,
        "validation_errors": validation_errors,
        "requires_confirmation": requires_confirmation,
    }
    if items is not None:
        payload["items"] = items
    if steps is not None:
        payload["steps"] = steps
    return payload


_TITLE_RE = re.compile(r"^(?:mr|mrs|ms|miss|shri|sri|smt)\.?\s+", re.IGNORECASE)
_HONORIFIC_WORDS = {"ji", "sir", "madam", "bhai", "bhaiya"}


def _name_key(value: Any) -> str:
    """Lower-case, title-free, punctuation-free key used to compare spoken names."""
    text = _TITLE_RE.sub("", " ".join(str(value or "").split()))
    words = [w for w in re.sub(r"[^\w\s]", " ", text.casefold()).split() if w not in _HONORIFIC_WORDS]
    return " ".join(words)


def _like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _rank_by_name(rows: list, key: str, name_index: int = 1) -> list:
    def rank(row) -> tuple:
        candidate = _name_key(row[name_index])
        return (0 if candidate == key else 1 if candidate.startswith(key + " ") else 2, candidate)
    return sorted(rows, key=rank)


def _match_customers_by_name(db: Session, shop_id: int, name: Optional[str]) -> list[dict]:
    """Find saved customers for a spoken name: all-words match first, then a fuzzy
    fallback so speech-to-text spelling drift ("Ramesh"/"Ramesh") still resolves."""
    clean_name = _clean(name, 100)
    key = _name_key(clean_name)
    if not key:
        return []
    base = db.query(Customer.id, Customer.customer_name, Customer.phone).filter(
        Customer.user_id == shop_id, Customer.is_active.is_(True)
    )
    query = base
    for token in key.split()[:4]:
        query = query.filter(
            func.lower(Customer.customer_name).like(f"%{_like_escape(token)}%", escape="\\")
        )
    rows = _rank_by_name(query.order_by(Customer.id.asc()).limit(10).all(), key)
    fuzzy = False
    if not rows:
        fuzzy = True
        pool = base.order_by(Customer.id.asc()).limit(1000).all()
        scored = []
        for row in pool:
            ratio = difflib.SequenceMatcher(None, key, _name_key(row[1])).ratio()
            if ratio >= 0.78:
                scored.append((ratio, row))
        scored.sort(key=lambda pair: -pair[0])
        rows = [row for _, row in scored[:5]]
    return [
        {
            "value": str(r[2] or r[0]),
            "customer_id": int(r[0]),
            "customer_name": r[1],
            "customer_phone": r[2],
            "label": f"{r[1]} ({r[2] or 'no phone'})",
            "fuzzy": fuzzy,
        }
        for r in rows
    ]


def _resolve_customer_for_draft(
    db: Session, shop_id: int, name: Optional[str], phone: Optional[str]
) -> dict:
    """Fill the missing half of (name, phone) from the saved customer list.

    Only a single unambiguous saved customer is auto-selected; several matches are
    returned as candidates for the owner to choose, and nothing is guessed.
    """
    out: dict[str, Any] = {"name": name, "phone": phone, "candidates": [], "matched": False}
    if phone and not name:
        saved = db.query(Customer.customer_name).filter(
            Customer.user_id == shop_id, Customer.is_active.is_(True), Customer.phone == phone
        ).first()
        if saved and saved[0]:
            out.update(name=str(saved[0]).strip(), matched=True)
        return out
    if name and not phone:
        candidates = _match_customers_by_name(db, shop_id, name)
        key = _name_key(name)
        exact = [c for c in candidates if _name_key(c["customer_name"]) == key]
        chosen = exact[0] if len(exact) == 1 else (candidates[0] if len(candidates) == 1 else None)
        if chosen is not None and chosen.get("fuzzy"):
            # A spelling-drift guess is only a suggestion; never auto-select it.
            out["candidates"] = candidates
            out["suggestion"] = True
        elif chosen is not None:
            out.update(
                name=str(chosen["customer_name"]).strip(),
                phone=_normalize_phone(chosen["customer_phone"]) or None,
                matched=True,
            )
        else:
            out["candidates"] = candidates
    return out


def _match_suppliers_by_name(db: Session, shop_id: int, name: Optional[str]) -> list[dict]:
    """Suppliers the shop has already ordered from, matched to a spoken name."""
    key = _name_key(_clean(name, 100))
    if not key:
        return []
    rows = (
        db.query(PurchaseOrder.supplier_name)
        .filter(PurchaseOrder.shop_id == shop_id)
        .group_by(PurchaseOrder.supplier_name)
        .order_by(func.max(PurchaseOrder.id).desc())
        .limit(300)
        .all()
    )
    scored = []
    for (supplier,) in rows:
        candidate = _name_key(supplier)
        if not candidate:
            continue
        if candidate == key:
            ratio = 1.0
        elif all(tok in candidate.split() for tok in key.split()):
            ratio = 0.9
        else:
            ratio = difflib.SequenceMatcher(None, key, candidate).ratio()
        if ratio >= 0.78:
            scored.append((ratio, supplier))
    scored.sort(key=lambda pair: -pair[0])
    return [{"value": s_, "label": s_, "score": round(r_, 2)} for r_, s_ in scored[:5]]


def _match_products_by_name(db: Session, shop_id: int, name: Optional[str]) -> list[dict]:
    clean_name = _clean(name, 120)
    key = _name_key(clean_name)
    if not key:
        return []
    query = db.query(
        Product.id, Product.product_name, Product.unit_price, Product.current_stock,
        Product.unit, Product.purchase_price,
    ).filter(Product.user_id == shop_id, Product.is_active.is_(True))
    for token in key.split()[:4]:
        query = query.filter(
            func.lower(Product.product_name).like(f"%{_like_escape(token)}%", escape="\\")
        )
    rows = _rank_by_name(query.order_by(Product.id.asc()).limit(10).all(), key)
    return [
        {
            "value": str(r[0]),
            "product_id": int(r[0]),
            "product_name": r[1],
            "unit_price": float(r[2] or 0),
            "current_stock": float(r[3] or 0),
            "unit": r[4] or "pcs",
            "purchase_price": float(r[5] or 0),
            "label": f"{r[1]} · ₹{float(r[2] or 0):.2f}/{r[4] or 'pcs'} (stock {float(r[3] or 0):g})",
        }
        for r in rows
    ]


def _single_product_match(candidates: list[dict], spoken: str) -> Optional[dict]:
    """One clear product: the only match, or the only exact-name match."""
    if len(candidates) == 1:
        return candidates[0]
    key = _name_key(spoken)
    exact = [c for c in candidates if _name_key(c["product_name"]) == key]
    return exact[0] if len(exact) == 1 else None


# --------------------------------------------------------------------------- builders
def _khata_ledger_draft(db: Session, shop_id: int, args: dict) -> dict:
    operations = [
        {"value": "CREDIT", "label": "Customer took on credit (Khata)"},
        {"value": "REPAYMENT", "label": "Customer paid back"},
    ]
    raw_phone = _clean(args.get("customer_phone"), 20)
    phone = _normalize_phone(raw_phone) if raw_phone else None
    phone_err = "Enter a valid 10-digit mobile number starting with 6-9." if (raw_phone and not phone) else None

    raw_amount = args.get("amount")
    amount = _positive_decimal(raw_amount, Decimal("100000000"))
    amount_err = (
        "Enter a valid positive amount."
        if (raw_amount is not None and str(raw_amount).strip() != "" and amount is None)
        else None
    )
    name = _clean(args.get("customer_name"), 100)
    candidates = _match_customers_by_name(db, shop_id, name) if (name and not phone) else []
    name_state = "ambiguous" if len(candidates) > 1 else None
    name_hint = (
        f"Multiple customers match '{name}'. Select one or enter their phone."
        if len(candidates) > 1
        else "Name or phone is required"
    )

    fields = [
        _field(
            "operation",
            "Type",
            "select",
            value=_select_value(str(args.get("operation") or "").upper(), operations),
            options=operations,
        ),
        _field(
            "customer_name",
            "Customer name",
            "text",
            required=not phone,
            value=name,
            candidates=candidates if len(candidates) > 1 else None,
            state=name_state,
            hint=name_hint,
        ),
        _field(
            "customer_phone",
            "Customer phone",
            "phone",
            required=not name or len(candidates) > 1,
            value=phone or raw_phone,
            error=phone_err,
        ),
        _field("amount", "Amount", "money", value=_num_str(amount), error=amount_err),
        _field("description", "Note (optional)", "text", required=False, value=_clean(args.get("description"), 180)),
    ]
    return _draft("KHATA_LEDGER", "Khata entry", fields)


def _inventory_draft(db: Session, shop_id: int, args: dict) -> dict:
    rows = (
        db.query(Product.id, Product.product_name, Product.current_stock, Product.unit)
        .filter(Product.user_id == shop_id, Product.is_active.is_(True))
        .order_by(Product.product_name.asc())
        .limit(_MAX_OPTIONS)
        .all()
    )
    products = [
        {
            "value": str(row[0]),
            "label": f"{row[1]} (stock {format(Decimal(str(row[2] or 0)).normalize(), 'f')} {row[3] or 'pcs'})",
        }
        for row in rows
    ]
    movements = [
        {"value": "IN", "label": "Stock received (add)"},
        {"value": "OUT", "label": "Stock removed (reduce)"},
        {"value": "ADJUSTMENT", "label": "Set exact count"},
    ]
    movement = _select_value(str(args.get("movement_type") or "").upper(), movements)
    raw_qty = args.get("quantity")
    quantity = _positive_decimal(raw_qty, Decimal("100000000"))
    if quantity is None and movement == "ADJUSTMENT" and str(raw_qty) == "0":
        quantity = Decimal("0")
    qty_err = (
        "Enter a valid quantity."
        if (raw_qty is not None and str(raw_qty).strip() != "" and quantity is None)
        else None
    )

    selected_pid = _select_value(args.get("product_id"), products)
    candidates = None
    prod_state = None
    prod_hint = None if len(products) < _MAX_OPTIONS else "Showing the first 200 products"
    if not selected_pid and args.get("product_name"):
        matches = _match_products_by_name(db, shop_id, args.get("product_name"))
        if len(matches) == 1:
            selected_pid = matches[0]["value"]
        elif len(matches) > 1:
            candidates = matches
            prod_state = "needs_check"
            prod_hint = f"Multiple products match '{args.get('product_name')}'. Please choose one."

    fields = [
        _field(
            "product_id",
            "Product",
            "select",
            value=selected_pid,
            options=products,
            candidates=candidates,
            state=prod_state,
            hint=prod_hint,
        ),
        _field("movement_type", "What changed", "select", value=movement, options=movements),
        _field("quantity", "Quantity", "number", value=_num_str(quantity), error=qty_err),
        _field("reason", "Reason (optional)", "text", required=False, value=_clean(args.get("reason"), 180)),
    ]
    return _draft("INVENTORY_STOCK", "Stock update", fields)


def _attendance_draft(db: Session, shop_id: int, args: dict) -> dict:
    rows = (
        db.query(Worker.id, Worker.name)
        .filter(Worker.shopkeeper_id == shop_id)
        .order_by(Worker.name.asc())
        .limit(_MAX_OPTIONS)
        .all()
    )
    workers = [{"value": str(r[0]), "label": str(r[1] or "Employee")} for r in rows]
    statuses = [
        {"value": s, "label": s.replace("_", " ").title()}
        for s in ("PRESENT", "ABSENT", "LEAVE", "HALF_DAY", "LATE")
    ]
    status = _select_value(str(args.get("status") or "").upper().replace("-", "_"), statuses)
    date_value = _clean(args.get("attendance_date"), 10)
    try:
        date_value = datetime.strptime(date_value or "", "%Y-%m-%d").date().isoformat()
    except ValueError:
        date_value = datetime.now(IST).date().isoformat()
    fields = [
        _field("worker_id", "Employee", "select", value=_select_value(args.get("worker_id"), workers), options=workers),
        _field("attendance_date", "Date", "date", value=date_value),
        _field("status", "Status", "select", value=status, options=statuses),
        _field("notes", "Note (optional)", "text", required=False, value=_clean(args.get("notes"), 500)),
    ]
    return _draft("ATTENDANCE_RECORD", "Attendance", fields)


def _order_transition_draft(db: Session, shop_id: int, args: dict) -> dict:
    rows = (
        db.query(OnlineOrder.id, OnlineOrder.total_amount, OnlineOrder.order_status)
        .filter(OnlineOrder.shop_id == shop_id)
        .order_by(OnlineOrder.id.desc())
        .limit(60)
        .all()
    )
    orders = []
    for order_id, total, status in rows:
        status_text = str(getattr(status, "value", status) or "").upper()
        if status_text in {"PENDING", "ACCEPTED"}:
            orders.append({
                "value": str(order_id),
                "label": f"Order #{order_id} · ₹{Decimal(str(total or 0)):.2f} · {status_text.title()}",
            })
    actions = [
        {"value": "ACCEPT", "label": "Accept"},
        {"value": "DISPATCH", "label": "Mark dispatched"},
        {"value": "REJECT", "label": "Reject"},
    ]
    fields = [
        _field("order_id", "Online order", "select", value=_select_value(args.get("order_id"), orders), options=orders),
        _field("action", "Action", "select", value=_select_value(str(args.get("action") or "").upper(), actions), options=actions),
    ]
    note = None if orders else "There are no pending or accepted online orders."
    return _draft("ORDER_TRANSITION", "Online order", fields, note)


def _invoice_payment_draft(db: Session, shop_id: int, args: dict) -> dict:
    rows = (
        db.query(Invoice.id, Invoice.invoice_number, Invoice.customer_name, Invoice.total_amount, Invoice.paid_amount)
        .filter(
            Invoice.user_id == shop_id,
            Invoice.status.notin_([InvoiceStatus.CANCELLED, InvoiceStatus.DRAFT]),
        )
        .order_by(Invoice.id.desc())
        .limit(150)
        .all()
    )
    invoices = []
    for inv_id, number, customer, total, paid in rows:
        due = Decimal(str(total or 0)) - Decimal(str(paid or 0))
        if due > Decimal("0.01"):
            invoices.append({
                "value": str(inv_id),
                "label": f"{number} · {customer or 'Customer'} · due ₹{due:.2f}",
            })
        if len(invoices) >= 50:
            break
    methods = [{"value": m, "label": m.title()} for m in ("CASH", "UPI", "CARD", "TRANSFER")]
    raw_amount = args.get("amount")
    amount = _positive_decimal(raw_amount, Decimal("100000000"))
    amount_err = (
        "Enter a valid positive payment amount."
        if (raw_amount is not None and str(raw_amount).strip() != "" and amount is None)
        else None
    )
    fields = [
        _field("invoice_id", "Invoice", "select", value=_select_value(args.get("invoice_id"), invoices), options=invoices),
        _field("amount", "Amount received", "money", value=_num_str(amount), error=amount_err),
        _field(
            "payment_method",
            "Paid by",
            "select",
            value=_select_value(str(args.get("payment_method") or "CASH").upper(), methods) or "CASH",
            options=methods,
        ),
    ]
    note = None if invoices else "There are no unpaid invoices."
    return _draft("INVOICE_PAYMENT", "Invoice payment", fields, note)


def _invoice_update_draft(db: Session, shop_id: int, args: dict) -> dict:
    rows = (
        db.query(Invoice.id, Invoice.invoice_number, Invoice.customer_name, Invoice.total_amount)
        .filter(Invoice.user_id == shop_id, Invoice.status != InvoiceStatus.CANCELLED)
        .order_by(Invoice.id.desc())
        .limit(80)
        .all()
    )
    invoices = [
        {"value": str(r[0]), "label": f"{r[1]} · {r[2] or 'Walk-in'} · ₹{float(r[3] or 0):.2f}"}
        for r in rows
    ]
    statuses = [{"value": s, "label": s.title()} for s in ("DRAFT", "SENT")]
    raw_phone = _clean(args.get("customer_phone"), 20)
    phone = _normalize_phone(raw_phone) if raw_phone else None
    phone_err = "Enter a valid 10-digit mobile number starting with 6-9." if (raw_phone and not phone) else None
    fields = [
        _field("invoice_id", "Invoice", "select", value=_select_value(args.get("invoice_id"), invoices), options=invoices),
        _field("customer_name", "Customer name", "text", required=False, value=_clean(args.get("customer_name"), 100)),
        _field("customer_phone", "Customer phone", "phone", required=True, value=phone or raw_phone, error=phone_err),
        _field("status", "Invoice status", "select", required=False, value=_select_value(str(args.get("status") or "").upper(), statuses), options=statuses),
        _field("notes", "Notes", "multiline", required=False, value=_clean(args.get("notes"), 500)),
    ]
    return _draft("UPDATE_INVOICE", "Update invoice", fields)


def _invoice_cancel_draft(db: Session, shop_id: int, args: dict) -> dict:
    rows = (
        db.query(Invoice.id, Invoice.invoice_number, Invoice.customer_name, Invoice.total_amount)
        .filter(Invoice.user_id == shop_id, Invoice.status != InvoiceStatus.CANCELLED)
        .order_by(Invoice.id.desc())
        .limit(80)
        .all()
    )
    invoices = [
        {"value": str(r[0]), "label": f"{r[1]} · {r[2] or 'Walk-in'} · ₹{float(r[3] or 0):.2f}"}
        for r in rows
    ]
    fields = [
        _field("invoice_id", "Invoice to cancel", "select", value=_select_value(args.get("invoice_id"), invoices), options=invoices),
        _field("reason", "Reason (optional)", "text", required=False, value=_clean(args.get("reason"), 200)),
    ]
    return _draft(
        "CANCEL_INVOICE",
        "Cancel invoice",
        fields,
        note="Cancelling restores product stock and removes recorded income.",
    )


def _create_product_draft(db: Session, shop_id: int, args: dict) -> dict:
    units = [{"value": u, "label": u} for u in ("pcs", "kg", "g", "L", "ml", "pack", "box", "dozen")]
    raw_price = args.get("unit_price")
    sell_price = _positive_decimal(raw_price, Decimal("10000000"))
    sell_err = "Enter a valid selling price." if (raw_price is not None and str(raw_price).strip() != "" and sell_price is None) else None

    raw_cost = args.get("purchase_price")
    cost_price = _non_negative_decimal(raw_cost, Decimal("10000000")) if raw_cost is not None else None
    cost_err = "Enter a valid purchase price." if (raw_cost is not None and str(raw_cost).strip() != "" and cost_price is None) else None

    raw_stock = args.get("current_stock")
    stock = _non_negative_decimal(raw_stock, Decimal("100000000")) if raw_stock is not None else Decimal("0")
    fields = [
        _field("product_name", "Product name", "text", value=_clean(args.get("product_name"), 120)),
        _field("unit_price", "Selling price", "money", value=_num_str(sell_price), error=sell_err),
        _field("purchase_price", "Purchase price (optional)", "money", required=False, value=_num_str(cost_price), error=cost_err),
        _field("current_stock", "Opening stock", "number", required=False, value=_num_str(stock)),
        _field("min_stock", "Min stock alert", "number", required=False, value=_num_str(_non_negative_decimal(args.get("min_stock"), Decimal("1000000")) or Decimal("5"))),
        _field("unit", "Unit", "select", required=False, value=_select_value(args.get("unit") or "pcs", units) or "pcs", options=units),
        _field("category", "Category", "text", required=False, value=_clean(args.get("category"), 60) or "General"),
        _field("sku", "SKU (optional)", "text", required=False, value=_clean(args.get("sku"), 40)),
    ]
    return _draft("CREATE_PRODUCT", "New product", fields)


def _update_product_draft(db: Session, shop_id: int, args: dict) -> dict:
    rows = (
        db.query(Product.id, Product.product_name, Product.unit_price, Product.unit)
        .filter(Product.user_id == shop_id, Product.is_active.is_(True))
        .order_by(Product.product_name.asc())
        .limit(_MAX_OPTIONS)
        .all()
    )
    products = [{"value": str(r[0]), "label": f"{r[1]} · ₹{float(r[2] or 0):.2f}/{r[3] or 'pcs'}"} for r in rows]
    selected_pid = _select_value(args.get("product_id"), products)
    candidates = None
    prod_state = None
    if not selected_pid and args.get("product_name"):
        matches = _match_products_by_name(db, shop_id, args.get("product_name"))
        if len(matches) == 1:
            selected_pid = matches[0]["value"]
        elif len(matches) > 1:
            candidates = matches
            prod_state = "needs_check"

    raw_price = args.get("unit_price")
    sell_price = _positive_decimal(raw_price, Decimal("10000000")) if raw_price is not None else None
    sell_err = "Enter a valid selling price." if (raw_price is not None and str(raw_price).strip() != "" and sell_price is None) else None

    raw_cost = args.get("purchase_price")
    cost_price = _non_negative_decimal(raw_cost, Decimal("10000000")) if raw_cost is not None else None
    cost_err = "Enter a valid purchase price." if (raw_cost is not None and str(raw_cost).strip() != "" and cost_price is None) else None

    fields = [
        _field("product_id", "Product", "select", value=selected_pid, options=products, candidates=candidates, state=prod_state),
        _field("product_name", "New product name (optional)", "text", required=False, value=_clean(args.get("new_name"), 120)),
        _field("unit_price", "New selling price", "money", required=False, value=_num_str(sell_price), error=sell_err),
        _field("purchase_price", "New purchase price", "money", required=False, value=_num_str(cost_price), error=cost_err),
        _field("min_stock", "Min stock alert", "number", required=False, value=_num_str(_non_negative_decimal(args.get("min_stock"), Decimal("1000000")))),
        _field("category", "Category", "text", required=False, value=_clean(args.get("category"), 60)),
    ]
    return _draft("UPDATE_PRODUCT", "Update product", fields)


def _delete_product_draft(db: Session, shop_id: int, args: dict) -> dict:
    rows = (
        db.query(Product.id, Product.product_name, Product.current_stock, Product.unit)
        .filter(Product.user_id == shop_id, Product.is_active.is_(True))
        .order_by(Product.product_name.asc())
        .limit(_MAX_OPTIONS)
        .all()
    )
    products = [{"value": str(r[0]), "label": f"{r[1]} (stock {float(r[2] or 0):g} {r[3] or 'pcs'})"} for r in rows]
    fields = [
        _field("product_id", "Product to archive", "select", value=_select_value(args.get("product_id"), products), options=products),
    ]
    return _draft("DELETE_PRODUCT", "Archive product", fields, note="Archives the product from active inventory.")


def _create_customer_draft(db: Session, shop_id: int, args: dict) -> dict:
    raw_phone = _clean(args.get("phone") or args.get("customer_phone"), 20)
    phone = _normalize_phone(raw_phone) if raw_phone else None
    phone_err = "Enter a valid 10-digit mobile number starting with 6-9." if (raw_phone and not phone) else None
    name = _clean(args.get("customer_name") or args.get("name"), 100)
    name_err = "Customer name cannot contain digits." if (name and re.search(r"\d", name)) else None
    fields = [
        _field("customer_name", "Customer name", "text", value=name, error=name_err),
        _field("phone", "Phone number", "phone", value=phone or raw_phone, error=phone_err),
        _field("email", "Email (optional)", "text", required=False, value=_clean(args.get("email"), 120)),
        _field("address", "Address (optional)", "multiline", required=False, value=_clean(args.get("address"), 250)),
    ]
    return _draft("CREATE_CUSTOMER", "New customer", fields)


def _create_worker_draft(db: Session, shop_id: int, args: dict) -> dict:
    name = _clean(args.get("name") or args.get("worker_name"), 100)
    name_error = "Worker name cannot contain numbers." if name and re.search(r"\d", name) else None
    salary = _non_negative_decimal(args.get("salary"), Decimal("99999999.99"))
    salary_error = (
        "Enter a valid non-negative monthly salary."
        if args.get("salary") is not None and salary is None else None
    )
    raw_phone = _clean(args.get("phone"), 20)
    phone = _normalize_phone(raw_phone) if raw_phone else None
    phone_error = "Enter a valid 10-digit mobile number starting with 6-9." if raw_phone and not phone else None
    fields = [
        _field("name", "Worker name", "text", value=name, error=name_error),
        _field("salary", "Monthly salary", "money", value=float(salary) if salary is not None else None, error=salary_error),
        _field("phone", "Phone (optional)", "phone", required=False, value=phone or raw_phone, error=phone_error),
        _field("position", "Position", "text", required=False, value=_clean(args.get("position"), 100) or "Staff"),
        _field("assigned_work", "Assigned work (optional)", "text", required=False, value=_clean(args.get("assigned_work"), 200)),
        _field("address", "Address (optional)", "multiline", required=False, value=_clean(args.get("address"), 250)),
    ]
    return _draft(
        "CREATE_WORKER", "New worker", fields,
        note="A worker is created only after owner confirmation with a separate 4-digit attendance PIN. Do not enter the PIN in chat or draft fields.",
    )


def _update_customer_draft(db: Session, shop_id: int, args: dict) -> dict:
    rows = (
        db.query(Customer.id, Customer.customer_name, Customer.phone)
        .filter(Customer.user_id == shop_id, Customer.is_active.is_(True))
        .order_by(Customer.customer_name.asc())
        .limit(_MAX_OPTIONS)
        .all()
    )
    customers = [{"value": str(r[0]), "label": f"{r[1]} ({r[2]})"} for r in rows]
    raw_phone = _clean(args.get("phone"), 20)
    phone = _normalize_phone(raw_phone) if raw_phone else None
    phone_err = "Enter a valid 10-digit mobile number starting with 6-9." if (raw_phone and not phone) else None
    fields = [
        _field("customer_id", "Customer", "select", value=_select_value(args.get("customer_id"), customers), options=customers),
        _field("customer_name", "New name", "text", required=False, value=_clean(args.get("customer_name"), 100)),
        _field("phone", "New phone", "phone", required=False, value=phone or raw_phone, error=phone_err),
        _field("email", "Email", "text", required=False, value=_clean(args.get("email"), 120)),
        _field("address", "Address", "multiline", required=False, value=_clean(args.get("address"), 250)),
    ]
    return _draft("UPDATE_CUSTOMER", "Update customer", fields)


def _create_purchase_order_draft(db: Session, shop_id: int, args: dict) -> dict:
    raw_items = args.get("items") if isinstance(args.get("items"), list) else []
    items: list[dict] = []
    for row in raw_items[:30]:
        if not isinstance(row, dict):
            continue
        pname = _clean(row.get("product_name"), 120) or ""
        qty = _positive_decimal(row.get("quantity"), Decimal("100000"))
        cost = _positive_decimal(row.get("unit_cost"), Decimal("10000000"))
        product_id = None
        prod_candidates = _match_products_by_name(db, shop_id, pname) if pname else []
        chosen = _single_product_match(prod_candidates, pname)
        cost_source = None
        if chosen is not None:
            # Link the line to the saved product so receiving the PO restocks it.
            product_id = chosen["product_id"]
            pname = chosen["product_name"]
            if cost is None and chosen["purchase_price"] > 0:
                cost = _positive_decimal(chosen["purchase_price"], Decimal("10000000"))
                cost_source = "last_purchase_price"
        row_missing = []
        if not pname:
            row_missing.append("product_name")
        if qty is None:
            row_missing.append("quantity")
        if cost is None:
            row_missing.append("unit_cost")
        item = {
            "product_id": product_id,
            "product_name": pname,
            "quantity": float(qty) if qty is not None else None,
            "unit_cost": float(cost) if cost is not None else None,
            "missing": row_missing,
            "candidates": prod_candidates if (chosen is None and len(prod_candidates) > 1) else None,
        }
        if cost_source:
            item["cost_source"] = cost_source
        items.append(item)
    if not items:
        items.append({
            "product_id": None,
            "product_name": "",
            "quantity": None,
            "unit_cost": None,
            "missing": ["product_name", "quantity", "unit_cost"],
        })

    supplier = _clean(args.get("supplier_name"), 100)
    supplier_candidates: list[dict] = []
    supplier_hint = None
    if supplier:
        supplier_candidates = _match_suppliers_by_name(db, shop_id, supplier)
        key = _name_key(supplier)
        exact = [c for c in supplier_candidates if _name_key(c["value"]) == key]
        pick = exact[0] if len(exact) == 1 else (
            supplier_candidates[0]
            if len(supplier_candidates) == 1 and supplier_candidates[0].get("score", 0) >= 0.9
            else None
        )
        if pick is not None:
            supplier = pick["value"]
            supplier_hint = "Selected from your previous suppliers."
            supplier_candidates = []
        elif len(supplier_candidates) > 1:
            supplier_hint = "Multiple previous suppliers match this name."
        elif len(supplier_candidates) == 1:
            supplier_hint = f"Did you mean {supplier_candidates[0]['value']}?"
    fields = [
        _field(
            "supplier_name",
            "Supplier name",
            "text",
            value=supplier,
            candidates=supplier_candidates or None,
            hint=supplier_hint,
        ),
        _field("expected_delivery", "Expected delivery (optional)", "date", required=False, value=_clean(args.get("expected_delivery"), 10)),
    ]
    return _draft("CREATE_PURCHASE_ORDER", "Purchase order", fields, items=items)


def _receive_purchase_order_draft(db: Session, shop_id: int, args: dict) -> dict:
    rows = (
        db.query(PurchaseOrder.id, PurchaseOrder.supplier_name, PurchaseOrder.total_cost, PurchaseOrder.status)
        .filter(PurchaseOrder.shop_id == shop_id)
        .order_by(PurchaseOrder.id.desc())
        .limit(60)
        .all()
    )
    pos = []
    for po_id, supplier, total, st in rows:
        st_text = str(getattr(st, "value", st) or "").upper()
        if st_text not in {"DELIVERED", "CANCELLED"}:
            pos.append({"value": str(po_id), "label": f"PO #{po_id} · {supplier} · ₹{float(total or 0):.2f} ({st_text})"})
    fields = [
        _field("purchase_order_id", "Purchase order", "select", value=_select_value(args.get("purchase_order_id"), pos), options=pos),
    ]
    note = None if pos else "There are no open purchase orders to receive."
    return _draft("RECEIVE_PURCHASE_ORDER", "Receive purchase order", fields, note)


def _cancel_purchase_order_draft(db: Session, shop_id: int, args: dict) -> dict:
    rows = (
        db.query(PurchaseOrder.id, PurchaseOrder.supplier_name, PurchaseOrder.total_cost, PurchaseOrder.status)
        .filter(PurchaseOrder.shop_id == shop_id)
        .order_by(PurchaseOrder.id.desc())
        .limit(60)
        .all()
    )
    pos = []
    for po_id, supplier, total, st in rows:
        st_text = str(getattr(st, "value", st) or "").upper()
        if st_text not in {"DELIVERED", "CANCELLED"}:
            pos.append({"value": str(po_id), "label": f"PO #{po_id} · {supplier} · ₹{float(total or 0):.2f} ({st_text})"})
    fields = [
        _field("purchase_order_id", "Purchase order to cancel", "select", value=_select_value(args.get("purchase_order_id"), pos), options=pos),
    ]
    note = None if pos else "There are no open purchase orders to cancel."
    return _draft("CANCEL_PURCHASE_ORDER", "Cancel purchase order", fields, note)


def _create_expense_draft(db: Session, shop_id: int, args: dict) -> dict:
    categories = [
        {"value": c, "label": c}
        for c in ("Rent", "Electricity", "Transport", "Salary", "Supplies", "Maintenance", "Marketing", "Other")
    ]
    methods = [{"value": m, "label": m.title()} for m in ("CASH", "UPI", "CARD", "TRANSFER", "BANK")]
    raw_amount = args.get("amount")
    amount = _positive_decimal(raw_amount, Decimal("100000000"))
    amount_err = "Enter a valid expense amount." if (raw_amount is not None and str(raw_amount).strip() != "" and amount is None) else None
    cat_val = _clean(args.get("category"), 60)
    date_val = _clean(args.get("expense_date"), 10) or datetime.now(IST).date().isoformat()
    fields = [
        _field("category", "Category", "select", value=_select_value(cat_val, categories) or cat_val, options=categories),
        _field("amount", "Amount", "money", value=_num_str(amount), error=amount_err),
        _field("payment_method", "Paid via", "select", value=_select_value(str(args.get("payment_method") or "CASH").upper(), methods) or "CASH", options=methods),
        _field("expense_date", "Date", "date", value=date_val),
        _field("description", "Description (optional)", "text", required=False, value=_clean(args.get("description"), 250)),
    ]
    return _draft("CREATE_EXPENSE", "Record expense", fields)


def _create_invoice_draft(db: Session, shop_id: int, args: dict) -> dict:
    raw_phone = _clean(args.get("customer_phone"), 20)
    phone = _normalize_phone(raw_phone) if raw_phone else None
    phone_err = "Enter a valid 10-digit mobile number starting with 6-9." if (raw_phone and not phone) else None
    name = _clean(args.get("customer_name"), 100)
    name_err = "Customer name cannot contain digits." if (name and re.search(r"\d", name)) else None

    # Select the saved customer the owner spoke about: the unique match fills in the
    # canonical name and phone; several matches are offered as candidates.
    customer_hint = None
    candidates: list[dict] = []
    if not name_err and not phone_err:
        resolved = _resolve_customer_for_draft(db, shop_id, name, phone)
        name, phone, candidates = resolved["name"], resolved["phone"], resolved["candidates"]
        if resolved["matched"]:
            customer_hint = "Selected from your saved customers."
    if len(candidates) > 1:
        customer_hint = "Multiple customers match this name."
    elif len(candidates) == 1:
        customer_hint = f"Did you mean {candidates[0]['customer_name']}? Select it or keep what you said."

    raw_items = args.get("items") if isinstance(args.get("items"), list) else []
    items: list[dict] = []
    for row in raw_items[:30]:
        if not isinstance(row, dict):
            continue
        pname = _clean(row.get("product_name"), 120) or ""
        qty = _positive_decimal(row.get("quantity"), Decimal("100000"))
        price = _positive_decimal(row.get("unit_price"), Decimal("10000000"))
        unit = _clean(row.get("unit"), 20)
        prod_candidates = _match_products_by_name(db, shop_id, pname) if pname else []
        chosen = _single_product_match(prod_candidates, pname)
        price_source = None
        if chosen is not None:
            pname = chosen["product_name"]
            unit = unit or chosen["unit"]
            if price is None and chosen["unit_price"] > 0:
                price = _positive_decimal(chosen["unit_price"], Decimal("10000000"))
                price_source = "catalog"
        row_missing = []
        if not pname:
            row_missing.append("product_name")
        if qty is None:
            row_missing.append("quantity")
        if price is None:
            row_missing.append("unit_price")
        item = {
            "product_name": pname,
            "quantity": float(qty) if qty is not None else None,
            "unit": unit,
            "unit_price": float(price) if price is not None else None,
            "missing": row_missing,
            "candidates": prod_candidates if (chosen is None and len(prod_candidates) > 1) else None,
        }
        if chosen is not None:
            item["product_id"] = chosen["product_id"]
        if price_source:
            item["price_source"] = price_source
        items.append(item)
    if not items:
        items.append({
            "product_name": "",
            "quantity": None,
            "unit": None,
            "unit_price": None,
            "missing": ["product_name", "quantity", "unit_price"],
        })

    fields = [
        _field(
            "customer_name",
            "Customer name",
            "text",
            required=True,
            value=name,
            candidates=candidates or None,
            state="ambiguous" if len(candidates) > 1 else ("invalid" if name_err else None),
            error=name_err,
            hint=customer_hint,
        ),
        _field(
            "customer_phone",
            "Customer phone",
            "phone",
            required=True,
            value=phone or raw_phone,
            error=phone_err,
        ),
    ]
    return _draft("CREATE_INVOICE", "Invoice draft", fields, items=items)


def _multi_action_draft(db: Session, shop_id: int, args: dict) -> dict:
    raw_steps = args.get("steps") if isinstance(args.get("steps"), list) else []
    steps: list[dict] = []
    extra_errors: list[dict] = []
    for idx, step in enumerate(raw_steps[:8]):
        if not isinstance(step, dict):
            continue
        wf = str(step.get("workflow") or "").strip().lower()
        builder = WORKFLOW_BUILDERS.get(wf)
        step_values = step.get("values") if isinstance(step.get("values"), dict) else {}
        if step.get("items") and "items" not in step_values:
            step_values = {**step_values, "items": step["items"]}
        if builder:
            sub = builder(db, shop_id, step_values)
            steps.append({
                "step_index": idx + 1,
                "workflow": wf,
                "title": sub.get("title") or wf.replace("_", " ").title(),
                "status": sub.get("status", "needs_input"),
                "fields": sub.get("fields", []),
                "items": sub.get("items"),
                "missing_fields": sub.get("missing_fields", []),
                "validation_errors": sub.get("validation_errors", []),
            })
            for err in sub.get("validation_errors", []):
                extra_errors.append({"field": f"steps.{idx}.{err.get('field')}", "message": err.get("message")})
        else:
            extra_errors.append({"field": f"steps.{idx}.workflow", "message": f"Unsupported workflow: {wf}"})

    fields = [
        _field("plan_summary", "Combined operations", "text", required=False, value=f"{len(steps)} linked step(s)"),
    ]
    return _draft("multi_action".upper(), "Multi-step action plan", fields, steps=steps, extra_errors=extra_errors)


WORKFLOW_BUILDERS: dict[str, Callable[[Session, int, dict], dict]] = {
    "create_invoice": _create_invoice_draft,
    "update_invoice": _invoice_update_draft,
    "cancel_invoice": _invoice_cancel_draft,
    "invoice_payment": _invoice_payment_draft,
    "khata_ledger": _khata_ledger_draft,
    "create_product": _create_product_draft,
    "update_product": _update_product_draft,
    "delete_product": _delete_product_draft,
    "inventory_stock": _inventory_draft,
    "create_customer": _create_customer_draft,
    "create_worker": _create_worker_draft,
    "update_customer": _update_customer_draft,
    "create_purchase_order": _create_purchase_order_draft,
    "receive_purchase_order": _receive_purchase_order_draft,
    "cancel_purchase_order": _cancel_purchase_order_draft,
    "create_expense": _create_expense_draft,
    "attendance_record": _attendance_draft,
    "order_transition": _order_transition_draft,
    "multi_action": _multi_action_draft,
}

DRAFT_BUILDERS: dict[str, Callable[[Session, int, dict], dict]] = {
    "prepare_khata_ledger_movement": _khata_ledger_draft,
    "prepare_inventory_stock_movement": _inventory_draft,
    "prepare_attendance_record": _attendance_draft,
    "prepare_online_order_transition": _order_transition_draft,
    "prepare_invoice_payment": _invoice_payment_draft,
    "prepare_invoice_update": _invoice_update_draft,
    "prepare_invoice_cancellation": _invoice_cancel_draft,
    "prepare_create_product": _create_product_draft,
    "prepare_update_product": _update_product_draft,
    "prepare_delete_product": _delete_product_draft,
    "prepare_create_customer": _create_customer_draft,
    "prepare_create_worker": _create_worker_draft,
    "prepare_update_customer": _update_customer_draft,
    "prepare_create_purchase_order": _create_purchase_order_draft,
    "prepare_receive_purchase_order": _receive_purchase_order_draft,
    "prepare_cancel_purchase_order": _cancel_purchase_order_draft,
    "prepare_create_expense": _create_expense_draft,
    "prepare_multi_action_plan": _multi_action_draft,
}


def build_draft_for_tool(db: Session, shop_id: int, tool_name: str, raw_args: Any) -> Optional[dict]:
    """Best-effort draft for a failed/unfinished tool call; never raises."""
    builder = DRAFT_BUILDERS.get(tool_name)
    if builder is None:
        return None
    try:
        return builder(db, shop_id, raw_args if isinstance(raw_args, dict) else {})
    except Exception:
        db.rollback()
        return None


# --------------------------------------------------------------------------- submit
def _optional(values: dict, key: str) -> Optional[str]:
    return _clean(values.get(key), 500)


def _validation_to_draft_error(exc: ValidationError) -> DraftError:
    errors: dict[str, str] = {}
    for item in exc.errors():
        loc = item.get("loc") or ()
        errors[str(loc[0]) if loc else "form"] = "invalid"
    return DraftError("Please fix the highlighted fields.", errors)


def submit_draft(
    db: Session,
    shop_id: int,
    conversation_id: str,
    draft_type: str,
    values: dict,
    *,
    items: Optional[list] = None,
    steps: Optional[list] = None,
) -> dict:
    """Validate form values and create the normal confirmable preview.

    Returns the prepare function's result dict (success + action_id + preview).
    Raises DraftError for anything the owner can fix.
    """
    from . import business_actions as ba
    from . import tools as t

    values = values if isinstance(values, dict) else {}
    norm_type = str(draft_type or "").strip().upper()
    if norm_type in WORKFLOW_TO_DRAFT_TYPE.values():
        pass
    elif norm_type.lower() in WORKFLOW_TO_DRAFT_TYPE:
        norm_type = WORKFLOW_TO_DRAFT_TYPE[norm_type.lower()]

    request_text = "DRAFT_FORM:" + norm_type + ":" + json.dumps(
        {"values": values, "items": items, "steps": steps}, sort_keys=True, default=str
    )[:900]

    try:
        if norm_type == "CREATE_INVOICE":
            normalized_phone = _normalize_phone(values.get("customer_phone"))
            if not normalized_phone:
                raise DraftError(
                    "A valid customer phone number is required before creating an invoice.",
                    {"customer_phone": "Enter a valid 10-digit mobile number starting with 6-9."},
                )
            bill_payload = {
                "customer_name": values.get("customer_name"),
                "customer_phone": normalized_phone,
                "items": items if items is not None else values.get("items") or [],
            }
            result = t.build_bill_from_fields(db, shop_id, conversation_id, bill_payload)
            if not result.get("success"):
                raise DraftError(
                    str(result.get("message") or "Please check the bill details."),
                    result.get("field_errors") or {},
                )
            return result

        elif norm_type == "KHATA_LEDGER":
            args = t.KhataLedgerMovementArgs.model_validate({
                "operation": str(values.get("operation") or "").upper(),
                "customer_phone": _optional(values, "customer_phone"),
                "customer_name": _optional(values, "customer_name"),
                "amount": values.get("amount"),
                "description": _optional(values, "description"),
            })
            from .khata_actions import prepare_khata_ledger_movement
            result = prepare_khata_ledger_movement(
                db, shop_id=shop_id, conversation_id=conversation_id, request_text=request_text,
                operation=args.operation, customer_phone=args.customer_phone, amount=args.amount,
                customer_name=args.customer_name, description=args.description,
            )

        elif norm_type == "INVENTORY_STOCK":
            args = t.InventoryStockMovementArgs.model_validate({
                "product_id": values.get("product_id"),
                "movement_type": str(values.get("movement_type") or "").upper(),
                "quantity": values.get("quantity"),
                "reason": _optional(values, "reason"),
            })
            from .inventory_actions import prepare_inventory_stock_movement
            result = prepare_inventory_stock_movement(
                db, shop_id=shop_id, conversation_id=conversation_id, request_text=request_text,
                product_id=args.product_id, movement_type=args.movement_type,
                quantity=args.quantity, reason=args.reason,
            )

        elif norm_type == "ATTENDANCE_RECORD":
            args = t.AttendanceRecordPreviewArgs.model_validate({
                "worker_id": values.get("worker_id"),
                "attendance_date": values.get("attendance_date"),
                "status": str(values.get("status") or "").upper(),
                "notes": _optional(values, "notes"),
            })
            from .attendance_actions import prepare_attendance_record
            result = prepare_attendance_record(
                db, shop_id=shop_id, conversation_id=conversation_id, request_text=request_text,
                worker_id=args.worker_id, attendance_date=args.attendance_date,
                status=args.status, notes=args.notes,
            )

        elif norm_type == "ORDER_TRANSITION":
            args = t.OrderTransitionPreviewArgs.model_validate({
                "order_id": values.get("order_id"),
                "action": str(values.get("action") or "").upper(),
            })
            result = t._prepare_order_transition(db, shop_id, conversation_id, args)

        elif norm_type == "INVOICE_PAYMENT":
            args = t.KhataPaymentPreviewArgs.model_validate({
                "invoice_id": values.get("invoice_id"),
                "amount": values.get("amount"),
                "payment_method": str(values.get("payment_method") or "CASH").upper(),
            })
            result = t._prepare_khata_payment(db, shop_id, conversation_id, request_text, args)

        elif norm_type == "UPDATE_INVOICE":
            result = ba.prepare_invoice_update(
                db,
                shop_id=shop_id,
                conversation_id=conversation_id,
                request_text=request_text,
                invoice_id=int(values.get("invoice_id") or 0),
                customer_name=_optional(values, "customer_name"),
                customer_phone=_optional(values, "customer_phone"),
                notes=_optional(values, "notes"),
                status=_optional(values, "status"),
            )

        elif norm_type == "CANCEL_INVOICE":
            result = ba.prepare_invoice_cancellation(
                db,
                shop_id=shop_id,
                conversation_id=conversation_id,
                request_text=request_text,
                invoice_id=int(values.get("invoice_id") or 0),
                reason=_optional(values, "reason"),
            )

        elif norm_type == "CREATE_PRODUCT":
            result = ba.prepare_create_product(
                db,
                shop_id=shop_id,
                conversation_id=conversation_id,
                request_text=request_text,
                product_name=_optional(values, "product_name") or "",
                unit_price=values.get("unit_price"),
                purchase_price=values.get("purchase_price"),
                current_stock=values.get("current_stock"),
                min_stock=values.get("min_stock"),
                unit=_optional(values, "unit") or "pcs",
                category=_optional(values, "category") or "General",
                sku=_optional(values, "sku"),
            )

        elif norm_type == "UPDATE_PRODUCT":
            result = ba.prepare_update_product(
                db,
                shop_id=shop_id,
                conversation_id=conversation_id,
                request_text=request_text,
                product_id=int(values.get("product_id") or 0),
                product_name=_optional(values, "product_name"),
                unit_price=values.get("unit_price"),
                purchase_price=values.get("purchase_price"),
                min_stock=values.get("min_stock"),
                unit=_optional(values, "unit"),
                category=_optional(values, "category"),
            )

        elif norm_type == "DELETE_PRODUCT":
            result = ba.prepare_delete_product(
                db,
                shop_id=shop_id,
                conversation_id=conversation_id,
                request_text=request_text,
                product_id=int(values.get("product_id") or 0),
            )

        elif norm_type == "CREATE_CUSTOMER":
            result = ba.prepare_create_customer(
                db,
                shop_id=shop_id,
                conversation_id=conversation_id,
                request_text=request_text,
                customer_name=_optional(values, "customer_name") or "",
                phone=_optional(values, "phone") or "",
                email=_optional(values, "email"),
                address=_optional(values, "address"),
            )

        elif norm_type == "CREATE_WORKER":
            result = ba.prepare_create_worker(
                db, shop_id=shop_id, conversation_id=conversation_id,
                request_text=request_text, name=_optional(values, "name") or "",
                salary=values.get("salary"), phone=_optional(values, "phone"),
                address=_optional(values, "address"),
                assigned_work=_optional(values, "assigned_work"),
                position=_optional(values, "position") or "Staff",
            )

        elif norm_type == "UPDATE_CUSTOMER":
            result = ba.prepare_update_customer(
                db,
                shop_id=shop_id,
                conversation_id=conversation_id,
                request_text=request_text,
                customer_id=int(values.get("customer_id") or 0),
                customer_name=_optional(values, "customer_name"),
                phone=_optional(values, "phone"),
                email=_optional(values, "email"),
                address=_optional(values, "address"),
            )

        elif norm_type == "CREATE_PURCHASE_ORDER":
            result = ba.prepare_create_purchase_order(
                db,
                shop_id=shop_id,
                conversation_id=conversation_id,
                request_text=request_text,
                supplier_name=_optional(values, "supplier_name") or "",
                items=items if items is not None else values.get("items") or [],
                expected_delivery=_optional(values, "expected_delivery"),
            )

        elif norm_type == "RECEIVE_PURCHASE_ORDER":
            result = ba.prepare_receive_purchase_order(
                db,
                shop_id=shop_id,
                conversation_id=conversation_id,
                request_text=request_text,
                purchase_order_id=int(values.get("purchase_order_id") or 0),
            )

        elif norm_type == "CANCEL_PURCHASE_ORDER":
            result = ba.prepare_cancel_purchase_order(
                db,
                shop_id=shop_id,
                conversation_id=conversation_id,
                request_text=request_text,
                purchase_order_id=int(values.get("purchase_order_id") or 0),
            )

        elif norm_type == "CREATE_EXPENSE":
            result = ba.prepare_create_expense(
                db,
                shop_id=shop_id,
                conversation_id=conversation_id,
                request_text=request_text,
                category=_optional(values, "category") or "",
                amount=values.get("amount"),
                description=_optional(values, "description"),
                payment_method=_optional(values, "payment_method") or "CASH",
                expense_date=_optional(values, "expense_date"),
            )

        elif norm_type == "MULTI_ACTION":
            result = ba.prepare_multi_action_plan(
                db,
                shop_id=shop_id,
                conversation_id=conversation_id,
                request_text=request_text,
                steps=steps if steps is not None else values.get("steps") or [],
            )

        else:
            raise DraftError("This form type is not supported.", {"form": "invalid"})
    except ValidationError as exc:
        db.rollback()
        raise _validation_to_draft_error(exc) from exc
    except DraftError:
        db.rollback()
        raise
    except (ValueError, TypeError) as exc:
        db.rollback()
        raise DraftError(str(exc)[:220] or "Please check the details.") from exc

    if not isinstance(result, dict) or not result.get("success"):
        db.rollback()
        message = (result or {}).get("message") if isinstance(result, dict) else None
        raise DraftError(str(message or "Please check the details.")[:300])
    return result


# --------------------------------------------------------------------------- persistent draft lifecycle
def _record_draft_audit(
    db: Session,
    *,
    draft_id: str,
    shop_id: int,
    event: str,
    previous_status: Optional[str],
    new_status: str,
    details: Optional[dict] = None,
) -> None:
    try:
        db.add(AgentDraftAudit(
            draft_id=str(draft_id),
            user_id=int(shop_id),
            event=event,
            previous_status=previous_status,
            new_status=new_status,
            details=_json_safe(details) if details is not None else None,
        ))
        db.flush()
    except Exception:
        # Audit logging is best-effort if the audit table is absent in legacy test fixtures.
        pass


def serialize_draft(row: AgentDraft, *, include_audit: bool = False, db: Optional[Session] = None) -> dict:
    payload: dict[str, Any] = {
        "draft_id": row.id,
        "conversation_id": row.conversation_id,
        "workflow": row.workflow,
        "draft_type": row.draft_type,
        "title": row.title,
        "note": row.note,
        "status": row.status,
        "fields": row.fields or [],
        "items": row.items,
        "steps": row.steps,
        "missing_fields": row.missing_fields or [],
        "ambiguous_fields": row.ambiguous_fields or [],
        "validation_errors": row.validation_errors or [],
        "requires_confirmation": bool(row.requires_confirmation),
        "source_channel": row.source_channel,
        "pending_action_id": row.pending_action_id,
        "execution_result": row.execution_result,
        "created_at": _iso_utc(row.created_at),
        "updated_at": _iso_utc(row.updated_at),
        "expires_at": _iso_utc(row.expires_at),
    }
    if include_audit and db is not None:
        try:
            audits = (
                db.query(AgentDraftAudit)
                .filter(AgentDraftAudit.draft_id == row.id, AgentDraftAudit.user_id == row.user_id)
                .order_by(AgentDraftAudit.id.asc())
                .limit(50)
                .all()
            )
            payload["audit_history"] = [
                {
                    "event": a.event,
                    "previous_status": a.previous_status,
                    "new_status": a.new_status,
                    "details": a.details,
                    "created_at": _iso_utc(a.created_at),
                }
                for a in audits
            ]
        except Exception:
            payload["audit_history"] = []
    return payload


def _expire_if_needed(db: Session, row: AgentDraft) -> bool:
    if row.status in {"needs_input", "ready", "approved"} and row.expires_at and row.expires_at < _utcnow():
        prev = row.status
        row.status = "expired"
        _record_draft_audit(
            db, draft_id=row.id, shop_id=row.user_id, event="expired",
            previous_status=prev, new_status="expired",
        )
        return True
    return False


def persist_draft_payload(
    db: Session,
    *,
    shop_id: int,
    conversation_id: Optional[str],
    draft_payload: dict,
    source_channel: str = "text",
    ttl_hours: int = _DEFAULT_DRAFT_TTL_HOURS,
) -> dict:
    """Persist a built draft dict to agent_drafts (best-effort safe)."""
    draft_id = str(draft_payload.get("draft_id") or uuid.uuid4())
    now = _utcnow()
    expires_at = now + timedelta(hours=max(1, min(int(ttl_hours), 168)))
    draft_type = str(draft_payload.get("draft_type") or "CUSTOM")
    workflow = str(draft_payload.get("workflow") or DRAFT_TYPE_TO_WORKFLOW.get(draft_type, draft_type.lower()))
    row = AgentDraft(
        id=draft_id,
        user_id=int(shop_id),
        conversation_id=conversation_id,
        workflow=workflow,
        draft_type=draft_type,
        title=str(draft_payload.get("title") or workflow.replace("_", " ").title())[:160],
        note=draft_payload.get("note"),
        status=str(draft_payload.get("status") or "needs_input"),
        fields=_json_safe(draft_payload.get("fields") or []),
        items=_json_safe(draft_payload.get("items")),
        steps=_json_safe(draft_payload.get("steps")),
        missing_fields=_json_safe(draft_payload.get("missing_fields") or []),
        ambiguous_fields=_json_safe(draft_payload.get("ambiguous_fields") or []),
        validation_errors=_json_safe(draft_payload.get("validation_errors") or []),
        requires_confirmation=bool(draft_payload.get("requires_confirmation", True)),
        source_channel=str(source_channel or "text")[:20],
        expires_at=expires_at,
    )
    db.add(row)
    db.flush()
    _record_draft_audit(
        db,
        draft_id=row.id,
        shop_id=shop_id,
        event="created",
        previous_status=None,
        new_status=row.status,
        details={"workflow": workflow, "source_channel": row.source_channel},
    )
    return serialize_draft(row)


def create_persistent_draft(
    db: Session,
    *,
    shop_id: int,
    workflow: str,
    values: Optional[dict] = None,
    items: Optional[list] = None,
    steps: Optional[list] = None,
    conversation_id: Optional[str] = None,
    source_channel: str = "api",
) -> dict:
    wf = str(workflow or "").strip().lower()
    if wf not in WORKFLOW_BUILDERS:
        wf = DRAFT_TYPE_TO_WORKFLOW.get(str(workflow or "").strip().upper(), wf)
    builder = WORKFLOW_BUILDERS.get(wf)
    if builder is None:
        raise DraftError(f"Unsupported workflow: {workflow}", {"workflow": "invalid"})
    args = dict(values or {})
    if items is not None:
        args["items"] = items
    if steps is not None:
        args["steps"] = steps
    built = builder(db, shop_id, args)
    saved = persist_draft_payload(
        db,
        shop_id=shop_id,
        conversation_id=conversation_id,
        draft_payload=built,
        source_channel=source_channel,
    )
    db.commit()
    return saved


def list_persistent_drafts(db: Session, *, shop_id: int, include_closed: bool = False) -> list[dict]:
    query = db.query(AgentDraft).filter(AgentDraft.user_id == int(shop_id))
    if not include_closed:
        query = query.filter(AgentDraft.status.in_(["needs_input", "ready", "approved"]))
    rows = query.order_by(AgentDraft.updated_at.desc()).limit(50).all()
    changed = False
    active: list[dict] = []
    for row in rows:
        if _expire_if_needed(db, row):
            changed = True
            if not include_closed:
                continue
        active.append(serialize_draft(row))
    if changed:
        db.commit()
    return active


def get_persistent_draft(db: Session, *, shop_id: int, draft_id: str) -> dict:
    row = db.query(AgentDraft).filter(
        AgentDraft.id == str(draft_id),
        AgentDraft.user_id == int(shop_id),
    ).first()
    if not row:
        raise HTTPException(status_code=404, detail="Draft not found.")
    if _expire_if_needed(db, row):
        db.commit()
    return serialize_draft(row, include_audit=True, db=db)


def _extract_values_from_fields(fields: list[dict], updates: dict) -> dict:
    merged: dict[str, Any] = {}
    for f in fields or []:
        if isinstance(f, dict) and f.get("key"):
            merged[f["key"]] = f.get("value")
    for k, v in (updates or {}).items():
        merged[k] = v
    return merged


def _steps_for_submission(steps: Optional[list]) -> Optional[list]:
    """Convert persisted multi-action form fields to the planner's values shape."""
    if not steps:
        return steps
    converted: list = []
    for step in steps:
        if (
            isinstance(step, dict)
            and not (isinstance(step.get("values"), dict) and step["values"])
            and isinstance(step.get("fields"), list)
        ):
            converted.append({
                "workflow": step.get("workflow"),
                "values": _extract_values_from_fields(step["fields"], {}),
                "items": step.get("items") or [],
            })
        else:
            converted.append(step)
    return converted


def update_persistent_draft(
    db: Session,
    *,
    shop_id: int,
    draft_id: str,
    values: Optional[dict] = None,
    items: Optional[list] = None,
    steps: Optional[list] = None,
) -> dict:
    row = db.query(AgentDraft).filter(
        AgentDraft.id == str(draft_id),
        AgentDraft.user_id == int(shop_id),
    ).with_for_update().first()
    if not row:
        raise HTTPException(status_code=404, detail="Draft not found.")
    if _expire_if_needed(db, row):
        db.commit()
        raise HTTPException(status_code=409, detail="This draft has expired. Please start a new draft.")
    if row.status in {"executed", "cancelled", "expired"}:
        raise HTTPException(status_code=409, detail=f"Cannot edit a draft with status '{row.status}'.")

    builder = WORKFLOW_BUILDERS.get(row.workflow)
    if not builder:
        raise DraftError("Unsupported draft workflow.")

    merged = _extract_values_from_fields(row.fields or [], values or {})
    merged["items"] = items if items is not None else row.items
    merged["steps"] = steps if steps is not None else row.steps
    rebuilt = builder(db, shop_id, merged)

    prev_status = row.status
    row.fields = _json_safe(rebuilt.get("fields") or [])
    row.items = _json_safe(rebuilt.get("items"))
    row.steps = _json_safe(rebuilt.get("steps"))
    row.missing_fields = _json_safe(rebuilt.get("missing_fields") or [])
    row.ambiguous_fields = _json_safe(rebuilt.get("ambiguous_fields") or [])
    row.validation_errors = _json_safe(rebuilt.get("validation_errors") or [])
    row.status = rebuilt.get("status") or "needs_input"
    row.approved_at = None
    row.pending_action_id = None
    row.updated_at = _utcnow()
    _record_draft_audit(
        db,
        draft_id=row.id,
        shop_id=shop_id,
        event="updated",
        previous_status=prev_status,
        new_status=row.status,
    )
    db.commit()
    return serialize_draft(row, include_audit=True, db=db)


def validate_persistent_draft(db: Session, *, shop_id: int, draft_id: str) -> dict:
    row = db.query(AgentDraft).filter(
        AgentDraft.id == str(draft_id),
        AgentDraft.user_id == int(shop_id),
    ).first()
    if not row:
        raise HTTPException(status_code=404, detail="Draft not found.")
    if _expire_if_needed(db, row):
        db.commit()
        raise HTTPException(status_code=409, detail="This draft has expired.")

    merged = _extract_values_from_fields(row.fields or [], {})
    builder = WORKFLOW_BUILDERS.get(row.workflow)
    if builder:
        merged_args = {**merged}
        if row.items is not None:
            merged_args["items"] = row.items
        if row.steps is not None:
            merged_args["steps"] = row.steps
        rebuilt = builder(db, shop_id, merged_args)
        row.fields = _json_safe(rebuilt.get("fields") or [])
        row.items = _json_safe(rebuilt.get("items"))
        row.steps = _json_safe(rebuilt.get("steps"))
        row.missing_fields = _json_safe(rebuilt.get("missing_fields") or [])
        row.ambiguous_fields = _json_safe(rebuilt.get("ambiguous_fields") or [])
        row.validation_errors = _json_safe(rebuilt.get("validation_errors") or [])

    # Also run full server-side business rule validation via submit_draft (inside savepoint so nothing is committed yet)
    if not row.missing_fields and not row.ambiguous_fields and not row.validation_errors:
        try:
            with db.begin_nested():
                validation_conversation_id = row.conversation_id
                if not validation_conversation_id:
                    # Pending-action previews require a real conversation FK.
                    # Create a temporary conversation inside the savepoint; the
                    # deliberate rollback below removes it and the preview action.
                    from models import AgentConversation

                    validation_conversation_id = str(uuid.uuid4())
                    db.add(AgentConversation(
                        id=validation_conversation_id,
                        user_id=int(shop_id),
                        title=str(row.title or "Draft validation")[:160],
                    ))
                    db.flush()

                submit_draft(
                    db,
                    shop_id,
                    validation_conversation_id,
                    row.draft_type,
                    merged,
                    items=row.items,
                    steps=_steps_for_submission(row.steps),
                )
                raise RuntimeError("_ROLLBACK_SAVEPOINT_")
        except DraftError as exc:
            errs = [{"field": k, "message": exc.message} for k in (exc.field_errors or {"form": "invalid"})]
            row.validation_errors = errs
            row.status = "needs_input"
        except RuntimeError:
            row.status = "ready"
    else:
        row.status = "needs_input" if (row.missing_fields or row.ambiguous_fields or row.validation_errors) else "ready"

    _record_draft_audit(
        db,
        draft_id=row.id,
        shop_id=shop_id,
        event="validated",
        previous_status=row.status,
        new_status=row.status,
        details={"validation_errors": row.validation_errors},
    )
    db.commit()
    return serialize_draft(row, include_audit=True, db=db)


def approve_persistent_draft(db: Session, *, shop_id: int, draft_id: str) -> dict:
    row = db.query(AgentDraft).filter(
        AgentDraft.id == str(draft_id),
        AgentDraft.user_id == int(shop_id),
    ).with_for_update().first()
    if not row:
        raise HTTPException(status_code=404, detail="Draft not found.")
    if _expire_if_needed(db, row):
        db.commit()
        raise HTTPException(status_code=409, detail="This draft has expired.")
    if row.status in {"executed", "cancelled", "expired"}:
        raise HTTPException(status_code=409, detail=f"Draft is already '{row.status}'.")
    if row.status == "approved" and row.pending_action_id:
        return serialize_draft(row, include_audit=True, db=db)

    if not row.conversation_id:
        from models import AgentConversation
        conv = AgentConversation(id=str(uuid.uuid4()), user_id=int(shop_id), title=row.title[:160])
        db.add(conv)
        db.flush()
        row.conversation_id = conv.id

    merged = _extract_values_from_fields(row.fields or [], {})
    prev = row.status
    prepared = submit_draft(
        db,
        shop_id,
        row.conversation_id,
        row.draft_type,
        merged,
        items=row.items,
        steps=_steps_for_submission(row.steps),
    )
    row.pending_action_id = prepared.get("action_id")
    row.status = "approved"
    row.approved_at = _utcnow()
    row.validation_errors = []
    _record_draft_audit(
        db,
        draft_id=row.id,
        shop_id=shop_id,
        event="approved",
        previous_status=prev,
        new_status="approved",
        details={"pending_action_id": row.pending_action_id},
    )
    db.commit()
    out = serialize_draft(row, include_audit=True, db=db)
    out["pending_action"] = {
        "action_id": prepared["action_id"],
        "status": prepared.get("status", "PENDING"),
        "preview_hash": prepared["preview_hash"],
        "preview": prepared["preview"],
    }
    return out


def execute_persistent_draft(
    db: Session,
    *,
    shop_id: int,
    current_user: dict,
    draft_id: str,
    idempotency_key: Optional[str] = None,
    worker_pin: Optional[str] = None,
) -> dict:
    row = db.query(AgentDraft).filter(
        AgentDraft.id == str(draft_id),
        AgentDraft.user_id == int(shop_id),
    ).with_for_update().first()
    if not row:
        raise HTTPException(status_code=404, detail="Draft not found.")
    if _expire_if_needed(db, row):
        db.commit()
        raise HTTPException(status_code=409, detail="This draft has expired.")

    if row.status == "executed" and row.execution_result is not None:
        return {
            "success": True,
            "duplicate": True,
            "draft": serialize_draft(row, include_audit=True, db=db),
            "result": row.execution_result,
        }

    if idempotency_key:
        existing_key = db.query(AgentDraft).filter(
            AgentDraft.user_id == int(shop_id),
            AgentDraft.execution_idempotency_key == str(idempotency_key)[:128],
        ).first()
        if existing_key and existing_key.status == "executed":
            return {
                "success": True,
                "duplicate": True,
                "draft": serialize_draft(existing_key, include_audit=True, db=db),
                "result": existing_key.execution_result,
            }

    if row.status != "approved" or not row.pending_action_id:
        raise HTTPException(
            status_code=409,
            detail="Draft must be validated and explicitly approved before execution.",
        )

    pending = db.query(AgentPendingAction).filter(
        AgentPendingAction.id == row.pending_action_id,
        AgentPendingAction.user_id == int(shop_id),
    ).first()
    if not pending:
        raise HTTPException(status_code=404, detail="Approved preview action not found.")

    from .service import confirm_agent_action
    try:
        exec_result = confirm_agent_action(
            db,
            shop_id=shop_id,
            current_user=current_user,
            action_id=pending.id,
            supplied_preview_hash=pending.preview_hash,
            worker_pin=worker_pin if pending.action_type == "CREATE_WORKER" else None,
        )
    except HTTPException:
        raise
    except Exception as exc:
        db.rollback()
        fresh = db.query(AgentDraft).filter(AgentDraft.id == row.id, AgentDraft.user_id == shop_id).first()
        if fresh:
            prev = fresh.status
            fresh.status = "failed"
            _record_draft_audit(
                db, draft_id=fresh.id, shop_id=shop_id, event="failed",
                previous_status=prev, new_status="failed", details={"error": str(exc)[:200]},
            )
            db.commit()
        raise HTTPException(status_code=500, detail="Execution failed and was rolled back.") from exc

    # Re-load after confirm_agent_action committed
    fresh = db.query(AgentDraft).filter(AgentDraft.id == row.id, AgentDraft.user_id == shop_id).first()
    if fresh:
        prev = fresh.status
        fresh.status = "executed"
        fresh.executed_at = _utcnow()
        fresh.execution_result = _json_safe(exec_result)
        if idempotency_key:
            fresh.execution_idempotency_key = str(idempotency_key)[:128]
        _record_draft_audit(
            db, draft_id=fresh.id, shop_id=shop_id, event="executed",
            previous_status=prev, new_status="executed", details={"action_id": pending.id},
        )
        db.commit()
        return {
            "success": True,
            "duplicate": False,
            "draft": serialize_draft(fresh, include_audit=True, db=db),
            "result": exec_result,
        }
    return {"success": True, "duplicate": False, "result": exec_result}


def cancel_persistent_draft(db: Session, *, shop_id: int, draft_id: str) -> dict:
    row = db.query(AgentDraft).filter(
        AgentDraft.id == str(draft_id),
        AgentDraft.user_id == int(shop_id),
    ).with_for_update().first()
    if not row:
        raise HTTPException(status_code=404, detail="Draft not found.")
    if row.status == "executed":
        raise HTTPException(status_code=409, detail="Cannot cancel an already executed draft.")
    prev = row.status
    row.status = "cancelled"
    row.cancelled_at = _utcnow()
    if row.pending_action_id:
        pending = db.query(AgentPendingAction).filter(
            AgentPendingAction.id == row.pending_action_id,
            AgentPendingAction.user_id == int(shop_id),
            AgentPendingAction.status == "PENDING",
        ).first()
        if pending:
            pending.status = "CANCELLED"
    _record_draft_audit(
        db, draft_id=row.id, shop_id=shop_id, event="cancelled",
        previous_status=prev, new_status="cancelled",
    )
    db.commit()
    return serialize_draft(row, include_audit=True, db=db)
