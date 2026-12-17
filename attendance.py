"""
Attendance Management Router
Check-in/Check-out, Attendance tracking, Leave management, Attendance analytics
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from sqlalchemy import and_, func, desc, or_
from sqlalchemy.exc import IntegrityError
from worker_pins import ensure_unique_worker_pin
from pydantic import BaseModel, Field
from datetime import datetime, date, time, timedelta
from typing import List, Optional
from zoneinfo import ZoneInfo
import json
import uuid
import logging
from db import sessionLocal, get_db
from security import get_current_user as check_current_user, owner_only
from models import Attendance, AttendanceStatus, LeaveRequest, User, Worker, WorkerIdentityArchive
from durable_sync import append_sync_event
from realtime import publish_realtime_event

router = APIRouter(prefix="/api/attendance", tags=["attendance"])
logger = logging.getLogger(__name__)


def owner_shop_id(current_user: dict = Depends(owner_only)) -> int:
    """Resolve the authenticated owner for staff-directory administration."""
    return int(current_user["user_id"])


# The attendance day has exactly two shifts. These windows and indices are
# shared by live check-in, offline snapshots, history and auto-checkout.
# 0 = Morning (09:00–14:00 IST); 1 = Afternoon (14:00–23:00 IST).
# Legacy "evening" session metadata is migrated/read as "afternoon".
ATTENDANCE_TZ = ZoneInfo("Asia/Kolkata")
ATTENDANCE_SESSIONS = (
    ("morning", 9, 14, "Morning", "9:00 AM–2:00 PM"),
    ("afternoon", 14, 23, "Afternoon", "2:00 PM–11:00 PM"),
)
SESSION_META_KEY = "_retail_mind_sessions"


def _local_now():
    return datetime.now(ATTENDANCE_TZ)


def _serialize_attendance_time(value):
    """Serialize DB-naive attendance timestamps as explicit IST offsets.

    Production attendance rows are stored as naive datetimes representing
    Asia/Kolkata wall-clock time. Returning them without an offset makes
    clients incorrectly interpret them as UTC. Keep the database unchanged,
    but make the API contract explicit.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=ATTENDANCE_TZ)
    return value.isoformat()


def _session_for_time(value=None):
    value = value or _local_now()
    local_time = value.astimezone(ATTENDANCE_TZ).time() if value.tzinfo else value.time()
    for key, start_hour, end_hour, label, window in ATTENDANCE_SESSIONS:
        if time(start_hour, 0) <= local_time < time(end_hour, 0):
            return key, label, window
    return None, None, None


def _session_meta(attendance):
    """Read session history stored in the existing notes column.

    This deliberately avoids a schema change so existing production databases
    and existing attendance rows remain compatible.
    """
    raw = attendance.notes or ""
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get(SESSION_META_KEY), dict):
            sessions = data[SESSION_META_KEY]
            if "afternoon" not in sessions and isinstance(sessions.get("evening"), dict):
                sessions["afternoon"] = dict(sessions["evening"])
            if sessions.get("active_session") == "evening":
                sessions["active_session"] = "afternoon"
            return data
    except (TypeError, ValueError):
        pass
    return {SESSION_META_KEY: {}, "note": raw if raw else None}


def _save_session_meta(attendance, data):
    attendance.notes = json.dumps(data, separators=(",", ":"), default=str)


def _attendance_summary_from_sessions(sessions_out):
    """Classify the day from its two shift check-ins.

    Both shifts attended => PRESENT; one => HALF_DAY; none => ABSENT.
    Checkout completion is separately exposed so an open session is not
    mistaken for a completed shift.
    """
    attended = 0
    completed = 0
    open_sessions = 0
    for key in ("morning", "afternoon"):
        session = sessions_out.get(key) or {}
        check_in_raw = session.get("check_in_time")
        if not check_in_raw:
            continue
        attended += 1
        check_out_raw = session.get("check_out_time")
        try:
            check_in = datetime.fromisoformat(str(check_in_raw).replace("Z", "+00:00"))
            check_out = (
                datetime.fromisoformat(str(check_out_raw).replace("Z", "+00:00"))
                if check_out_raw else None
            )
            if check_in.tzinfo is None:
                check_in = check_in.replace(tzinfo=ATTENDANCE_TZ)
            if check_out is not None and check_out.tzinfo is None:
                check_out = check_out.replace(tzinfo=ATTENDANCE_TZ)
        except (TypeError, ValueError):
            check_out = None
            check_in = None
        if check_in is not None and check_out is not None and check_out >= check_in:
            completed += 1
        else:
            open_sessions += 1

    return {
        "attendance_status": "PRESENT" if attended == 2 else ("HALF_DAY" if attended == 1 else "ABSENT"),
        "attended_sessions": attended,
        "completed_sessions": completed,
        "open_sessions": open_sessions,
        "required_sessions": 2,
        "attendance_complete": attended == 2 and completed == 2,
    }


def _apply_attendance_status(attendance, sessions_out=None):
    if sessions_out is None:
        sessions_out, _ = _session_breakdown(attendance)
    summary = _attendance_summary_from_sessions(sessions_out)
    existing_status = getattr(attendance.status, "value", attendance.status)
    # An approved leave/manual leave status must not be converted into Absent
    # merely because the worker has no shift check-in snapshots.
    if str(existing_status).upper() == "LEAVE" and summary["attended_sessions"] == 0:
        summary["attendance_status"] = "LEAVE"
        summary["attendance_complete"] = False
        attendance.status = AttendanceStatus.LEAVE
    else:
        attendance.status = AttendanceStatus(summary["attendance_status"])
    return summary


def _session_breakdown(attendance):
    """Per-session (morning/evening) hours + status for one Attendance row.

    Single source of truth for turning the JSON session meta into
    (sessions_out, total_hours) — used by every endpoint that needs a
    correct multi-session total, so a fix here can't drift out of sync
    across endpoints the way the payroll-undercount bug did (each endpoint
    had its own copy of "sum working_hours" with only one copy fixed).

    Returns (sessions_out: dict, total_hours: float) where sessions_out is
    keyed by session key ("morning"/"evening") with label/window/times/hours,
    including live elapsed time for a currently open session.
    """
    meta = _session_meta(attendance)
    session_data = meta.get(SESSION_META_KEY, {})
    sessions_out = {}
    total_hours = 0.0

    for session_index, (key, _start, _end, label, window) in enumerate(ATTENDANCE_SESSIONS):
        s = session_data.get(key)
        if key == "afternoon" and not s:
            s = session_data.get("evening")
        if not s:
            continue
        hours = float(s.get("working_hours") or 0.0)
        total_hours += hours
        sessions_out[key] = {
            "session_key": key,
            "session_index": session_index,
            "label": label,
            "window": window,
            "check_in_time": s.get("check_in_time"),
            "check_out_time": s.get("check_out_time"),
            "working_hours": hours,
        }

    # Older rows pre-date per-session metadata. Preserve their scalar session,
    # even when the historical timestamp is outside the new check-in windows.
    if not sessions_out and attendance.check_in_time:
        legacy_key = "morning" if attendance.check_in_time.time() < time(14, 0) else "afternoon"
        legacy_entry = next(item for item in ATTENDANCE_SESSIONS if item[0] == legacy_key)
        legacy_label, legacy_window = legacy_entry[3], legacy_entry[4]
        sessions_out[legacy_key] = {
                "session_key": legacy_key,
                "session_index": 0 if legacy_key == "morning" else 1,
                "label": legacy_label,
                "window": legacy_window,
                "check_in_time": _serialize_attendance_time(attendance.check_in_time),
                "check_out_time": _serialize_attendance_time(attendance.check_out_time),
                "working_hours": float(attendance.working_hours or 0.0),
            }

    active_session = session_data.get("active_session")
    if active_session == "evening":
        active_session = "afternoon"
    if active_session and attendance.check_in_time and not attendance.check_out_time:
        # An active session starts with working_hours=0 in the database, but
        # the UI/payroll must still show elapsed time after an app-data clear.
        # Update the existing session entry when it is already present in the
        # session metadata instead of only adding elapsed time for a missing key.
        match = next((item for item in ATTENDANCE_SESSIONS if item[0] == active_session), None)
        live_end = _local_now().replace(tzinfo=None)
        if match is not None:
            live_end = min(live_end, datetime.combine(attendance.attendance_date, time(match[2], 0)))
        elapsed = max(0.0, (live_end - attendance.check_in_time).total_seconds() / 3600)
        existing = sessions_out.get(active_session)
        if existing is not None:
            previous_hours = float(existing.get("working_hours") or 0.0)
            existing["check_in_time"] = existing.get(
                "check_in_time",
                attendance.check_in_time.isoformat(),
            )
            existing["check_out_time"] = None
            existing["working_hours"] = elapsed
            total_hours += elapsed - previous_hours
        else:
            match = next((x for x in ATTENDANCE_SESSIONS if x[0] == active_session), None)
            sessions_out[active_session] = {
                "label": match[3] if match else active_session.title(),
                "window": match[4] if match else "",
                "check_in_time": attendance.check_in_time.isoformat(),
                "check_out_time": None,
                "working_hours": elapsed,
            }
            total_hours += elapsed

    if not sessions_out and attendance.working_hours:
        # Fall back for rows saved before per-session meta existed.
        total_hours = float(attendance.working_hours)

    return sessions_out, round(total_hours, 2)


def _completed_session_message(meta, current_key):
    sessions = meta.get(SESSION_META_KEY, {})
    if current_key == "afternoon" and "afternoon" not in sessions:
        sessions = {**sessions, "afternoon": sessions.get("evening")}
    session = sessions.get(current_key)
    if session and session.get("check_in_time"):
        label = session.get("label", current_key.title())
        remaining = [
            f"{session_label} ({window})"
            for key, _start, _end, session_label, window in ATTENDANCE_SESSIONS
            if key != current_key and not sessions.get(key, {}).get("check_in_time")
        ]
        next_text = f" Try {remaining[0]}." if remaining else " Both shifts are already marked for today."
        return f"{label} attendance already marked for today.{next_text}"
    return None

# ==================== PYDANTIC MODELS FOR WORKERS ====================

class WorkerCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    phone: Optional[str] = Field(default="", max_length=20)
    address: Optional[str] = Field(default="", max_length=500)
    salary: float = Field(..., gt=0)
    assigned_work: Optional[str] = Field(default="", max_length=200)
    position: Optional[str] = Field(default="Staff", max_length=100)
    pin: str = Field(..., min_length=4, max_length=4, pattern=r"^[0-9]{4}$")

class WorkerUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=100)
    phone: Optional[str] = Field(default=None, max_length=20)
    address: Optional[str] = Field(default=None, max_length=500)
    salary: Optional[float] = Field(default=None, gt=0)
    assigned_work: Optional[str] = Field(default=None, max_length=200)
    position: Optional[str] = Field(default=None, max_length=100)
    pin: Optional[str] = Field(default=None, min_length=4, max_length=4, pattern=r"^[0-9]{4}$")

def _worker_public_payload(worker) -> dict:
    """Return worker profile fields without disclosing the attendance PIN."""
    return {
        "id": worker.id,
        "shopkeeper_id": worker.shopkeeper_id,
        "name": worker.name or "Worker",
        "phone": worker.phone or "",
        "address": worker.address or "",
        "salary": float(worker.salary or 0),
        "assigned_work": worker.assigned_work or "",
        "position": worker.position or "Staff",
        "join_date": worker.join_date.isoformat() if worker.join_date else None,
        "status": worker.status or "active",
    }

# ==================== WORKER MANAGEMENT ====================

@router.post("/workers")
def create_worker(
    worker_data: WorkerCreate,
    user_id: int = Depends(owner_shop_id),
    db: Session = Depends(get_db)
):
    """Create a new worker for a shopkeeper"""
    pin = ensure_unique_worker_pin(db, shop_id=user_id, pin=worker_data.pin)
    worker = Worker(
        shopkeeper_id=user_id,
        **{**worker_data.dict(), "pin": pin}
    )
    db.add(worker)
    try:
        db.commit()
        db.refresh(worker)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="This attendance PIN is already assigned to another worker in your shop.",
        ) from exc
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Failed to create worker')
        raise HTTPException(status_code=500, detail="Failed to create worker. Please try again.") from e
    return _worker_public_payload(worker)

@router.get("/workers")
def get_workers(
    user_id: int = Depends(owner_shop_id),
    db: Session = Depends(get_db)
):
    """Return worker records for the authenticated shopkeeper only."""
    try:
        # Select named columns explicitly rather than serializing SQLAlchemy ORM
        # instances. This keeps the response contract stable and avoids exposing
        # relationship internals while ensuring decimals/dates become JSON values.
        rows = (
            db.query(
                Worker.id,
                Worker.shopkeeper_id,
                Worker.name,
                Worker.phone,
                Worker.address,
                Worker.salary,
                Worker.assigned_work,
                Worker.position,
                Worker.join_date,
                Worker.status,
            )
            .filter(
                Worker.shopkeeper_id == user_id,
                func.lower(func.coalesce(Worker.status, "active")) == "active",
            )
            .order_by(Worker.id.asc())
            .all()
        )
        return [_worker_public_payload(row) for row in rows]
    except Exception as exc:
        db.rollback()
        logger.exception(
            "Failed to load attendance workers for authenticated shopkeeper_id=%s",
            user_id,
        )
        raise HTTPException(
            status_code=503,
            detail="Worker data is temporarily unavailable. Please try again shortly.",
        ) from exc

@router.put("/workers/{worker_id}")
def update_worker(
    worker_id: int,
    data: WorkerUpdate,
    user_id: int = Depends(owner_shop_id),
    db: Session = Depends(get_db)
):
    """Update worker details belonging to the authenticated shopkeeper."""
    worker = db.query(Worker).filter(
        Worker.id == worker_id,
        Worker.shopkeeper_id == user_id,
    ).first()
    if not worker:
        raise HTTPException(status_code=404, detail="Worker not found")
    
    update_data = data.dict(exclude_unset=True, exclude_none=True)
    if update_data.get("pin") is not None:
        update_data["pin"] = ensure_unique_worker_pin(
            db, shop_id=user_id, pin=update_data["pin"], exclude_worker_id=worker_id
        )
    for key, value in update_data.items():
        setattr(worker, key, value)
    try:
        db.commit()
        db.refresh(worker)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="This attendance PIN is already assigned to another worker in your shop.",
        ) from exc
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Failed to update worker')
        raise HTTPException(status_code=500, detail="Failed to update worker. Please try again.") from e
    return _worker_public_payload(worker)

@router.delete("/workers/{worker_id}")
def delete_worker(
    worker_id: int,
    user_id: int = Depends(owner_shop_id),
    db: Session = Depends(get_db)
):
    """Permanently remove the worker profile while retaining attributable history."""
    from worker_deletion import hard_delete_worker

    try:
        result = hard_delete_worker(db, shop_id=user_id, worker_id=worker_id)
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        logging.getLogger(__name__).exception("Failed to hard-delete worker")
        raise HTTPException(status_code=500, detail="Failed to remove worker. Please try again.") from exc

    return {
        "success": True,
        **result,
        "deleted": True,
        "message": "Worker profile and access were permanently removed. Historical sales, attendance and leave records remain available.",
    }

# ==================== PYDANTIC MODELS ====================

class CheckInOut(BaseModel):
    employee_id: int
    check_in: bool = True  # True for check-in, False for check-out

class AttendanceRecord(BaseModel):
    employee_id: int
    attendance_date: str
    status: str  # PRESENT, ABSENT, LEAVE, HALF_DAY
    notes: Optional[str] = None


class AttendanceSessionSync(BaseModel):
    """Idempotent snapshot sync for one of the two fixed daily shifts."""
    worker_id: int
    attendance_date: str
    session_index: int = Field(ge=0, le=1)
    check_in_time: Optional[datetime] = None
    check_out_time: Optional[datetime] = None
    working_hours: Optional[float] = Field(default=None, ge=0)
    status: str = "PRESENT"
    operation_id: Optional[str] = None


class LeaveRequestCreate(BaseModel):
    employee_id: int
    leave_type: str  # VACATION, SICK, PERSONAL
    from_date: str
    to_date: str
    reason: Optional[str] = None

class AttendanceResponse(BaseModel):
    id: int
    employee_id: int
    attendance_date: date
    check_in_time: Optional[datetime] = None
    check_out_time: Optional[datetime] = None
    status: str
    working_hours: float

    class Config:
        from_attributes = True

# ==================== CHECK-IN/CHECK-OUT ====================

@router.post("/check-in")
def employee_check_in(
    employee_id: int = Query(...),
    db: Session = Depends(get_db),
    current_user_id: int = Depends(check_current_user)
):
    """Check in once per morning/afternoon/evening session.

    The active session is represented by the existing check_in_time and
    check_out_time fields. Completed sessions are retained in notes as JSON,
    so clearing mobile app data does not reset the server-side state.
    """
    employee = db.query(Worker).filter(Worker.id == employee_id).with_for_update().first()
    is_worker = employee is not None

    if not employee:
        employee = db.query(User).filter(User.id == employee_id).first()

    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    if is_worker:
        if employee.shopkeeper_id != current_user_id:
            raise HTTPException(status_code=403, detail="You can only check in your own workers")
    else:
        if employee_id != current_user_id:
            raise HTTPException(status_code=403, detail="You can only check in yourself")

    today = _local_now().date()
    now = _local_now()
    session_key, session_label, session_window = _session_for_time(now)
    if not session_key:
        raise HTTPException(
            status_code=400,
            detail="Attendance check-in is available only during Morning (9:00 AM–2:00 PM) or Afternoon (2:00 PM–11:00 PM).",
        )

    actual_employee_id = employee.shopkeeper_id if is_worker else employee_id
    worker_id_to_store = employee.id if is_worker else None

    attendance = db.query(Attendance).filter(
        and_(
            Attendance.employee_id == actual_employee_id,
            Attendance.attendance_date == today,
            Attendance.worker_id == worker_id_to_store if worker_id_to_store is not None else True
        )
    ).first()

    if not attendance:
        attendance = Attendance(
            employee_id=actual_employee_id,
            worker_id=worker_id_to_store,
            attendance_date=today,
            check_in_time=now.replace(tzinfo=None),
            status="PRESENT",
            working_hours=0.0
        )
        meta = {SESSION_META_KEY: {}}
        meta[SESSION_META_KEY][session_key] = {
            "label": session_label,
            "window": session_window,
            "check_in_time": now.isoformat(),
            "check_out_time": None,
            "working_hours": 0.0,
        }
        _save_session_meta(attendance, meta)
        db.add(attendance)
    else:
        meta = _session_meta(attendance)
        completed_message = _completed_session_message(meta, session_key)
        if completed_message:
            raise HTTPException(status_code=400, detail=completed_message)

        # If the current row is still active, do not create a duplicate check-in.
        if attendance.check_in_time and not attendance.check_out_time:
            active_meta = meta.get(SESSION_META_KEY, {})
            active_label = active_meta.get("active_session", session_label)
            raise HTTPException(status_code=400, detail=f"{active_label.title()} attendance is currently checked in. Please check out before starting another session.")

        # The previous session is completed. Reuse the existing attendance row
        # for the new active session and retain the completed session in notes.
        attendance.check_in_time = now.replace(tzinfo=None)
        attendance.check_out_time = None
        attendance.working_hours = 0.0
        meta.setdefault(SESSION_META_KEY, {})[session_key] = {
            "label": session_label,
            "window": session_window,
            "check_in_time": now.isoformat(),
            "check_out_time": None,
            "working_hours": 0.0,
        }
        meta[SESSION_META_KEY]["active_session"] = session_key
        _save_session_meta(attendance, meta)
        if attendance.status == "ABSENT":
            attendance.status = "PRESENT"

    try:
        meta = _session_meta(attendance)
        meta.setdefault(SESSION_META_KEY, {})["active_session"] = session_key
        _save_session_meta(attendance, meta)
        sessions_out, _total_hours = _session_breakdown(attendance)
        attendance_summary = _apply_attendance_status(attendance, sessions_out)
        db.flush()
        sync_event = append_sync_event(db, {
            "event_id": str(uuid.uuid4()),
            "type": "attendance.changed",
            "shop_id": actual_employee_id,
            "attendance_id": attendance.id,
            "employee_id": actual_employee_id,
            "worker_id": worker_id_to_store,
            "attendance_date": str(attendance.attendance_date),
            "check_in_time": _serialize_attendance_time(attendance.check_in_time),
            "check_out_time": _serialize_attendance_time(attendance.check_out_time),
            "status": str(attendance.status),
            "change": "check_in",
        })
        db.commit()
        db.refresh(attendance)
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Check-in failed')
        raise HTTPException(status_code=500, detail="Check-in failed. Please try again.")

    publish_realtime_event(sync_event)
    return {
        "message": f"{session_label} check-in successful",
        "employee_id": actual_employee_id,
        "worker_id": worker_id_to_store,
        "session": session_key,
        "session_label": session_label,
        "session_window": session_window,
        "check_in_time": attendance.check_in_time,
        "check_out_time": attendance.check_out_time,
        "status": attendance.status.value if hasattr(attendance.status, "value") else str(attendance.status),
        **attendance_summary,
        "can_check_out": True
    }

@router.post("/check-out")
def employee_check_out(
    employee_id: int = Query(...),
    db: Session = Depends(get_db),
    current_user_id: int = Depends(check_current_user)
):
    """Check out the currently active attendance session."""
    employee = db.query(Worker).filter(Worker.id == employee_id).with_for_update().first()
    is_worker = employee is not None

    if not employee:
        employee = db.query(User).filter(User.id == employee_id).first()

    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    if is_worker:
        if employee.shopkeeper_id != current_user_id:
            raise HTTPException(status_code=403, detail="You can only check out your own workers")
    else:
        if employee_id != current_user_id:
            raise HTTPException(status_code=403, detail="You can only check out yourself")

    today = _local_now().date()
    actual_employee_id = employee.shopkeeper_id if is_worker else employee_id
    worker_id_to_store = employee.id if is_worker else None

    attendance = db.query(Attendance).filter(
        and_(
            Attendance.employee_id == actual_employee_id,
            Attendance.attendance_date == today,
            Attendance.worker_id == worker_id_to_store if worker_id_to_store is not None else True
        )
    ).with_for_update().first()

    if not attendance or not attendance.check_in_time:
        raise HTTPException(status_code=400, detail="No active check-in found for today")

    if attendance.check_out_time:
        meta = _session_meta(attendance)
        active_session = meta.get(SESSION_META_KEY, {}).get("active_session")
        if active_session:
            label = next((x[3] for x in ATTENDANCE_SESSIONS if x[0] == active_session), active_session.title())
            raise HTTPException(status_code=400, detail=f"{label} attendance is already checked out. Try the next session when its time starts.")
        raise HTTPException(status_code=400, detail="Attendance is already checked out. Try the next session when its time starts.")

    meta = _session_meta(attendance)
    sessions = meta.setdefault(SESSION_META_KEY, {})
    active_session = sessions.get("active_session")
    if active_session == "evening":
        active_session = "afternoon"
    if not active_session:
        active_session, session_label, session_window = _session_for_time(attendance.check_in_time)
    else:
        match = next((x for x in ATTENDANCE_SESSIONS if x[0] == active_session), None)
        session_label = match[3] if match else active_session.title()
        session_window = match[4] if match else ""
    if not active_session:
        raise HTTPException(status_code=409, detail="The active attendance shift could not be identified.")
    match = next((x for x in ATTENDANCE_SESSIONS if x[0] == active_session), None)
    if match is None:
        raise HTTPException(status_code=409, detail="The active attendance shift is not supported.")
    now = min(
        _local_now().replace(tzinfo=None),
        datetime.combine(today, time(match[2], 0)),
    )
    if now < attendance.check_in_time:
        raise HTTPException(status_code=409, detail="Checkout time cannot be before check-in time.")
    attendance.check_out_time = now
    duration = attendance.check_out_time - attendance.check_in_time
    session_hours = max(0.0, duration.total_seconds() / 3600)
    attendance.working_hours = session_hours

    if active_session:
        sessions[active_session] = {
            "label": session_label,
            "window": session_window,
            "check_in_time": sessions.get(active_session, {}).get("check_in_time", attendance.check_in_time.isoformat()),
            "check_out_time": now.isoformat(),
            "working_hours": session_hours,
        }
    sessions.pop("active_session", None)
    _save_session_meta(attendance, meta)
    sessions_out, _total_hours = _session_breakdown(attendance)
    attendance_summary = _apply_attendance_status(attendance, sessions_out)

    try:
        db.flush()
        sync_event = append_sync_event(db, {
            "event_id": str(uuid.uuid4()),
            "type": "attendance.changed",
            "shop_id": actual_employee_id,
            "attendance_id": attendance.id,
            "employee_id": actual_employee_id,
            "worker_id": worker_id_to_store,
            "attendance_date": str(attendance.attendance_date),
            "check_in_time": _serialize_attendance_time(attendance.check_in_time),
            "check_out_time": _serialize_attendance_time(attendance.check_out_time),
            "status": str(attendance.status),
            "change": "check_out",
        })
        db.commit()
        db.refresh(attendance)
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Check-out failed')
        raise HTTPException(status_code=500, detail="Check-out failed. Please try again.")

    publish_realtime_event(sync_event)
    return {
        "message": f"{session_label} check-out successful",
        "employee_id": actual_employee_id,
        "worker_id": worker_id_to_store,
        "session": active_session,
        "session_label": session_label,
        "check_out_time": attendance.check_out_time,
        "working_hours": attendance.working_hours,
        **attendance_summary,
        "can_check_in_next_session": True
    }


@router.post("/sync-session")
def sync_worker_attendance_session(
    record: AttendanceSessionSync,
    db: Session = Depends(get_db),
    current_user_id: int = Depends(check_current_user),
):
    """Persist an offline session snapshot without replacing its original timestamps.

    Local-first check-in/out times must not be replaced by the time the queued
    request eventually reaches the server. This endpoint is tenant-scoped and
    idempotent for each operation_id while retaining the existing daily-row schema.
    """
    worker = db.query(Worker).filter(
        Worker.id == record.worker_id,
        Worker.shopkeeper_id == current_user_id,
    ).with_for_update().first()
    if not worker:
        raise HTTPException(status_code=404, detail="Worker not found for this shop")

    try:
        attendance_date = date.fromisoformat(record.attendance_date)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="attendance_date must be YYYY-MM-DD") from exc

    session_key, session_label, session_window = (
        ATTENDANCE_SESSIONS[record.session_index][0],
        ATTENDANCE_SESSIONS[record.session_index][3],
        ATTENDANCE_SESSIONS[record.session_index][4],
    )

    def local_aware(value: Optional[datetime]) -> Optional[datetime]:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=ATTENDANCE_TZ)
        return value.astimezone(ATTENDANCE_TZ)

    def stored_naive(value: Optional[datetime]) -> Optional[datetime]:
        value = local_aware(value)
        return value.replace(tzinfo=None) if value is not None else None

    attendance = db.query(Attendance).filter(
        Attendance.employee_id == worker.shopkeeper_id,
        Attendance.worker_id == worker.id,
        Attendance.attendance_date == attendance_date,
    ).first()
    if attendance is None:
        attendance = Attendance(
            employee_id=worker.shopkeeper_id,
            worker_id=worker.id,
            attendance_date=attendance_date,
            status="PRESENT",
            working_hours=0.0,
        )
        db.add(attendance)

    meta = _session_meta(attendance)
    session_map = meta.setdefault(SESSION_META_KEY, {})
    previous = session_map.get(session_key)
    if not isinstance(previous, dict):
        previous = {}

    seen_operations = meta.setdefault("_retail_mind_synced_operations", [])
    operation_id = (record.operation_id or "").strip()
    if operation_id and operation_id in seen_operations:
        _sessions, total_hours = _session_breakdown(attendance)
        return {
            "synced": True,
            "duplicate": True,
            "worker_id": worker.id,
            "attendance_date": attendance_date.isoformat(),
            "session_key": session_key,
            "total_working_hours": round(total_hours, 2),
            **_attendance_summary_from_sessions({
                key: value for key, value in _session_meta(attendance).get(SESSION_META_KEY, {}).items()
                if key in {"morning", "afternoon"} and isinstance(value, dict)
            }),
        }

    check_in = local_aware(record.check_in_time)
    if check_in is None and previous.get("check_in_time"):
        try:
            check_in = local_aware(datetime.fromisoformat(str(previous["check_in_time"]).replace("Z", "+00:00")))
        except (TypeError, ValueError):
            check_in = None
    if check_in is None:
        raise HTTPException(
            status_code=422,
            detail="The offline attendance session has no check-in timestamp; refresh attendance and retry.",
        )
    _shift_start_hour, shift_end_hour = ((9, 14) if record.session_index == 0 else (14, 23))
    shift_end_at = datetime.combine(
        attendance_date, time(shift_end_hour, 0), tzinfo=ATTENDANCE_TZ
    )

    # This endpoint also drains durable outbox entries created by older app
    # releases. Do not reject their original check-in timestamp merely because
    # it predates the new shift windows; the current UI blocks new check-ins
    # outside 09:00–23:00. Preserve old history and keep checkout >= check-in.
    incoming_check_out = local_aware(record.check_out_time)
    if incoming_check_out is not None:
        incoming_check_out = min(incoming_check_out, max(shift_end_at, check_in))
    old_check_out = None
    if previous.get("check_out_time"):
        try:
            old_check_out = local_aware(datetime.fromisoformat(str(previous["check_out_time"]).replace("Z", "+00:00")))
        except (TypeError, ValueError):
            old_check_out = None
    # A retry of an older check-in must not erase a checkout already synced.
    # Cap an already-stored legacy checkout too, but never move it before check-in.
    if old_check_out is not None:
        old_check_out = min(old_check_out, max(shift_end_at, check_in))
    check_out = incoming_check_out or old_check_out
    if check_out is not None and check_out < check_in:
        raise HTTPException(status_code=422, detail="Checkout time cannot be before check-in time.")

    # The server computes hours from the validated timestamps. A stale or
    # manipulated client working_hours value must not exceed the shift window.
    if check_out is not None:
        session_hours = max(0.0, (check_out - check_in).total_seconds() / 3600.0)
    elif record.working_hours is not None:
        session_hours = max(0.0, float(record.working_hours))
    else:
        session_hours = float(previous.get("working_hours") or 0.0)

    incoming = {
        "label": session_label,
        "window": session_window,
        "check_in_time": check_in.isoformat(),
        "check_out_time": check_out.isoformat() if check_out else None,
        "working_hours": round(session_hours, 6),
    }
    session_changed = any(previous.get(key) != incoming.get(key) for key in incoming)
    session_map[session_key] = incoming

    if check_out is None:
        session_map["active_session"] = session_key
    elif session_map.get("active_session") == session_key:
        session_map.pop("active_session", None)

    if operation_id:
        seen_operations.append(operation_id)
        meta["_retail_mind_synced_operations"] = seen_operations[-100:]

    _save_session_meta(attendance, meta)
    # Derive the daily status from the two shift check-ins, not the legacy
    # per-session status sent by an older client.
    attendance_summary = _apply_attendance_status(
        attendance,
        {
            key: value
            for key, value in session_map.items()
            if key in {"morning", "afternoon"} and isinstance(value, dict)
        },
    )

    # Keep the legacy scalar columns aligned with the active or latest session;
    # payroll uses the full session metadata, so multi-session hours stay intact.
    active_key = session_map.get("active_session")
    display_key = active_key if active_key in session_map else None
    if display_key is None:
        candidates = [
            (key, value) for key, value in session_map.items()
            if key in {entry[0] for entry in ATTENDANCE_SESSIONS} and isinstance(value, dict)
        ]
        if candidates:
            display_key = max(candidates, key=lambda item: str(item[1].get("check_in_time") or ""))[0]
    display_session = session_map.get(display_key, incoming) if display_key else incoming
    try:
        display_in = local_aware(datetime.fromisoformat(str(display_session.get("check_in_time")).replace("Z", "+00:00")))
    except (TypeError, ValueError):
        display_in = check_in
    try:
        display_out_raw = display_session.get("check_out_time")
        display_out = local_aware(datetime.fromisoformat(str(display_out_raw).replace("Z", "+00:00"))) if display_out_raw else None
    except (TypeError, ValueError):
        display_out = check_out
    attendance.check_in_time = stored_naive(display_in)
    attendance.check_out_time = stored_naive(display_out)
    attendance.working_hours = float(display_session.get("working_hours") or 0.0)

    sync_event = None
    try:
        if session_changed:
            db.flush()
            sync_event = append_sync_event(db, {
                "event_id": str(uuid.uuid4()),
                "type": "attendance.changed",
                "shop_id": int(worker.shopkeeper_id),
                "attendance_id": int(attendance.id),
                "employee_id": int(worker.shopkeeper_id),
                "worker_id": int(worker.id),
                "attendance_date": attendance_date.isoformat(),
                "check_in_time": _serialize_attendance_time(attendance.check_in_time),
                "check_out_time": _serialize_attendance_time(attendance.check_out_time),
                "status": str(attendance.status),
                "change": "offline_session_sync",
                "session_key": session_key,
            })
        db.commit()
        db.refresh(attendance)
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail="Failed to synchronize worker attendance session.") from exc

    if sync_event is not None:
        publish_realtime_event(sync_event)
    _sessions, total_hours = _session_breakdown(attendance)
    return {
        "synced": True,
        "duplicate": False,
        "worker_id": worker.id,
        "attendance_date": attendance_date.isoformat(),
        "session_key": session_key,
        "total_working_hours": round(total_hours, 2),
        **attendance_summary,
    }

# ==================== ATTENDANCE RECORDS ====================

@router.post("/record-manual")
def record_manual_attendance(
    record: AttendanceRecord,
    db: Session = Depends(get_db),
    current_user_id: int = Depends(check_current_user)
):
    """Manually record attendance"""
    employee = db.query(Worker).filter(Worker.id == record.employee_id).with_for_update().first()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")
    
    if employee.shopkeeper_id != current_user_id:
        raise HTTPException(status_code=403, detail="You can only record attendance for your own workers")
    
    att_date = datetime.strptime(record.attendance_date, "%Y-%m-%d").date()
    
    VALID_STATUSES = {"PRESENT", "ABSENT", "LEAVE", "HALF_DAY", "LATE"}
    normalized_status = record.status.upper()
    if normalized_status not in VALID_STATUSES:
        STATUS_MAP = {"present": "PRESENT", "absent": "ABSENT", "leave": "LEAVE",
                      "half_day": "HALF_DAY", "halfday": "HALF_DAY", "late": "LATE"}
        normalized_status = STATUS_MAP.get(record.status.lower(), "PRESENT")
    
    worker_id = employee.id
    employee_user_id = employee.shopkeeper_id

    existing = db.query(Attendance).filter(
        and_(
            Attendance.worker_id == worker_id,
            Attendance.attendance_date == att_date
        )
    ).with_for_update().first()

    if existing:
        existing.employee_id = employee_user_id
        existing.worker_id = worker_id
        existing.status = normalized_status.upper().replace('-', '_')
        existing.notes = record.notes
        attendance_record = existing
        db.add(existing)
    else:
        attendance_record = Attendance(
            employee_id=employee_user_id,
            worker_id=worker_id,
            attendance_date=att_date,
            status=normalized_status.upper().replace('-', '_'),
            notes=record.notes
        )
        db.add(attendance_record)

    try:
        db.flush()
        sync_event = append_sync_event(db, {
            "event_id": str(uuid.uuid4()),
            "type": "attendance.changed",
            "shop_id": int(employee_user_id),
            "attendance_id": int(attendance_record.id),
            "employee_id": int(employee_user_id),
            "worker_id": int(worker_id),
            "attendance_date": str(att_date),
            "check_in_time": _serialize_attendance_time(attendance_record.check_in_time),
            "check_out_time": _serialize_attendance_time(attendance_record.check_out_time),
            "status": str(attendance_record.status),
            "change": "manual_record",
        })
        db.commit()
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Failed to record attendance')
        raise HTTPException(status_code=500, detail="Failed to record attendance. Please try again.")

    publish_realtime_event(sync_event)
    return {"message": "Attendance recorded successfully", "worker_id": record.employee_id, "status": normalized_status}

@router.get("/employee/{employee_id}")
def get_employee_attendance(
    employee_id: int,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user_id: int = Depends(check_current_user)
):
    """Get attendance records for an employee"""
    worker = db.query(Worker).filter(Worker.id == employee_id).first()
    archived_worker = None
    if worker:
        if worker.shopkeeper_id != current_user_id:
            raise HTTPException(status_code=403, detail="You can only view your own workers' attendance")
    else:
        archived_worker = db.query(WorkerIdentityArchive).filter(
            WorkerIdentityArchive.worker_id == employee_id,
            WorkerIdentityArchive.shop_id == current_user_id,
        ).first()
        if archived_worker is None and employee_id != current_user_id:
            raise HTTPException(status_code=404, detail="Employee not found")

    if worker or archived_worker:
        query = db.query(Attendance).filter(
            Attendance.employee_id == current_user_id,
            or_(Attendance.worker_id == employee_id, Attendance.worker_id_snapshot == employee_id),
        )
    else:
        query = db.query(Attendance).filter(Attendance.employee_id == employee_id)
    
    if from_date:
        from_dt = datetime.strptime(from_date, "%Y-%m-%d").date()
        query = query.filter(Attendance.attendance_date >= from_dt)
    
    if to_date:
        to_dt = datetime.strptime(to_date, "%Y-%m-%d").date()
        query = query.filter(Attendance.attendance_date <= to_dt)
    
    records = query.order_by(desc(Attendance.attendance_date)).all()

    # FIX (payroll correctness): Attendance.working_hours only ever reflects
    # the MOST RECENTLY completed/active session for that day (it gets
    # overwritten on every check-in/check-out - see employee_check_in /
    # employee_check_out above). With two sessions per day now supported,
    # a worker who does Morning (e.g. 4 hrs) then Evening (e.g. 4 hrs)
    # would have their Morning hours silently overwritten and lost from
    # any total that just reads `working_hours` directly - understating
    # their pay by half. The full per-session breakdown is already
    # durably stored in the JSON session meta (see _session_meta), so we
    # sum it here and expose it as `total_working_hours` alongside a
    # `sessions` breakdown, without changing the existing `working_hours`
    # field (kept for backward compatibility with any existing caller).
    records_out = []
    for r in records:
        sessions_out, total_hours = _session_breakdown(r)
        records_out.append({
            "id": r.id,
            "employee_id": r.employee_id,
            "worker_id": r.worker_id or r.worker_id_snapshot,
            "attendance_date": str(r.attendance_date),
            "check_in_time": _serialize_attendance_time(r.check_in_time),
            "check_out_time": _serialize_attendance_time(r.check_out_time),
            "status": r.status,
            "working_hours": float(r.working_hours or 0.0),  # last/active session only - kept for backward compat
            "total_working_hours": total_hours,               # correct value to use for payroll
            "sessions": sessions_out,
            **_attendance_summary_from_sessions(sessions_out),
        })
    
    return {
        "employee_id": employee_id,
        "records": records_out,
        "total_records": len(records_out)
    }

@router.get("/date/{date_str}")
def get_attendance_by_date(
    date_str: str,
    employee_id: Optional[int] = Query(None),
    current_user_id: int = Depends(check_current_user),
    db: Session = Depends(get_db)
):
    """Get all attendance records for a specific date (optionally filtered by employee_id)"""
    att_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    query = db.query(Attendance).filter(Attendance.attendance_date == att_date)

    if employee_id is not None:
        worker = db.query(Worker).filter(Worker.id == employee_id).first()
        archived_worker = db.query(WorkerIdentityArchive).filter(
            WorkerIdentityArchive.worker_id == employee_id,
            WorkerIdentityArchive.shop_id == current_user_id,
        ).first() if worker is None else None
        if worker is not None:
            if worker.shopkeeper_id != current_user_id:
                raise HTTPException(status_code=403, detail="You can only view your own workers' attendance")
            query = query.filter(or_(Attendance.worker_id == worker.id, Attendance.worker_id_snapshot == worker.id))
        elif archived_worker is not None:
            query = query.filter(Attendance.employee_id == current_user_id, Attendance.worker_id_snapshot == employee_id)
        else:
            if employee_id != current_user_id:
                raise HTTPException(status_code=404, detail="Employee not found")
            query = query.filter(Attendance.employee_id == current_user_id)
    else:
        query = query.filter(Attendance.employee_id == current_user_id)

    records = query.order_by(desc(Attendance.attendance_date)).all()
    present = sum(1 for r in records if r.status == "PRESENT")
    absent = sum(1 for r in records if r.status == "ABSENT")
    leave = sum(1 for r in records if r.status == "LEAVE")

    # 🔧 Enrich each record with the same per-session (morning/evening)
    # breakdown that get_employee_attendance already exposes. Previously
    # this "today" endpoint returned raw rows with no session detail at
    # all, so the mobile UI's per-session (Morning/Evening) cards had no
    # way to show correct status/hours for the shopkeeper's own attendance
    # — only for workers, since only the worker-attendance-history endpoint
    # included this. Both now agree.
    records_out = []
    for r in records:
        sessions_out, total_hours = _session_breakdown(r)
        records_out.append({
            "id": r.id,
            "employee_id": r.employee_id,
            "worker_id": r.worker_id,
            "attendance_date": str(r.attendance_date),
            "check_in_time": r.check_in_time.isoformat() if r.check_in_time else None,
            "check_out_time": r.check_out_time.isoformat() if r.check_out_time else None,
            "status": r.status,
            "working_hours": float(r.working_hours or 0.0),
            "total_working_hours": total_hours,
            "sessions": sessions_out,
            **_attendance_summary_from_sessions(sessions_out),
        })

    return {
        "date": att_date,
        "total_records": len(records),
        "present": present,
        "absent": absent,
        "leave": leave,
        "half_day": sum(1 for r in records if r.status == AttendanceStatus.HALF_DAY),
        "records": records_out
    }

# ==================== LEAVE MANAGEMENT ====================

@router.post("/leave-request")
def request_leave(
    leave_request: LeaveRequestCreate,
    current_user_id: int = Depends(check_current_user),
    db: Session = Depends(get_db)
):
    """Request leave for a worker owned by the authenticated shopkeeper."""
    employee = db.query(Worker).filter(Worker.id == leave_request.employee_id).first()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    if employee.shopkeeper_id != current_user_id:
        raise HTTPException(status_code=403, detail="You can only request leave for your own workers")

    try:
        from_dt = datetime.strptime(leave_request.from_date, "%Y-%m-%d").date()
        to_dt = datetime.strptime(leave_request.to_date, "%Y-%m-%d").date()
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=422,
            detail="from_date and to_date must use YYYY-MM-DD format.",
        ) from exc
    if to_dt < from_dt:
        raise HTTPException(status_code=400, detail="End date cannot be before start date")

    valid_leave_types = {"VACATION", "SICK", "PERSONAL"}
    leave_type_map = {
        "casual": "PERSONAL", "cl": "PERSONAL", "annual": "VACATION",
        "earned": "VACATION", "medical": "SICK", "sl": "SICK",
        "vacation": "VACATION", "sick": "SICK", "personal": "PERSONAL"
    }
    normalized_leave_type = leave_request.leave_type.upper()
    if normalized_leave_type not in valid_leave_types:
        normalized_leave_type = leave_type_map.get(leave_request.leave_type.lower())
    if normalized_leave_type not in valid_leave_types:
        raise HTTPException(status_code=422, detail="leave_type must be VACATION, SICK, or PERSONAL.")

    db_leave = LeaveRequest(
        employee_id=employee.shopkeeper_id,
        worker_id=employee.id,
        leave_type=normalized_leave_type,
        from_date=from_dt,
        to_date=to_dt,
        reason=leave_request.reason,
        status="PENDING"
    )
    db.add(db_leave)
    try:
        db.commit()
        db.refresh(db_leave)
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Failed to create leave request')
        raise HTTPException(status_code=500, detail="Failed to create leave request. Please try again.")
    return db_leave

@router.get("/leave-requests")
def get_leave_requests(
    employee_id: Optional[int] = None,
    status: Optional[str] = None,
    current_user_id: int = Depends(check_current_user),
    db: Session = Depends(get_db)
):
    """Get leave requests scoped to the authenticated shopkeeper."""
    query = db.query(LeaveRequest).filter(LeaveRequest.employee_id == current_user_id)

    if employee_id is not None:
        worker = db.query(Worker).filter(Worker.id == employee_id).first()
        archived_worker = db.query(WorkerIdentityArchive).filter(
            WorkerIdentityArchive.worker_id == employee_id,
            WorkerIdentityArchive.shop_id == current_user_id,
        ).first() if worker is None else None
        if worker and worker.shopkeeper_id != current_user_id:
            raise HTTPException(status_code=403, detail="You can only view your own workers' leave requests")
        if not worker and not archived_worker and employee_id != current_user_id:
            raise HTTPException(status_code=404, detail="Employee not found")
        if worker:
            query = query.filter(or_(LeaveRequest.worker_id == worker.id, LeaveRequest.worker_id_snapshot == worker.id))
        elif archived_worker:
            query = query.filter(LeaveRequest.worker_id_snapshot == employee_id)
        else:
            query = query.filter(LeaveRequest.worker_id.is_(None))

    if status:
        query = query.filter(LeaveRequest.status == status)

    requests = query.order_by(desc(LeaveRequest.created_at)).all()
    return {"leave_requests": requests, "total": len(requests)}

@router.put("/leave-request/{leave_id}/approve")
def approve_leave(
    leave_id: int,
    db: Session = Depends(get_db),
    current_user_id: int = Depends(check_current_user)
):
    """Approve leave request"""
    leave = db.query(LeaveRequest).filter(
        LeaveRequest.id == leave_id
    ).with_for_update().first()
    if not leave:
        raise HTTPException(status_code=404, detail="Leave request not found")
    # Check tenant ownership before returning the request's current status.
    if leave.employee_id != current_user_id:
        raise HTTPException(status_code=403, detail="You can only approve leave for yourself or your workers")
    leave_status = getattr(leave.status, "value", leave.status)
    if str(leave_status).upper() != "PENDING":
        raise HTTPException(
            status_code=409,
            detail=f"Only pending leave requests can be approved (current status: {leave_status}).",
        )
    
    leave.status = "APPROVED"
    
    from_date = leave.from_date if isinstance(leave.from_date, date) else leave.from_date.date()
    to_date = leave.to_date if isinstance(leave.to_date, date) else leave.to_date.date()
    current = from_date
    while current <= to_date:
        existing = db.query(Attendance).filter(
            and_(
            Attendance.employee_id == leave.employee_id,
            Attendance.attendance_date == current,
            (Attendance.worker_id == leave.worker_id) if leave.worker_id is not None
            else Attendance.worker_id.is_(None),
            )
        ).first()
        
        if not existing:
            attendance = Attendance(
            employee_id=leave.employee_id,
            worker_id=leave.worker_id,
            attendance_date=current,
            status="LEAVE"
            )
            db.add(attendance)
    
        current += timedelta(days=1)
    
    try:
        db.commit()
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Failed to approve leave')
        raise HTTPException(status_code=500, detail="Failed to approve leave. Please try again.")

    return {"message": "Leave approved"}

@router.put("/leave-request/{leave_id}/reject")
def reject_leave(
    leave_id: int,
    db: Session = Depends(get_db),
    current_user_id: int = Depends(check_current_user)
):
    """Reject leave request"""
    leave = db.query(LeaveRequest).filter(
        LeaveRequest.id == leave_id
    ).with_for_update().first()
    if not leave:
        raise HTTPException(status_code=404, detail="Leave request not found")
    # Check tenant ownership before returning the request's current status.
    if leave.employee_id != current_user_id:
        raise HTTPException(status_code=403, detail="You can only reject leave for yourself or your workers")
    leave_status = getattr(leave.status, "value", leave.status)
    if str(leave_status).upper() != "PENDING":
        raise HTTPException(
            status_code=409,
            detail=f"Only pending leave requests can be rejected (current status: {leave_status}).",
        )
    
    leave.status = "REJECTED"
    try:
        db.commit()
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Failed to reject leave')
        raise HTTPException(status_code=500, detail="Failed to reject leave. Please try again.")
    
    return {"message": "Leave rejected"}


def _attendance_analytics_records(
    db: Session,
    owner_id: int,
    cutoff_date: date,
    worker_id: Optional[int] = None,
    include_all_workers: bool = True,
) -> list[dict]:
    """Combine legacy daily rows with the newer shift-based attendance table.

    Check-in/check-out now writes attendance_shifts, while manual attendance and
    approved leave remain in attendance. Analytics must read both stores and
    collapse them to one employee/day record.
    """
    records_by_day = {}

    legacy_query = db.query(Attendance).filter(
        Attendance.employee_id == owner_id,
        Attendance.attendance_date >= cutoff_date,
    )
    if include_all_workers:
        if worker_id is not None:
            legacy_query = legacy_query.filter(or_(Attendance.worker_id == worker_id, Attendance.worker_id_snapshot == worker_id))
    elif worker_id is None:
        legacy_query = legacy_query.filter(Attendance.worker_id.is_(None))
    else:
        legacy_query = legacy_query.filter(or_(Attendance.worker_id == worker_id, Attendance.worker_id_snapshot == worker_id))

    for legacy in legacy_query.all():
        key = (
            int(legacy.employee_id),
            int(legacy.worker_id_snapshot or legacy.worker_id) if (legacy.worker_id_snapshot is not None or legacy.worker_id is not None) else None,
            legacy.attendance_date,
        )
        sessions, total_hours = _session_breakdown(legacy)
        raw_status = getattr(legacy.status, "value", legacy.status)
        records_by_day[key] = {
            "employee_id": key[0],
            "worker_id": key[1],
            "attendance_date": legacy.attendance_date,
            "sessions": dict(sessions),
            "legacy_status": str(raw_status or "").upper(),
            "total_working_hours": float(total_hours or 0.0),
        }

    from sqlalchemy import inspect, text

    bind = db.get_bind()
    if inspect(bind).has_table("attendance_shifts"):
        shift_rows = db.execute(text("""
            SELECT id, employee_id, worker_id, attendance_date, shift,
                   check_in_time, check_out_time, status, working_hours
            FROM attendance_shifts
            WHERE employee_id = :owner_id
              AND attendance_date >= :cutoff_date
              AND (
                  :include_all_workers
                  OR worker_id IS NOT DISTINCT FROM :worker_id
              )
            ORDER BY attendance_date, check_in_time
        """), {
            "owner_id": owner_id,
            "cutoff_date": cutoff_date,
            "worker_id": worker_id,
            "include_all_workers": include_all_workers,
        }).mappings().all()

        for row in shift_rows:
            employee_key = int(row["employee_id"])
            resolved_worker_id = (
                int(row["worker_id"]) if row["worker_id"] is not None else None
            )
            attendance_day = row["attendance_date"]
            key = (employee_key, resolved_worker_id, attendance_day)
            record = records_by_day.setdefault(key, {
                "employee_id": employee_key,
                "worker_id": resolved_worker_id,
                "attendance_date": attendance_day,
                "sessions": {},
                "legacy_status": "",
                "total_working_hours": 0.0,
            })

            shift_key = str(row["shift"] or "").strip().lower()
            if shift_key == "evening":
                shift_key = "afternoon"
            if shift_key not in {"morning", "afternoon"}:
                continue

            check_in = row["check_in_time"]
            check_out = row["check_out_time"]
            record["sessions"][shift_key] = {
                "session_key": shift_key,
                "session_index": 0 if shift_key == "morning" else 1,
                "check_in_time": (
                    _serialize_attendance_time(check_in) if check_in else None
                ),
                "check_out_time": (
                    _serialize_attendance_time(check_out) if check_out else None
                ),
                "working_hours": float(row["working_hours"] or 0.0),
            }

    output = []
    for record in records_by_day.values():
        sessions = record["sessions"]
        summary = _attendance_summary_from_sessions(sessions)
        legacy_status = record["legacy_status"]
        if legacy_status == "LEAVE":
            attendance_status = "LEAVE"
        elif summary["attended_sessions"]:
            attendance_status = summary["attendance_status"]
        else:
            attendance_status = legacy_status or "ABSENT"

        output.append({
            "employee_id": record["employee_id"],
            "worker_id": record["worker_id"],
            "attendance_date": record["attendance_date"],
            "status": attendance_status,
            "total_working_hours": round(
                sum(float(item.get("working_hours") or 0.0) for item in sessions.values()),
                2,
            ),
            "attended_sessions": summary["attended_sessions"],
            "completed_sessions": summary["completed_sessions"],
            "attendance_complete": summary["attendance_complete"],
        })

    output.sort(key=lambda item: (item["attendance_date"], item["employee_id"], item["worker_id"] or 0), reverse=True)
    return output

# ==================== ANALYTICS ====================

@router.get("/analytics/summary")
def get_attendance_summary(
    days: int = Query(30),
    current_user_id: int = Depends(check_current_user),
    db: Session = Depends(get_db)
):
    """Get attendance summary for the authenticated shopkeeper's records."""
    days = max(1, min(days, 366))
    # Window includes today: N days = today plus the previous N-1 dates.
    cutoff_date = _local_now().date() - timedelta(days=days - 1)
    
    records = _attendance_analytics_records(
        db, owner_id=current_user_id, cutoff_date=cutoff_date
    )
    
    worker_count = db.query(func.count(Worker.id)).filter(
        Worker.shopkeeper_id == current_user_id
    ).scalar() or 0
    
    present = sum(1 for r in records if r["status"] == "PRESENT")
    absent = sum(1 for r in records if r["status"] == "ABSENT")
    leave = sum(1 for r in records if r["status"] == "LEAVE")
    half_day = sum(1 for r in records if r["status"] == "HALF_DAY")
    total_working_hours = round(
        sum(float(r["total_working_hours"] or 0.0) for r in records), 2
    )
    
    return {
        "period_days": days,
        "total_records": len(records),
        "present": present,
        "absent": absent,
        "leave": leave,
        "half_day": half_day,
        "total_working_hours": total_working_hours,
        "total_employees": int(worker_count) + 1,
        "attendance_percentage": (present / len(records) * 100) if records else 0
    }

@router.get("/analytics/employee/{employee_id}")
def get_employee_analytics(
    employee_id: int,
    days: int = Query(30),
    db: Session = Depends(get_db),
    current_user_id: int = Depends(check_current_user)
):
    """Get analytics for a worker belonging to the authenticated shopkeeper, or the shopkeeper."""
    worker = db.query(Worker).filter(Worker.id == employee_id).first()
    archived_worker = db.query(WorkerIdentityArchive).filter(
        WorkerIdentityArchive.worker_id == employee_id,
        WorkerIdentityArchive.shop_id == current_user_id,
    ).first() if worker is None else None
    if worker:
        if worker.shopkeeper_id != current_user_id:
            raise HTTPException(status_code=403, detail="You can only view your own workers' analytics")
        selected_worker_id = worker.id
    elif archived_worker:
        selected_worker_id = archived_worker.worker_id
    else:
        if employee_id != current_user_id:
            raise HTTPException(status_code=404, detail="Employee not found")
        selected_worker_id = None

    days = max(1, min(days, 366))
    # Window includes today: N days = today plus the previous N-1 dates.
    cutoff_date = _local_now().date() - timedelta(days=days - 1)
    records = _attendance_analytics_records(
        db,
        owner_id=current_user_id,
        cutoff_date=cutoff_date,
        worker_id=selected_worker_id,
        include_all_workers=False,
    )

    present = sum(1 for r in records if r["status"] == "PRESENT")
    absent = sum(1 for r in records if r["status"] == "ABSENT")
    leave = sum(1 for r in records if r["status"] == "LEAVE")
    half_day = sum(1 for r in records if r["status"] == "HALF_DAY")
    total_hours = sum(float(r["total_working_hours"] or 0.0) for r in records)

    return {
        "employee_id": employee_id,
        "period_days": days,
        "present": present,
        "absent": absent,
        "leave": leave,
        "half_day": half_day,
        "total_working_hours": round(total_hours, 2),
        "attendance_percentage": (present / len(records) * 100) if records else 0
    }
