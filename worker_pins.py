"""Shared validation for per-shop attendance PIN assignments."""
from fastapi import HTTPException
from sqlalchemy.orm import Session

from models import Worker


def ensure_unique_worker_pin(
    db: Session,
    *,
    shop_id: int,
    pin: str,
    exclude_worker_id: int | None = None,
) -> str:
    """Return a normalized 4-digit PIN or reject a duplicate in the same shop."""
    normalized = str(pin or "").strip()
    if len(normalized) != 4 or not normalized.isascii() or not normalized.isdigit():
        raise HTTPException(
            status_code=422,
            detail="Attendance PIN must contain exactly 4 digits.",
        )

    query = db.query(Worker.id).filter(
        Worker.shopkeeper_id == int(shop_id),
        Worker.pin == normalized,
    )
    if exclude_worker_id is not None:
        query = query.filter(Worker.id != int(exclude_worker_id))

    if query.first() is not None:
        raise HTTPException(
            status_code=409,
            detail="This PIN is already assigned to another worker in your shop. Choose a different 4-digit PIN.",
        )
    return normalized
