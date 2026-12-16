"""Shared worker-directory validation helpers.

Attendance PINs identify a worker within one shop. Billing PINs remain separate
credentials and are never returned by the worker-directory endpoints.
"""
import re

from fastapi import HTTPException

from models import Worker


WORKER_ATTENDANCE_PIN_PATTERN = re.compile(r"^[0-9]{4}$", flags=re.ASCII)


def validate_worker_attendance_pin(pin: str) -> str:
    value = str(pin or "")
    if not WORKER_ATTENDANCE_PIN_PATTERN.fullmatch(value):
        raise HTTPException(
            status_code=422,
            detail="Worker PIN must contain exactly 4 digits.",
        )
    return value


def ensure_unique_worker_attendance_pin(
    db,
    shop_id: int,
    pin: str,
    *,
    exclude_worker_id: int | None = None,
) -> str:
    """Validate and reserve a four-digit PIN within the authenticated shop.

    The database unique index is the final concurrency guard; this query gives
    the client a clear 409 response for ordinary create/update/reset conflicts.
    """
    value = validate_worker_attendance_pin(pin)
    query = db.query(Worker.id).filter(
        Worker.shopkeeper_id == shop_id,
        Worker.pin == value,
    )
    if exclude_worker_id is not None:
        query = query.filter(Worker.id != exclude_worker_id)
    if query.first() is not None:
        raise HTTPException(
            status_code=409,
            detail="This 4-digit PIN is already assigned to another worker in this shop. Choose a different PIN.",
        )
    return value
