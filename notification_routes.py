"""Owner notification inbox backed by Kafka event projections."""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func
from sqlalchemy.orm import Session

from db import get_db
from models import InAppNotification
from security import owner_only


router = APIRouter(prefix="/api/notifications", tags=["Notifications"])


def _notification_public(row: InAppNotification) -> dict:
    return {
        "id": int(row.id),
        "event_id": row.event_id,
        "type": row.notification_type,
        "title": row.title,
        "body": row.body,
        "data": row.data if isinstance(row.data, dict) else {},
        "subject_type": row.subject_type,
        "subject_id": row.subject_id,
        "is_read": row.read_at is not None,
        "is_resolved": bool(row.is_resolved),
        "read_at": row.read_at.isoformat() if row.read_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


@router.get("")
def list_notifications(
    limit: int = Query(50, ge=1, le=100),
    before_id: int | None = Query(None, ge=1),
    unread_only: bool = Query(False),
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    """Return a bounded page from the authenticated owner's notification inbox."""
    shop_id = int(current_user["user_id"])
    query = db.query(InAppNotification).filter(
        InAppNotification.recipient_user_id == shop_id,
        InAppNotification.shop_id == shop_id,
    )
    if unread_only:
        query = query.filter(InAppNotification.read_at.is_(None))
    if before_id is not None:
        query = query.filter(InAppNotification.id < before_id)

    rows = (
        query.order_by(InAppNotification.id.desc())
        .limit(limit + 1)
        .all()
    )
    has_more = len(rows) > limit
    rows = rows[:limit]
    unread_count = db.query(func.count(InAppNotification.id)).filter(
        InAppNotification.recipient_user_id == shop_id,
        InAppNotification.shop_id == shop_id,
        InAppNotification.read_at.is_(None),
    ).scalar() or 0

    return {
        "items": [_notification_public(row) for row in rows],
        "unread_count": int(unread_count),
        "next_before_id": int(rows[-1].id) if has_more and rows else None,
    }


@router.patch("/{notification_id}/read")
def mark_notification_read(
    notification_id: int,
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    """Mark one notification read, scoped to the authenticated owner."""
    shop_id = int(current_user["user_id"])
    row = db.query(InAppNotification).filter(
        InAppNotification.id == notification_id,
        InAppNotification.recipient_user_id == shop_id,
        InAppNotification.shop_id == shop_id,
    ).with_for_update().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Notification not found")

    if row.read_at is None:
        row.read_at = datetime.now(timezone.utc)
        db.commit()
    return {"success": True, "item": _notification_public(row)}


@router.post("/read-all")
def mark_all_notifications_read(
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    """Mark all current unread notifications read for the authenticated owner."""
    shop_id = int(current_user["user_id"])
    changed = db.query(InAppNotification).filter(
        InAppNotification.recipient_user_id == shop_id,
        InAppNotification.shop_id == shop_id,
        InAppNotification.read_at.is_(None),
    ).update(
        {"read_at": datetime.now(timezone.utc)},
        synchronize_session=False,
    )
    db.commit()
    return {"success": True, "updated_count": int(changed or 0)}
