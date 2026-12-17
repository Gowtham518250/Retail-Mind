"""Idempotent notification projection for Kafka domain events.

The consumer writes notifications to PostgreSQL before committing Kafka offsets.
A unique dedupe key makes at-least-once Kafka delivery safe.
"""
from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy.orm import Session

from models import InAppNotification, Product, User

logger = logging.getLogger(__name__)


def _money(value: Any) -> str:
    try:
        amount = Decimal(str(value or 0))
    except (InvalidOperation, TypeError, ValueError):
        amount = Decimal("0")
    return f"₹{amount:,.2f}"


def _event_data(event: dict[str, Any]) -> dict[str, Any]:
    data = event.get("data")
    return data if isinstance(data, dict) else {}


def _notification_spec(event: dict[str, Any]) -> list[dict[str, Any]]:
    event_type = str(event.get("event_type") or "")
    data = _event_data(event)

    if event_type == "order.created":
        order_id = int(data.get("order_id") or 0)
        if order_id <= 0:
            return []
        return [{
            "notification_type": "NEW_ORDER",
            "title": "New online order",
            "body": f"Order #{order_id} received for {_money(data.get('total_amount'))}.",
            "data": {
                "route": "/orders",
                "order_id": order_id,
                "status": str(data.get("status") or "PENDING"),
                "total_amount": data.get("total_amount"),
            },
            "subject_type": "ORDER",
            "subject_id": order_id,
        }]

    if event_type == "order.payment_confirmed":
        order_id = int(data.get("order_id") or 0)
        if order_id <= 0:
            return []
        return [{
            "notification_type": "PAYMENT_RECEIVED",
            "title": "Payment received",
            "body": f"Payment of {_money(data.get('amount'))} received for order #{order_id}.",
            "data": {
                "route": "/orders",
                "order_id": order_id,
                "amount": data.get("amount"),
                "payment_method": str(data.get("payment_method") or ""),
            },
            "subject_type": "ORDER",
            "subject_id": order_id,
        }]

    if event_type == "invoice.created":
        invoice_id = int(data.get("invoice_id") or 0)
        if invoice_id <= 0:
            return []
        invoice_number = str(data.get("invoice_number") or invoice_id)
        return [{
            "notification_type": "INVOICE_CREATED",
            "title": "Invoice created",
            "body": f"Invoice {invoice_number} created for {_money(data.get('total_amount'))}.",
            "data": {
                "route": "/invoices",
                "invoice_id": invoice_id,
                "invoice_number": invoice_number,
                "total_amount": data.get("total_amount"),
                "payment_status": str(data.get("payment_status") or ""),
            },
            "subject_type": "INVOICE",
            "subject_id": invoice_id,
        }]

    if event_type == "payment.updated":
        invoice_id = int(data.get("invoice_id") or 0)
        status = str(data.get("payment_status") or "").upper()
        if invoice_id <= 0 or status not in {"PAID", "PARTIAL"}:
            return []
        invoice_number = str(data.get("invoice_number") or invoice_id)
        paid_to_date = data.get("paid_amount")
        if paid_to_date is not None:
            body = (
                f"Invoice {invoice_number}: total paid to date is "
                f"{_money(paid_to_date)} ({status.lower()})."
            )
        else:
            body = f"Payment status updated for invoice {invoice_number} ({status.lower()})."
        return [{
            "notification_type": "INVOICE_PAYMENT",
            "title": "Invoice payment updated",
            "body": body,
            "data": {
                "route": "/invoices",
                "invoice_id": invoice_id,
                "invoice_number": invoice_number,
                "paid_amount": paid_to_date,
                "payment_status": status,
            },
            "subject_type": "INVOICE",
            "subject_id": invoice_id,
        }]

    return []


def _notification_key(event_id: str, notification_type: str, subject_id: int | None) -> str:
    suffix = str(subject_id) if subject_id is not None else "none"
    return f"{event_id}:owner:{notification_type}:{suffix}"[:190]


def _insert_notification(
    db: Session,
    *,
    event_id: str,
    shop_id: int,
    spec: dict[str, Any],
) -> InAppNotification | None:
    subject_id = spec.get("subject_id")
    notification_type = str(spec["notification_type"])
    dedupe_key = _notification_key(event_id, notification_type, subject_id)
    existing = db.query(InAppNotification).filter(
        InAppNotification.dedupe_key == dedupe_key
    ).first()
    if existing is not None:
        return None

    notification = InAppNotification(
        recipient_user_id=shop_id,
        shop_id=shop_id,
        event_id=event_id,
        dedupe_key=dedupe_key,
        notification_type=notification_type,
        title=str(spec["title"])[:140],
        body=str(spec["body"]),
        data=spec.get("data") if isinstance(spec.get("data"), dict) else {},
        subject_type=spec.get("subject_type"),
        subject_id=subject_id,
        is_resolved=False,
    )
    db.add(notification)
    db.flush()
    return notification


def _process_inventory_event(
    db: Session,
    *,
    event_id: str,
    shop_id: int,
    data: dict[str, Any],
) -> list[InAppNotification]:
    raw_changes = data.get("changes")
    changes = raw_changes if isinstance(raw_changes, list) else [data]
    product_ids: set[int] = set()
    for change in changes[:100]:
        if not isinstance(change, dict):
            continue
        try:
            product_id = int(change.get("product_id") or 0)
        except (TypeError, ValueError):
            continue
        if product_id > 0:
            product_ids.add(product_id)

    if not product_ids:
        return []

    products = db.query(Product).filter(
        Product.user_id == shop_id,
        Product.id.in_(sorted(product_ids)),
    ).all()

    created: list[InAppNotification] = []
    for product in products:
        active_alerts = db.query(InAppNotification).filter(
            InAppNotification.shop_id == shop_id,
            InAppNotification.notification_type == "LOW_STOCK",
            InAppNotification.subject_type == "PRODUCT",
            InAppNotification.subject_id == product.id,
            InAppNotification.is_resolved.is_(False),
        ).all()

        if not product.is_active:
            for alert in active_alerts:
                alert.is_resolved = True
            continue

        try:
            current_stock = Decimal(str(product.current_stock or 0))
            minimum_stock = Decimal(str(product.min_stock or 0))
        except (InvalidOperation, TypeError, ValueError):
            continue

        if current_stock <= minimum_stock:
            # Keep one open low-stock alert per product until it is replenished.
            if active_alerts:
                continue
            spec = {
                "notification_type": "LOW_STOCK",
                "title": "Low stock alert",
                "body": (
                    f"{product.product_name or 'A product'} is low on stock: "
                    f"{current_stock} remaining (minimum {minimum_stock})."
                ),
                "data": {
                    "route": "/inventory",
                    "product_id": product.id,
                    "product_name": product.product_name,
                    "current_stock": float(current_stock),
                    "min_stock": float(minimum_stock),
                },
                "subject_type": "PRODUCT",
                "subject_id": product.id,
            }
            notification = _insert_notification(
                db,
                event_id=event_id,
                shop_id=shop_id,
                spec=spec,
            )
            if notification is not None:
                created.append(notification)
        else:
            # Restocking resolves the active alert without deleting its history.
            for alert in active_alerts:
                alert.is_resolved = True

    db.flush()
    return created


def process_domain_event(db: Session, event: dict[str, Any]) -> list[InAppNotification]:
    """Project one trusted Kafka event into owner notifications.

    The message is validated and tenant-scoped again against the database.
    Unknown or unsupported event types are intentionally ignored.
    """
    if not isinstance(event, dict):
        raise ValueError("Kafka event must be a JSON object")

    event_id = str(event.get("event_id") or "").strip()
    event_type = str(event.get("event_type") or "").strip()
    try:
        version = int(event.get("version") or 1)
    except (TypeError, ValueError):
        raise ValueError("Kafka event has an invalid schema version")
    if version != 1:
        raise ValueError(f"Unsupported Kafka notification event version: {version}")

    try:
        shop_id = int(event.get("shop_id") or 0)
    except (TypeError, ValueError):
        raise ValueError("Kafka event has an invalid shop_id")

    if not event_id or len(event_id) > 36 or shop_id <= 0:
        raise ValueError("Kafka event is missing a valid event_id or shop_id")

    owner = db.query(User).filter(
        User.id == shop_id,
        User.is_active.is_(True),
        User.user_type == "OWNER",
    ).first()
    if owner is None:
        # The shop may have been removed after the event was committed.
        return []

    if event_type == "inventory.changed":
        return _process_inventory_event(
            db,
            event_id=event_id,
            shop_id=shop_id,
            data=_event_data(event),
        )

    created: list[InAppNotification] = []
    for spec in _notification_spec(event):
        notification = _insert_notification(
            db,
            event_id=event_id,
            shop_id=shop_id,
            spec=spec,
        )
        if notification is not None:
            created.append(notification)

    db.flush()
    return created
