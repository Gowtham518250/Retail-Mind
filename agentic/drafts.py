"""Editable drafts for agent workflows.

When an action tool cannot finish (a field is missing, invalid or ambiguous) the
agent returns a *draft*: a small typed form holding only what the owner already
said. The owner fills the gaps in the app and submits it here. Submission
re-validates every value with the SAME argument models and prepare functions the
chat tools use, so a form can never do more than chat could, and the result is
the usual PENDING preview that still needs an explicit confirm.

The bill workflow keeps its own item-list draft (see tools.build_bill_from_fields).
"""
from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from sqlalchemy.orm import Session

IST = ZoneInfo("Asia/Kolkata")
_MAX_OPTIONS = 200


class DraftError(Exception):
    """A user-correctable problem with submitted draft values."""

    def __init__(self, message: str, field_errors: Optional[dict] = None):
        super().__init__(message)
        self.message = message
        self.field_errors = field_errors or {}


# --------------------------------------------------------------------------- helpers
def _field(
    key: str,
    label: str,
    ftype: str,
    *,
    required: bool = True,
    value: Any = None,
    options: Optional[list] = None,
    hint: Optional[str] = None,
) -> dict:
    field: dict[str, Any] = {
        "key": key,
        "label": label,
        "type": ftype,  # text | phone | number | money | date | select | multiline
        "required": required,
        "value": value,
    }
    if options is not None:
        field["options"] = options
    if hint:
        field["hint"] = hint
    return field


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


def _num_str(value: Optional[Decimal]) -> Optional[str]:
    return None if value is None else format(value.normalize(), "f")


def _draft(draft_type: str, title: str, fields: list[dict], note: Optional[str] = None) -> dict:
    missing = [
        f["key"] for f in fields
        if f["required"] and (f["value"] is None or str(f["value"]).strip() == "")
    ]
    return {
        "draft_type": draft_type,
        "title": title,
        "note": note,
        "fields": fields,
        "missing_fields": missing,
    }


def _select_value(value: Any, options: list[dict]) -> Optional[str]:
    """Keep a model-supplied choice only if it is really one of the options."""
    text = str(value if value is not None else "").strip()
    return text if any(o["value"] == text for o in options) else None


# --------------------------------------------------------------------------- builders
# Each builder receives (db, shop_id, partial_args) and must be read-only.
def _khata_ledger_draft(db: Session, shop_id: int, args: dict) -> dict:
    operations = [
        {"value": "CREDIT", "label": "Customer took on credit (Khata)"},
        {"value": "REPAYMENT", "label": "Customer paid back"},
    ]
    phone = _clean(args.get("customer_phone"), 20)
    amount = _positive_decimal(args.get("amount"), Decimal("100000000"))
    name = _clean(args.get("customer_name"), 100)
    fields = [
        _field("operation", "Type", "select",
               value=_select_value(str(args.get("operation") or "").upper(), operations),
               options=operations),
        _field("customer_name", "Customer name", "text", required=not phone, value=name,
               hint="Name or phone is required"),
        _field("customer_phone", "Customer phone", "phone", required=not name, value=phone),
        _field("amount", "Amount", "money", value=_num_str(amount)),
        _field("description", "Note (optional)", "text", required=False,
               value=_clean(args.get("description"), 180)),
    ]
    return _draft("KHATA_LEDGER", "Khata entry", fields)


def _inventory_draft(db: Session, shop_id: int, args: dict) -> dict:
    from models import Product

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
    quantity = _positive_decimal(args.get("quantity"), Decimal("100000000"))
    if quantity is None and movement == "ADJUSTMENT" and str(args.get("quantity")) == "0":
        quantity = Decimal("0")
    fields = [
        _field("product_id", "Product", "select",
               value=_select_value(args.get("product_id"), products), options=products,
               hint=None if len(products) < _MAX_OPTIONS else "Showing the first 200 products"),
        _field("movement_type", "What changed", "select", value=movement, options=movements),
        _field("quantity", "Quantity", "number", value=_num_str(quantity)),
        _field("reason", "Reason (optional)", "text", required=False,
               value=_clean(args.get("reason"), 180)),
    ]
    return _draft("INVENTORY_STOCK", "Stock update", fields)


def _attendance_draft(db: Session, shop_id: int, args: dict) -> dict:
    from models import Worker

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
        _field("worker_id", "Employee", "select",
               value=_select_value(args.get("worker_id"), workers), options=workers),
        _field("attendance_date", "Date", "date", value=date_value),
        _field("status", "Status", "select", value=status, options=statuses),
        _field("notes", "Note (optional)", "text", required=False,
               value=_clean(args.get("notes"), 500)),
    ]
    return _draft("ATTENDANCE_RECORD", "Attendance", fields)


def _order_transition_draft(db: Session, shop_id: int, args: dict) -> dict:
    from models import OnlineOrder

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
        _field("order_id", "Online order", "select",
               value=_select_value(args.get("order_id"), orders), options=orders),
        _field("action", "Action", "select",
               value=_select_value(str(args.get("action") or "").upper(), actions), options=actions),
    ]
    note = None if orders else "There are no pending or accepted online orders."
    return _draft("ORDER_TRANSITION", "Online order", fields, note)


def _invoice_payment_draft(db: Session, shop_id: int, args: dict) -> dict:
    from models import Invoice, InvoiceStatus

    rows = (
        db.query(Invoice.id, Invoice.invoice_number, Invoice.customer_name,
                 Invoice.total_amount, Invoice.paid_amount)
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
    amount = _positive_decimal(args.get("amount"), Decimal("100000000"))
    fields = [
        _field("invoice_id", "Invoice", "select",
               value=_select_value(args.get("invoice_id"), invoices), options=invoices),
        _field("amount", "Amount received", "money", value=_num_str(amount)),
        _field("payment_method", "Paid by", "select",
               value=_select_value(str(args.get("payment_method") or "CASH").upper(), methods) or "CASH",
               options=methods),
    ]
    note = None if invoices else "There are no unpaid invoices."
    return _draft("INVOICE_PAYMENT", "Invoice payment", fields, note)


DRAFT_BUILDERS: dict[str, Callable[[Session, int, dict], dict]] = {
    "prepare_khata_ledger_movement": _khata_ledger_draft,
    "prepare_inventory_stock_movement": _inventory_draft,
    "prepare_attendance_record": _attendance_draft,
    "prepare_online_order_transition": _order_transition_draft,
    "prepare_invoice_payment": _invoice_payment_draft,
}


def build_draft_for_tool(db: Session, shop_id: int, tool_name: str, raw_args: Any) -> Optional[dict]:
    """Best-effort draft for a failed/unfinished tool call; never raises."""
    builder = DRAFT_BUILDERS.get(tool_name)
    if builder is None:
        return None
    try:
        return builder(db, shop_id, raw_args if isinstance(raw_args, dict) else {})
    except Exception:  # a draft is a convenience; the chat answer still stands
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
) -> dict:
    """Validate form values and create the normal confirmable preview.

    Returns the prepare function's result dict (success + action_id + preview).
    Raises DraftError for anything the owner can fix.
    """
    from . import tools as t

    values = values if isinstance(values, dict) else {}
    request_text = "DRAFT_FORM:" + draft_type + ":" + json.dumps(values, sort_keys=True, default=str)[:900]

    try:
        if draft_type == "KHATA_LEDGER":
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
        elif draft_type == "INVENTORY_STOCK":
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
        elif draft_type == "ATTENDANCE_RECORD":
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
        elif draft_type == "ORDER_TRANSITION":
            args = t.OrderTransitionPreviewArgs.model_validate({
                "order_id": values.get("order_id"),
                "action": str(values.get("action") or "").upper(),
            })
            result = t._prepare_order_transition(db, shop_id, conversation_id, args)
        elif draft_type == "INVOICE_PAYMENT":
            args = t.KhataPaymentPreviewArgs.model_validate({
                "invoice_id": values.get("invoice_id"),
                "amount": values.get("amount"),
                "payment_method": str(values.get("payment_method") or "CASH").upper(),
            })
            result = t._prepare_khata_payment(db, shop_id, conversation_id, request_text, args)
        else:
            raise DraftError("This form type is not supported.", {"form": "invalid"})
    except ValidationError as exc:
        db.rollback()
        raise _validation_to_draft_error(exc) from exc
    except DraftError:
        db.rollback()
        raise
    except ValueError as exc:
        # The prepare functions raise short, owner-facing messages
        # ("Payment cannot exceed the invoice balance of ₹…").
        db.rollback()
        raise DraftError(str(exc)[:220] or "Please check the details.") from exc

    if not isinstance(result, dict) or not result.get("success"):
        db.rollback()
        message = (result or {}).get("message") if isinstance(result, dict) else None
        raise DraftError(str(message or "Please check the details.")[:300])
    return result
