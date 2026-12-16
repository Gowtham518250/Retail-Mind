"""Production bootstrap for backend-only compatibility fixes.

Keeps the existing Flutter/API contracts while fixing invoice numeric types and
adding shift-aware worker attendance without replacing the main route modules.
Render should start this file after Alembic migrations.
"""

from datetime import datetime, time, timedelta
from datetime_utils import utc_now_naive
from decimal import Decimal
from zoneinfo import ZoneInfo
import threading
import json
import time as time_module
import uuid
import os
from pathlib import Path

# Render uses /opt/render as the writable application area. Some Hugging Face
# components default to /app/.cache, which does not exist on Render.
# Set the cache locations before importing application modules so ML/RAG
# dependencies use a writable directory.
RENDER_CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", "/tmp/.cache"))
HF_CACHE_DIR = RENDER_CACHE_DIR / "huggingface"
HF_CACHE_DIR.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("XDG_CACHE_HOME", str(RENDER_CACHE_DIR))
os.environ.setdefault("HF_HOME", str(HF_CACHE_DIR))
os.environ.setdefault("HUGGINGFACE_HUB_CACHE", str(HF_CACHE_DIR / "hub"))
os.environ.setdefault("TRANSFORMERS_CACHE", str(HF_CACHE_DIR / "transformers"))

from fastapi import HTTPException
from sqlalchemy import text

from db import get_db
from distributed_job_lock import run_with_advisory_lock
from models import Worker, User
from durable_sync import append_sync_event
from realtime import publish_realtime_event

# Canonical two-shift policy (Asia/Kolkata).
SHIFT_WINDOWS = {
    "MORNING": (time(9, 0), time(14, 0)),
    "AFTERNOON": (time(14, 0), time(23, 0)),
}
IST = ZoneInfo("Asia/Kolkata")


def _current_shift():
    now = datetime.now(IST)
    for name, (start, end) in SHIFT_WINDOWS.items():
        if start <= now.time() < end:
            return name, now
    return None, now


LEGACY_SESSION_META_KEY = "_retail_mind_sessions"


def _attendance_ist_iso(value):
    """Return a timestamp with an explicit IST offset for session metadata."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=IST)
    else:
        value = value.astimezone(IST)
    return value.isoformat()


def _legacy_checkout_details(attendance_date, check_in_time, notes):
    """Build a safe automatic checkout for the matching two-shift window."""
    raw_notes = notes or ""
    try:
        meta = json.loads(raw_notes) if raw_notes else {}
    except (TypeError, ValueError):
        meta = {"note": str(raw_notes)} if raw_notes else {}
    if not isinstance(meta, dict):
        meta = {"note": str(raw_notes)} if raw_notes else {}

    sessions = meta.get(LEGACY_SESSION_META_KEY)
    if not isinstance(sessions, dict):
        sessions = {}
    # Migrate the old second-slot key without losing timestamps.
    if "afternoon" not in sessions and isinstance(sessions.get("evening"), dict):
        sessions["afternoon"] = dict(sessions["evening"])
    sessions.pop("evening", None)

    active_session = sessions.get("active_session")
    if active_session == "evening":
        active_session = "afternoon"
    if active_session not in {"morning", "afternoon"}:
        active_session = "morning" if check_in_time.time() < time(14, 0) else "afternoon"

    session = sessions.get(active_session)
    if not isinstance(session, dict):
        session = {}

    scalar_check_in = check_in_time.replace(tzinfo=None) if check_in_time.tzinfo else check_in_time
    try:
        session_check_in = datetime.fromisoformat(
            str(session.get("check_in_time") or "").replace("Z", "+00:00")
        )
        if session_check_in.tzinfo is not None:
            session_check_in = session_check_in.astimezone(IST).replace(tzinfo=None)
    except (TypeError, ValueError):
        session_check_in = scalar_check_in

    if session_check_in.date() != attendance_date or abs((session_check_in - scalar_check_in).total_seconds()) > 60:
        session_check_in = scalar_check_in
        active_session = "morning" if session_check_in.time() < time(14, 0) else "afternoon"
        session = sessions.get(active_session)
        if not isinstance(session, dict):
            session = {}

    if active_session == "morning":
        shift_end = datetime.combine(attendance_date, time(14, 0))
        label, window = "Morning", "9:00 AM–2:00 PM"
    else:
        shift_end = datetime.combine(attendance_date, time(23, 0))
        label, window = "Afternoon", "2:00 PM–11:00 PM"

    # Historical rows outside the new windows must never receive checkout < check-in.
    checkout_at = max(shift_end, session_check_in)
    hours = max(0.0, (checkout_at - session_check_in).total_seconds() / 3600.0)
    session.update({
        "label": label,
        "window": window,
        "check_in_time": _attendance_ist_iso(session_check_in),
        "check_out_time": _attendance_ist_iso(checkout_at),
        "working_hours": hours,
    })
    sessions[active_session] = session
    sessions.pop("active_session", None)
    meta[LEGACY_SESSION_META_KEY] = sessions
    return active_session, checkout_at, hours, json.dumps(meta, separators=(",", ":"), default=str)


def _legacy_attendance_status(notes_json):
    try:
        meta = json.loads(notes_json or "{}")
    except (TypeError, ValueError):
        meta = {}
    sessions = meta.get(LEGACY_SESSION_META_KEY, {}) if isinstance(meta, dict) else {}
    if not isinstance(sessions, dict):
        sessions = {}
    if "afternoon" not in sessions and isinstance(sessions.get("evening"), dict):
        sessions = {**sessions, "afternoon": sessions.get("evening")}
    attended = sum(
        1 for key in ("morning", "afternoon")
        if isinstance(sessions.get(key), dict) and sessions[key].get("check_in_time")
    )
    return "PRESENT" if attended == 2 else ("HALF_DAY" if attended == 1 else "ABSENT")


def _auto_checkout_expired_shifts(now=None, log_summary=False):
    """Close expired records in both the shift table and legacy attendance table.

    The app has used both storage formats: newer check-ins use attendance_shifts,
    while older/local-first syncs can still leave open rows in attendance. Both
    must be reconciled or the app can keep showing a running attendance timer.
    """
    db = next(get_db())
    try:
        current = now or datetime.now(IST)
        if current.tzinfo is not None:
            current = current.astimezone(IST).replace(tzinfo=None)

        shift_rows = db.execute(text("""
            SELECT id, employee_id, worker_id, attendance_date, shift,
                   check_in_time, check_out_time, status, working_hours, checkout_reason
            FROM attendance_shifts
            WHERE check_in_time IS NOT NULL
              AND attendance_date <= :today
            ORDER BY attendance_date, check_in_time
        """), {"today": current.date()}).mappings().all()

        shift_updates = 0
        durable_events = []
        for row in shift_rows:
            # Completed rows are retained here so a second-shift auto-checkout
            # can calculate the correct whole-day status.
            if row.get("check_out_time") is not None:
                continue
            shift_name = str(row["shift"]).upper()
            # Legacy EVENING rows are the old name for the new Afternoon slot.
            if shift_name == "EVENING":
                shift_name = "AFTERNOON"
            window = SHIFT_WINDOWS.get(shift_name)
            if not window:
                continue

            shift_end = datetime.combine(row["attendance_date"], window[1])
            if shift_end > current:
                continue

            check_in = row["check_in_time"]
            normalized_check_in = (
                check_in.replace(tzinfo=None)
                if check_in.tzinfo is not None
                else check_in
            )
            shift_end = max(shift_end, normalized_check_in)
            hours = max(0.0, (shift_end - normalized_check_in).total_seconds() / 3600.0)
            result = db.execute(text("""
                UPDATE attendance_shifts
                SET check_out_time = :check_out_time,
                    working_hours = :working_hours,
                    checkout_reason = 'SHIFT_EXPIRED'
                WHERE id = :id
                  AND check_out_time IS NULL
            """), {
                "check_out_time": shift_end,
                "working_hours": hours,
                "id": row["id"],
            })
            if getattr(result, "rowcount", 1) != 0:
                shift_updates += 1
                day_records = []
                for candidate in shift_rows:
                    same_day_identity = (
                        candidate["employee_id"] == row["employee_id"]
                        and candidate.get("worker_id") == row.get("worker_id")
                        and candidate["attendance_date"] == row["attendance_date"]
                    )
                    if not same_day_identity:
                        continue
                    candidate_data = dict(candidate)
                    candidate_data["check_out_time"] = (
                        shift_end if candidate["id"] == row["id"]
                        else candidate_data.get("check_out_time")
                    )
                    day_records.append(_serialize_shift_row(candidate_data))
                daily_summary = _attendance_summary_for_records(day_records)
                durable_events.append(append_sync_event(db, {
                    "event_id": str(uuid.uuid4()),
                    "type": "attendance.changed",
                    "shop_id": int(row["employee_id"]),
                    "attendance_record_id": int(row["id"]),
                    "employee_id": int(row["employee_id"]),
                    "worker_id": row.get("worker_id"),
                    "attendance_date": str(row["attendance_date"]),
                    "check_in_time": check_in.isoformat() if hasattr(check_in, "isoformat") else str(check_in),
                    "check_out_time": shift_end.isoformat(),
                    "status": daily_summary["attendance_status"],
                    "attendance_status": daily_summary["attendance_status"],
                    **daily_summary,
                    "change": "auto_checkout",
                    "checkout_reason": "SHIFT_EXPIRED",
                }))

        legacy_rows = db.execute(text("""
            SELECT id, employee_id, worker_id, attendance_date, check_in_time, notes
            FROM attendance
            WHERE check_in_time IS NOT NULL
              AND check_out_time IS NULL
              AND attendance_date <= :today
            ORDER BY attendance_date, check_in_time
        """), {"today": current.date()}).mappings().all()

        legacy_updates = 0
        for row in legacy_rows:
            _session_key, checkout_at, hours, notes_json = _legacy_checkout_details(
                row["attendance_date"],
                row["check_in_time"],
                row["notes"],
            )
            if checkout_at > current:
                continue

            attendance_status = _legacy_attendance_status(notes_json)
            result = db.execute(text("""
                UPDATE attendance
                SET check_out_time = :check_out_time,
                    working_hours = :working_hours,
                    status = :status,
                    notes = :notes
                WHERE id = :id
                  AND check_out_time IS NULL
            """), {
                "check_out_time": checkout_at,
                "working_hours": hours,
                "status": attendance_status,
                "notes": notes_json,
                "id": row["id"],
            })
            if getattr(result, "rowcount", 1) != 0:
                legacy_updates += 1
                durable_events.append(append_sync_event(db, {
                    "event_id": str(uuid.uuid4()),
                    "type": "attendance.changed",
                    "shop_id": int(row["employee_id"]),
                    "attendance_record_id": int(row["id"]),
                    "employee_id": int(row["employee_id"]),
                    "worker_id": row.get("worker_id"),
                    "attendance_date": str(row["attendance_date"]),
                    "check_in_time": row["check_in_time"].isoformat() if hasattr(row["check_in_time"], "isoformat") else str(row["check_in_time"]),
                    "check_out_time": checkout_at.isoformat(),
                    "status": "PRESENT",
                    "change": "auto_checkout",
                    "checkout_reason": "SHIFT_EXPIRED",
                }))

        if shift_updates or legacy_updates:
            db.commit()
            for event in durable_events:
                publish_realtime_event(event)
            print(
                "[ATTENDANCE] auto-checkout completed: "
                f"{shift_updates} shift row(s), {legacy_updates} legacy row(s)",
                flush=True,
            )
        else:
            db.rollback()
            if log_summary:
                print(
                    "[ATTENDANCE] auto-checkout scan complete; "
                    f"{len(shift_rows)} open shift row(s), "
                    f"{len(legacy_rows)} open legacy row(s), none expired yet",
                    flush=True,
                )
    except Exception as exc:
        db.rollback()
        print(f"[ATTENDANCE] auto-checkout pass failed: {exc}", flush=True)
    finally:
        db.close()


def _expire_stale_unpaid_online_order_reservations(now=None, batch_size=100):
    """Cancel expired unpaid UPI orders and release their reserved inventory.

    Only PENDING/ACCEPTED UPI orders with no recorded payment are eligible.
    The database row lock prevents a concurrent owner/customer transition from
    racing this job. Payment evidence discovered during financial reversal is
    retained as REFUND_REQUIRED rather than discarded.
    """
    try:
        timeout_minutes = int(os.getenv("ONLINE_ORDER_UPI_RESERVATION_MINUTES", "30"))
    except (TypeError, ValueError):
        timeout_minutes = 30
    timeout_minutes = min(1440, max(5, timeout_minutes))
    cutoff = (now or utc_now_naive()) - timedelta(minutes=timeout_minutes)

    from db import SessionLocal
    from models import OnlineOrder
    from online_store import (
        _reverse_online_order_financials,
        _online_order_sales_updated_event,
        _invalidate_online_order_caches,
    )

    db = SessionLocal()
    processed = []
    realtime_events = []
    try:
        expired_orders = (
            db.query(OnlineOrder)
            .filter(
                OnlineOrder.payment_method == "UPI",
                OnlineOrder.payment_status == "PENDING",
                OnlineOrder.order_status.in_(["PENDING", "ACCEPTED"]),
                OnlineOrder.created_at <= cutoff,
            )
            .order_by(OnlineOrder.created_at.asc(), OnlineOrder.id.asc())
            .with_for_update(skip_locked=True)
            .limit(max(1, min(500, int(batch_size))))
            .all()
        )

        for order in expired_orders:
            previous_status = str(
                getattr(order.order_status, "value", order.order_status)
            ).upper()
            shop_id = int(order.shop_id)
            restored_inventory, cancelled_invoices = _reverse_online_order_financials(
                db, order, shop_id, "Unpaid UPI reservation expired"
            )
            order.order_status = "CANCELLED"
            processed.append((shop_id, int(order.id)))

            realtime_events.append({
                "event_id": str(uuid.uuid4()),
                "type": "order.status_changed",
                "shop_id": shop_id,
                "order_id": int(order.id),
                "customer_id": int(order.customer_id),
                "previous_status": previous_status,
                "status": "CANCELLED",
                "payment_status": order.payment_status,
                "total_amount": float(order.total_amount),
                "cancellation_reason": "PAYMENT_TIMEOUT",
                "analytics_invalidated": True,
                "authoritative_refresh_required": True,
            })
            if restored_inventory:
                realtime_events.append({
                    "event_id": str(uuid.uuid4()),
                    "type": "inventory.changed",
                    "shop_id": shop_id,
                    "reference_type": "ONLINE_ORDER_CANCELLATION",
                    "reference_id": str(order.id),
                    "changes": restored_inventory,
                })
            for invoice in cancelled_invoices:
                realtime_events.append({
                    "event_id": str(uuid.uuid4()),
                    "type": "invoice.deleted",
                    "shop_id": shop_id,
                    "invoice_id": invoice["id"],
                    "invoice_number": invoice["invoice_number"],
                    "total_amount": invoice["total_amount"],
                    "source": "ONLINE_ORDER_CANCELLATION",
                    "reference_id": f"ONL-{order.id}",
                })
            realtime_events.append(
                _online_order_sales_updated_event(
                    shop_id, order, "UNPAID_UPI_RESERVATION_EXPIRED"
                )
            )

        if not expired_orders:
            db.rollback()
            return 0

        durable_events = [append_sync_event(db, event) for event in realtime_events]
        db.commit()
    except Exception as exc:
        db.rollback()
        print(
            "[ONLINE ORDERS] reservation-expiry pass failed: "
            f"{type(exc).__name__}",
            flush=True,
        )
        return 0
    finally:
        db.close()

    for shop_id, order_id in processed:
        _invalidate_online_order_caches(
            shop_id, order_id, "UNPAID_UPI_RESERVATION_EXPIRED"
        )
    for event in durable_events:
        try:
            publish_realtime_event(event)
        except Exception as publish_error:
            # The database commit is authoritative. A transient realtime
            # failure must not terminate this long-lived maintenance thread.
            print(
                "[ONLINE ORDERS] realtime publish failed after commit: "
                f"{type(publish_error).__name__}",
                flush=True,
            )

    if processed:
        print(
            f"[ONLINE ORDERS] expired {len(processed)} unpaid UPI reservation(s)",
            flush=True,
        )
    return len(processed)


def _run_periodic_maintenance(log_summary=False):
    """Run single-replica maintenance tasks under one advisory transaction lock."""
    _auto_checkout_expired_shifts(log_summary=log_summary)
    _expire_stale_unpaid_online_order_reservations()


# A fixed PostgreSQL transaction-level advisory lock prevents every API
# replica/worker from simultaneously executing the same periodic reconciliation.
_ATTENDANCE_AUTO_CHECKOUT_LOCK_ID = 7435812051047


def _run_attendance_auto_checkout_once(log_summary=False):
    """Run one reconciliation only when this process acquires the shared lock."""
    ran = run_with_advisory_lock(
        lambda: _run_periodic_maintenance(log_summary=log_summary),
        lock_id=_ATTENDANCE_AUTO_CHECKOUT_LOCK_ID,
    )
    if not ran and log_summary:
        print(
            "[ATTENDANCE] initial reconciliation skipped; another replica may hold the lock",
            flush=True,
        )
    return ran


def _start_attendance_auto_checkout():
    """Start at most one reconciliation loop per process."""
    global _attendance_auto_checkout_thread
    existing = globals().get("_attendance_auto_checkout_thread")
    if existing is not None and existing.is_alive():
        return
    _run_attendance_auto_checkout_once(log_summary=True)

    def loop():
        while True:
            time_module.sleep(30)
            _run_attendance_auto_checkout_once()

    thread = threading.Thread(
        target=loop,
        name="attendance-auto-checkout",
        daemon=True,
    )
    _attendance_auto_checkout_thread = thread
    thread.start()
    print("[ATTENDANCE] lock-coordinated auto-checkout worker started", flush=True)

def _is_retryable_database_connect_error(exc: Exception) -> bool:
    """Return True only for transient connection-establishment failures."""
    original = getattr(exc, "orig", None)
    sqlstate = getattr(original, "pgcode", None)
    if isinstance(sqlstate, str) and sqlstate.startswith("08"):
        return True

    message = str(original or exc).casefold()
    transient_markers = (
        "ssl connection has been closed unexpectedly",
        "server closed the connection unexpectedly",
        "connection timed out",
        "connection refused",
        "connection reset by peer",
        "could not connect to server",
        "temporary failure in name resolution",
        "could not translate host name",
        "network is unreachable",
    )
    return any(marker in message for marker in transient_markers)


def _run_database_migrations() -> None:
    """Apply versioned migrations after confirming PostgreSQL is reachable.

    A short preflight retries only transient connection-establishment failures.
    The migration itself is executed once, so a failure during a migration is
    never blindly replayed against a potentially partially changed schema.
    """
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError

    from db import engine

    root = Path(__file__).resolve().parent
    config_path = root / "alembic.ini"
    migrations_path = root / "alembic"
    if not config_path.is_file() or not migrations_path.is_dir():
        raise RuntimeError(
            "Database migrations cannot run: alembic.ini or the alembic directory is missing."
        )

    max_attempts = 4
    for attempt in range(1, max_attempts + 1):
        try:
            # Warm the same SQLAlchemy engine Alembic uses. This catches TLS /
            # network failures before the migration runner starts.
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
            break
        except OperationalError as exc:
            if not _is_retryable_database_connect_error(exc) or attempt == max_attempts:
                raise

            # Discard any stale pooled connection before the next handshake.
            engine.dispose()
            delay_seconds = min(2 ** attempt, 8)
            print(
                "[DB] PostgreSQL connection preflight failed transiently "
                f"(attempt {attempt}/{max_attempts}); retrying in {delay_seconds}s.",
                flush=True,
            )
            time_module.sleep(delay_seconds)

    config = Config(str(config_path))
    config.set_main_option("script_location", str(migrations_path))
    print("[DB] Applying Alembic migrations to head before startup...", flush=True)
    command.upgrade(config, "head")
    print("[DB] Alembic migrations completed successfully.", flush=True)


def _ensure_workers_table_schema() -> None:
    """Repair old/partially migrated worker tables before the API serves requests."""
    from sqlalchemy import text as sql_text
    from db import engine

    statements = [
        """
        CREATE TABLE IF NOT EXISTS workers (
            id SERIAL PRIMARY KEY,
            shopkeeper_id INTEGER NOT NULL
                REFERENCES user_details(id) ON DELETE CASCADE,
            name VARCHAR(100) NOT NULL,
            phone VARCHAR(20),
            address TEXT,
            salary NUMERIC(10, 2) DEFAULT 0,
            assigned_work VARCHAR(200),
            position VARCHAR(100) DEFAULT 'Staff',
            join_date DATE DEFAULT CURRENT_DATE,
            status VARCHAR(20) DEFAULT 'active',
            pin VARCHAR(10)
        )
        """,
        "ALTER TABLE workers ADD COLUMN IF NOT EXISTS shopkeeper_id INTEGER",
        "ALTER TABLE workers ADD COLUMN IF NOT EXISTS name VARCHAR(100) DEFAULT 'Worker'",
        "ALTER TABLE workers ADD COLUMN IF NOT EXISTS phone VARCHAR(20)",
        "ALTER TABLE workers ADD COLUMN IF NOT EXISTS address TEXT",
        "ALTER TABLE workers ADD COLUMN IF NOT EXISTS salary NUMERIC(10, 2) DEFAULT 0",
        "ALTER TABLE workers ADD COLUMN IF NOT EXISTS assigned_work VARCHAR(200)",
        "ALTER TABLE workers ADD COLUMN IF NOT EXISTS position VARCHAR(100) DEFAULT 'Staff'",
        "ALTER TABLE workers ADD COLUMN IF NOT EXISTS join_date DATE DEFAULT CURRENT_DATE",
        "ALTER TABLE workers ADD COLUMN IF NOT EXISTS status VARCHAR(20) DEFAULT 'active'",
        "ALTER TABLE workers ADD COLUMN IF NOT EXISTS pin VARCHAR(10)",
        """
        DO $rm_workers_owner$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = 'workers' AND column_name = 'user_id'
            ) THEN
                EXECUTE 'UPDATE workers SET shopkeeper_id = user_id WHERE shopkeeper_id IS NULL';
            END IF;
            -- Legacy schemas may contain both names, and user_id may be NULL
            -- on some rows. Try shop_id for any rows still missing an owner.
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = 'workers' AND column_name = 'shop_id'
            ) THEN
                EXECUTE 'UPDATE workers SET shopkeeper_id = shop_id WHERE shopkeeper_id IS NULL';
            END IF;
        END
        $rm_workers_owner$;
        """,
        "CREATE INDEX IF NOT EXISTS ix_workers_shopkeeper_id ON workers(shopkeeper_id)",
    ]
    with engine.begin() as connection:
        for statement in statements:
            connection.execute(sql_text(statement))
    print("[DB] Worker management schema verified.", flush=True)


def _ensure_online_order_status_enum():
    """Keep production PostgreSQL enum values aligned with the online-order state machine."""
    from db import engine

    with engine.begin() as conn:
        conn.execute(text("""
            DO $rm_order_status$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM pg_type WHERE typname = 'online_order_status'
                ) THEN
                    ALTER TYPE online_order_status ADD VALUE IF NOT EXISTS 'CANCELLED';
                    ALTER TYPE online_order_status ADD VALUE IF NOT EXISTS 'RETURNED';
                END IF;
            END
            $rm_order_status$;
        """))


def _ensure_sales_reference_order_id():
    """Safely add the online-order reference column to legacy sales tables."""
    db = next(get_db())
    try:
        db.execute(text("""
            ALTER TABLE IF EXISTS sales
            ADD COLUMN IF NOT EXISTS reference_order_id INTEGER
        """))
        db.execute(text("""
            CREATE INDEX IF NOT EXISTS ix_sales_reference_order_id
            ON sales (reference_order_id)
        """))
        db.commit()
    finally:
        db.close()


def _ensure_online_delivery_payment_trigger():
    """Create an idempotent DB trigger that records payment when an online invoice is settled."""
    db = next(get_db())
    try:
        db.execute(text("""
            CREATE OR REPLACE FUNCTION retail_mind_auto_record_online_payment()
            RETURNS TRIGGER
            LANGUAGE plpgsql
            AS $rm_payment$
            BEGIN
                IF NEW.source = 'ONLINE_ORDER'
                   AND NEW.status = 'PAID'
                   AND COALESCE(OLD.status::text, '') <> 'PAID'
                   AND COALESCE(
                       current_setting('retail_mind.payment_write_invoice_id', true),
                       ''
                   ) <> NEW.id::text
                   AND COALESCE(NEW.paid_amount, 0) > 0
                   AND NOT EXISTS (
                       SELECT 1
                       FROM payments
                       WHERE invoice_id = NEW.id
                         AND idempotency_key = 'AUTO_DELIVERY:' || NEW.id::text
                   )
                THEN
                    INSERT INTO payments (
                        invoice_id,
                        payment_method,
                        amount,
                        reference_number,
                        notes,
                        payment_date,
                        idempotency_key
                    )
                    VALUES (
                        NEW.id,
                        'ONLINE'::payment_method,
                        NEW.paid_amount,
                        'AUTO-DELIVERY-' || NEW.id::text,
                        'Automatically recorded when online order was delivered and delivery OTP was verified.',
                        CURRENT_TIMESTAMP,
                        'AUTO_DELIVERY:' || NEW.id::text
                    );
                END IF;
                RETURN NEW;
            END;
            $rm_payment$;
        """))
        db.execute(text("""
            DROP TRIGGER IF EXISTS trg_auto_record_online_payment ON invoices
        """))
        db.execute(text("""
            CREATE TRIGGER trg_auto_record_online_payment
            AFTER UPDATE OF status, payment_status, paid_amount ON invoices
            FOR EACH ROW
            EXECUTE FUNCTION retail_mind_auto_record_online_payment()
        """))
        db.commit()
        print("[DB] online delivery auto-payment trigger ready", flush=True)
    finally:
        db.close()


def _ensure_shift_table():
    db = next(get_db())
    try:
        db.execute(text("""
            CREATE TABLE IF NOT EXISTS attendance_shifts (
                id SERIAL PRIMARY KEY,
                employee_id INTEGER NOT NULL,
                worker_id INTEGER NULL,
                attendance_date DATE NOT NULL,
                shift VARCHAR(20) NOT NULL,
                check_in_time TIMESTAMP NULL,
                check_out_time TIMESTAMP NULL,
                status VARCHAR(30) NOT NULL DEFAULT 'PRESENT',
                working_hours DOUBLE PRECISION NOT NULL DEFAULT 0,
                checkout_reason VARCHAR(30) NOT NULL DEFAULT 'MANUAL',
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT uq_attendance_shift UNIQUE
                    (employee_id, worker_id, attendance_date, shift)
            )
        """))
        db.execute(text("""
            ALTER TABLE attendance_shifts
            ADD COLUMN IF NOT EXISTS checkout_reason VARCHAR(30) NOT NULL DEFAULT 'MANUAL'
        """))
        db.commit()
    finally:
        db.close()


def _resolve_employee(employee_id, current_user_id, db, *, lock: bool = False):
    """Resolve an owner/worker and optionally serialize attendance mutations.

    Locking the owning row is important for owner self-attendance because
    PostgreSQL UNIQUE indexes treat NULL worker_id values as distinct by
    default. The attendance_shifts unique key alone cannot serialize those
    owner check-ins.
    """
    worker_query = db.query(Worker).filter(Worker.id == employee_id)
    if lock:
        worker_query = worker_query.with_for_update()
    worker = worker_query.first()
    if worker:
        if worker.shopkeeper_id != current_user_id:
            raise HTTPException(403, "You can only manage your own workers")
        return worker.shopkeeper_id, worker.id

    user_query = db.query(User).filter(User.id == employee_id)
    if lock:
        user_query = user_query.with_for_update()
    user = user_query.first()
    if not user:
        raise HTTPException(404, "Employee not found")
    if employee_id != current_user_id:
        raise HTTPException(403, "You can only manage your own attendance")
    return employee_id, None


def _parse_attendance_datetime(value):
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo is not None else value
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=None) if parsed.tzinfo is not None else parsed
    except (TypeError, ValueError):
        return None


def _same_check_in(first, second):
    left = _parse_attendance_datetime(first)
    right = _parse_attendance_datetime(second)
    return left is not None and right is not None and abs((left - right).total_seconds()) <= 60


def _serialize_shift_row(row):
    shift = str(row["shift"] or "").upper()
    # Legacy EVENING rows are the old name for the second slot.
    if shift == "EVENING":
        shift = "AFTERNOON"
    session_index = 0 if shift == "MORNING" else 1
    session_key = "morning" if shift == "MORNING" else "afternoon"
    hours = float(row.get("working_hours") or 0.0)
    attendance_date = row["attendance_date"]
    check_in = row.get("check_in_time")
    check_out = row.get("check_out_time")
    return {
        "id": row["id"],
        "employee_id": row["employee_id"],
        "worker_id": row["worker_id"],
        "attendance_date": attendance_date.isoformat() if hasattr(attendance_date, "isoformat") else str(attendance_date),
        "check_in_time": check_in.isoformat() if hasattr(check_in, "isoformat") else check_in,
        "check_out_time": check_out.isoformat() if hasattr(check_out, "isoformat") else check_out,
        "status": str(row.get("status") or "PRESENT"),
        "working_hours": hours,
        "total_working_hours": hours,
        "session_index": session_index,
        "session_key": session_key,
        "checkout_reason": row.get("checkout_reason") or "MANUAL",
        "local_pending": False,
    }


def _combine_shift_and_legacy_records(shift_rows, legacy_records):
    """Merge shift-table rows with legacy daily JSON without inventing sessions."""
    shift_records = [_serialize_shift_row(row) for row in shift_rows]
    records = list(shift_records)
    shift_by_identity = {}
    reserved = {}
    for record in shift_records:
        day = str(record.get("attendance_date") or "").split("T")[0]
        identity = (
            str(record.get("employee_id") or ""),
            str(record.get("worker_id") or ""),
            day,
        )
        shift_by_identity.setdefault(identity, []).append(record)
        reserved.setdefault(identity, set()).add(int(record.get("session_index", 0)))

    for legacy in legacy_records or []:
        day = str(legacy.get("attendance_date") or "").split("T")[0]
        identity = (
            str(legacy.get("employee_id") or ""),
            str(legacy.get("worker_id") or ""),
            day,
        )
        raw_sessions = legacy.get("sessions")
        if isinstance(raw_sessions, dict) and raw_sessions:
            session_items = list(raw_sessions.items())
        else:
            session_items = [(legacy.get("session_key") or legacy.get("session"), legacy)]

        for session_key, session_value in session_items:
            if not isinstance(session_value, dict):
                continue
            check_in = session_value.get("check_in_time") or legacy.get("check_in_time")
            parsed = _parse_attendance_datetime(check_in)
            raw_key = str(session_key or "").strip().lower()
            if raw_key == "morning":
                canonical_key = "morning"
            elif raw_key in {"afternoon", "evening"}:
                canonical_key = "afternoon"
            else:
                if parsed is None:
                    continue
                canonical_key = "morning" if parsed.time() < time(14, 0) else "afternoon"
            session_index = 0 if canonical_key == "morning" else 1

            # Prefer attendance_shifts only when it represents this same slot.
            if any(
                int(item.get("session_index", -1)) == session_index
                and _same_check_in(check_in, item.get("check_in_time"))
                for item in shift_by_identity.get(identity, [])
            ):
                continue
            used = reserved.setdefault(identity, set())
            if session_index in used:
                # More than one source row for a single shift is ambiguous.
                # Keep the shift-table copy; never invent session index 2+.
                continue
            used.add(session_index)

            record = {key: value for key, value in legacy.items() if key != "sessions"}
            record.update(session_value)
            record["id"] = f"legacy-{legacy.get('id', 'attendance')}-{canonical_key}"
            record["attendance_date"] = day
            record["session_index"] = session_index
            record["session_key"] = canonical_key
            record["check_in_time"] = check_in
            record["working_hours"] = float(session_value.get("working_hours") or 0.0)
            record["total_working_hours"] = record["working_hours"]
            record["local_pending"] = False
            records.append(record)

    records.sort(
        key=lambda item: (
            str(item.get("attendance_date") or ""),
            str(item.get("check_in_time") or ""),
        ),
        reverse=True,
    )
    return records


def _attendance_summary_for_records(records):
    """Calculate daily attendance status from stable Morning/ Afternoon slots."""
    by_index = {}
    for record in records:
        if not record.get("check_in_time"):
            continue
        raw_index = record.get("session_index")
        try:
            index = int(raw_index)
        except (TypeError, ValueError):
            index = 0 if str(record.get("session_key") or "").lower() == "morning" else 1
        if index in (0, 1):
            by_index[index] = record

    attended = len(by_index)
    completed = 0
    open_sessions = 0
    for record in by_index.values():
        check_in = _parse_attendance_datetime(record.get("check_in_time"))
        check_out = _parse_attendance_datetime(record.get("check_out_time"))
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


def _decorate_attendance_records(records):
    """Attach daily completion fields to each normalized session record."""
    grouped = {}
    for record in records:
        identity = (
            str(record.get("employee_id") or ""),
            str(record.get("worker_id") or ""),
            str(record.get("attendance_date") or "").split("T")[0],
        )
        grouped.setdefault(identity, []).append(record)

    summaries = []
    for identity, group in grouped.items():
        summary = _attendance_summary_for_records(group)
        if any(str(record.get("status") or "").upper() == "LEAVE" for record in group):
            summary["attendance_status"] = "LEAVE"
            summary["attendance_complete"] = False
        for record in group:
            record.update(summary)
        summaries.append({
            "employee_id": int(identity[0]) if identity[0].isdigit() else identity[0],
            "worker_id": int(identity[1]) if identity[1].isdigit() else (identity[1] or None),
            "attendance_date": identity[2],
            **summary,
        })
    return records, summaries


def _patch_routes():
    import app as app_module
    import invoices_billing

    # Patch the actual APIRoute instances registered on app.api. Patching only
    # invoices_billing.router / attendance.router after include_router() is not
    # sufficient: FastAPI has already copied those routes into the app.
    invoice_sync_endpoints = {
        route.endpoint
        for route in invoices_billing.router.routes
        if getattr(route, "path", "") == "/sync"
        and "POST" in getattr(route, "methods", set())
    }

    def patch_invoice_sync_route(route) -> bool:
        if (
            getattr(route, "endpoint", None) not in invoice_sync_endpoints
            or "POST" not in (getattr(route, "methods", set()) or set())
            or getattr(route.endpoint, "__retail_mind_patch_kind__", None) == "invoice-sync"
        ):
            return False

        original = route.endpoint

        def invoice_sync_wrapper(data, db, current_user, _original=original):
            for item in data.line_items or []:
                object.__setattr__(item, "quantity", Decimal(str(item.quantity)))
                object.__setattr__(item, "unit_price", Decimal(str(item.unit_price)))
                object.__setattr__(item, "discount_amount", Decimal(str(item.discount_amount)))
            return _original(data=data, db=db, current_user=current_user)

        invoice_sync_wrapper.__retail_mind_patch_kind__ = "invoice-sync"
        route.endpoint = invoice_sync_wrapper
        if hasattr(route, "dependant"):
            route.dependant.call = invoice_sync_wrapper
        return True

    # FastAPI <0.137 exposes flattened copies on app.routes; 0.137+ keeps the
    # source APIRouter live behind lazy inclusion nodes. Patch both forms.
    for route_collection in (
        list(getattr(app_module.api, "routes", [])),
        list(getattr(invoices_billing.router, "routes", [])),
    ):
        for route in route_collection:
            patch_invoice_sync_route(route)


    from fastapi import Depends
    from db import get_db
    from security import get_current_user as check_current_user

    def shift_check_in(
        employee_id: int,
        db=Depends(get_db),
        current_user_id=Depends(check_current_user),
    ):
        shift, now = _current_shift()
        if not shift:
            raise HTTPException(
                400,
                "No attendance session is active. Morning: 9 AM-2 PM, "
                "Afternoon: 2 PM-11 PM.",
            )

        # Serialize by the owning User/Worker row before checking whether this
        # shift exists. This also protects owner rows whose worker_id is NULL.
        actual_employee_id, worker_id = _resolve_employee(
            employee_id, current_user_id, db, lock=True
        )
        today = now.date()
        row = db.execute(text("""
            SELECT id, check_in_time, check_out_time, status
            FROM attendance_shifts
            WHERE employee_id = :employee_id
              AND worker_id IS NOT DISTINCT FROM :worker_id
              AND attendance_date = :attendance_date
              AND shift = :shift
            FOR UPDATE
        """), {
            "employee_id": actual_employee_id,
            "worker_id": worker_id,
            "attendance_date": today,
            "shift": shift,
        }).mappings().first()

        if row:
            if row["check_out_time"]:
                raise HTTPException(
                    400,
                    f"{shift.title()} attendance already marked. Please try the next session.",
                )
            raise HTTPException(
                400,
                f"{shift.title()} attendance is already active. Please check out first.",
            )

        from sqlalchemy.exc import IntegrityError

        try:
            inserted_id = db.execute(text("""
                INSERT INTO attendance_shifts
                    (employee_id, worker_id, attendance_date, shift, check_in_time, status)
                VALUES
                    (:employee_id, :worker_id, :attendance_date, :shift, :check_in_time, 'PRESENT')
                RETURNING id
            """), {
                "employee_id": actual_employee_id,
                "worker_id": worker_id,
                "attendance_date": today,
                "shift": shift,
                "check_in_time": now.replace(tzinfo=None),
            }).scalar_one()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(
                409,
                "Attendance for this shift was already recorded. Refresh before trying again.",
            ) from exc
        sync_event = append_sync_event(db, {
            "event_id": str(uuid.uuid4()),
            "type": "attendance.changed",
            "shop_id": int(current_user_id),
            "attendance_record_id": int(inserted_id),
            "employee_id": int(actual_employee_id),
            "worker_id": worker_id,
            "attendance_date": str(today),
            "shift": shift,
            "check_in_time": now.isoformat(),
            "check_out_time": None,
            "status": "PRESENT",
            "change": "check_in",
        })
        day_rows = db.execute(text("""
            SELECT id, employee_id, worker_id, attendance_date, shift,
                   check_in_time, check_out_time, status, working_hours, checkout_reason
            FROM attendance_shifts
            WHERE employee_id = :employee_id
              AND worker_id IS NOT DISTINCT FROM :worker_id
              AND attendance_date = :attendance_date
            ORDER BY check_in_time
        """), {
            "employee_id": actual_employee_id,
            "worker_id": worker_id,
            "attendance_date": today,
        }).mappings().all()
        daily_summary = _attendance_summary_for_records(
            [_serialize_shift_row(item) for item in day_rows]
        )
        sync_event["status"] = daily_summary["attendance_status"]
        sync_event.update(daily_summary)
        db.commit()
        publish_realtime_event(sync_event)
        return {
            "message": f"{shift.title()} check-in successful",
            **daily_summary,
            "employee_id": actual_employee_id,
            "worker_id": worker_id,
            "shift": shift,
            "check_in_time": now.isoformat(),
            "status": daily_summary["attendance_status"],
            "checkout_reason": None,
        }

    def shift_check_out(
        employee_id: int,
        db=Depends(get_db),
        current_user_id=Depends(check_current_user),
    ):
        # Lock the employee identity and the selected open shift. A repeated
        # checkout waits for the first transaction, then observes no open row.
        actual_employee_id, worker_id = _resolve_employee(
            employee_id, current_user_id, db, lock=True
        )
        today = datetime.now(IST).date()
        row = db.execute(text("""
            SELECT id, employee_id, worker_id, attendance_date,
                   shift, check_in_time, check_out_time
            FROM attendance_shifts
            WHERE employee_id = :employee_id
              AND worker_id IS NOT DISTINCT FROM :worker_id
              AND attendance_date = :attendance_date
              AND check_in_time IS NOT NULL
              AND check_out_time IS NULL
            ORDER BY check_in_time DESC
            LIMIT 1
            FOR UPDATE
        """), {
            "employee_id": actual_employee_id,
            "worker_id": worker_id,
            "attendance_date": today,
        }).mappings().first()

        if not row:
            raise HTTPException(400, "No open attendance session found for today")
        shift_name = str(row["shift"]).upper()
        if shift_name == "EVENING":
            shift_name = "AFTERNOON"
        window = SHIFT_WINDOWS.get(shift_name)
        if window is None:
            raise HTTPException(409, "The recorded attendance shift is not supported.")
        now = min(
            datetime.now(IST).replace(tzinfo=None),
            datetime.combine(today, window[1]),
        )
        if now < row["check_in_time"]:
            raise HTTPException(409, "Checkout time cannot be before check-in time.")
        hours = (now - row["check_in_time"]).total_seconds() / 3600.0
        updated_id = db.execute(text("""
            UPDATE attendance_shifts
            SET check_out_time = :check_out_time, working_hours = :working_hours,
                checkout_reason = 'MANUAL'
            WHERE id = :id AND check_out_time IS NULL
            RETURNING id
        """), {"check_out_time": now, "working_hours": hours, "id": row["id"]}).scalar_one_or_none()
        if updated_id is None:
            db.rollback()
            raise HTTPException(
                409,
                "Attendance session was already checked out. Refresh the attendance screen.",
            )
        sync_event = append_sync_event(db, {
            "event_id": str(uuid.uuid4()),
            "type": "attendance.changed",
            "shop_id": int(current_user_id),
            "attendance_record_id": int(row["id"]),
            "employee_id": int(actual_employee_id),
            "worker_id": worker_id,
            "attendance_date": str(row["attendance_date"]),
            "shift": row["shift"],
            "check_in_time": row["check_in_time"].isoformat() if hasattr(row["check_in_time"], "isoformat") else str(row["check_in_time"]),
            "check_out_time": now.isoformat(),
            "status": "PRESENT",
            "change": "check_out",
            "checkout_reason": "MANUAL",
        })
        day_rows = db.execute(text("""
            SELECT id, employee_id, worker_id, attendance_date, shift,
                   check_in_time, check_out_time, status, working_hours, checkout_reason
            FROM attendance_shifts
            WHERE employee_id = :employee_id
              AND worker_id IS NOT DISTINCT FROM :worker_id
              AND attendance_date = :attendance_date
            ORDER BY check_in_time
        """), {
            "employee_id": actual_employee_id,
            "worker_id": worker_id,
            "attendance_date": row["attendance_date"],
        }).mappings().all()
        daily_summary = _attendance_summary_for_records(
            [_serialize_shift_row(item) for item in day_rows]
        )
        sync_event["status"] = daily_summary["attendance_status"]
        sync_event.update(daily_summary)
        db.commit()
        publish_realtime_event(sync_event)
        return {
            "message": f"{shift_name.title()} check-out successful",
            **daily_summary,
            "checkout_reason": "MANUAL",
            "employee_id": actual_employee_id,
            "worker_id": worker_id,
            "shift": row["shift"],
            "check_out_time": now.isoformat(),
            "working_hours": round(hours, 2),
        }

    def make_shift_attendance_endpoint(legacy_endpoint):
        # Preserve FastAPI's dependency injection contract from the original
        # attendance route. The wrapper's old plain defaults (db=None,
        # current_user_id=None) let requests reach _resolve_employee with no
        # SQLAlchemy session, causing AttributeError: NoneType.query in Render.
        from fastapi import Depends
        from db import get_db
        from security import get_current_user as check_current_user

        def get_shift_attendance(
            employee_id: int,
            from_date=None,
            to_date=None,
            db=Depends(get_db),
            current_user_id=Depends(check_current_user),
        ):
            if db is None:
                raise HTTPException(503, "Database session is temporarily unavailable")
            actual_employee_id, worker_id = _resolve_employee(employee_id, current_user_id, db)
            clauses = [
                "employee_id = :employee_id",
                "worker_id IS NOT DISTINCT FROM :worker_id",
            ]
            params = {"employee_id": actual_employee_id, "worker_id": worker_id}
            if from_date:
                clauses.append("attendance_date >= :from_date")
                params["from_date"] = from_date
            if to_date:
                clauses.append("attendance_date <= :to_date")
                params["to_date"] = to_date

            rows = db.execute(text(
                "SELECT id, employee_id, worker_id, attendance_date, shift, "
                "check_in_time, check_out_time, status, working_hours, checkout_reason "
                "FROM attendance_shifts WHERE " + " AND ".join(clauses) +
                " ORDER BY attendance_date DESC, check_in_time DESC"
            ), params).mappings().all()

            legacy_payload = legacy_endpoint(
                employee_id=employee_id,
                from_date=from_date,
                to_date=to_date,
                db=db,
                current_user_id=current_user_id,
            )
            legacy_records = legacy_payload.get("records", []) if isinstance(legacy_payload, dict) else []
            records = (
                _combine_shift_and_legacy_records(rows, legacy_records)
                if rows else [dict(item) for item in legacy_records]
            )
            records, summaries = _decorate_attendance_records(records)
            latest_summary = summaries[0] if summaries else _attendance_summary_for_records([])
            return {
                **(legacy_payload if isinstance(legacy_payload, dict) else {}),
                "employee_id": employee_id,
                "records": records,
                "attendance_status": latest_summary["attendance_status"],
                "attendance_summary": latest_summary,
                "attendance_summaries": summaries,
                "total_records": len(records),
            }
        return get_shift_attendance

    def make_shift_date_endpoint(legacy_endpoint):
        # Keep FastAPI's dependency injection contract on the date-history route,
        # just as on the employee-history route. Plain None defaults caused
        # db.execute/_resolve_employee to run without a session in production.
        from fastapi import Depends
        from db import get_db
        from security import get_current_user as check_current_user

        def get_shift_attendance_by_date(
            date_str: str,
            employee_id=None,
            current_user_id=Depends(check_current_user),
            db=Depends(get_db),
        ):
            if db is None or current_user_id is None:
                raise HTTPException(503, "Attendance session is temporarily unavailable")
            try:
                att_date = datetime.strptime(date_str, "%Y-%m-%d").date()
            except (TypeError, ValueError):
                raise HTTPException(400, "Date must use YYYY-MM-DD format")

            if employee_id is None:
                actual_employee_id, worker_id = current_user_id, None
            else:
                actual_employee_id, worker_id = _resolve_employee(employee_id, current_user_id, db)

            rows = db.execute(text("""
                SELECT id, employee_id, worker_id, attendance_date, shift,
                       check_in_time, check_out_time, status, working_hours, checkout_reason
                FROM attendance_shifts
                WHERE employee_id = :employee_id
                  AND worker_id IS NOT DISTINCT FROM :worker_id
                  AND attendance_date = :attendance_date
                ORDER BY check_in_time DESC
            """), {
                "employee_id": actual_employee_id,
                "worker_id": worker_id,
                "attendance_date": att_date,
            }).mappings().all()

            legacy_payload = legacy_endpoint(
                date_str=date_str,
                employee_id=employee_id,
                current_user_id=current_user_id,
                db=db,
            )
            legacy_records = legacy_payload.get("records", []) if isinstance(legacy_payload, dict) else []
            records = (
                _combine_shift_and_legacy_records(rows, legacy_records)
                if rows else [dict(item) for item in legacy_records]
            )
            records, summaries = _decorate_attendance_records(records)
            summary = summaries[0] if summaries else _attendance_summary_for_records([])
            statuses = [str(item.get("status", "PRESENT")).upper() for item in records]
            summary_statuses = [item["attendance_status"] for item in summaries]
            leave_identities = {
                (
                    str(item.get("employee_id") or ""),
                    str(item.get("worker_id") or ""),
                    str(item.get("attendance_date") or "").split("T")[0],
                )
                for item in records
                if str(item.get("status") or "").upper() == "LEAVE"
            }
            leave_count = sum(
                1 for item in summaries
                if (
                    str(item.get("employee_id") or ""),
                    str(item.get("worker_id") or ""),
                    str(item.get("attendance_date") or "").split("T")[0],
                ) in leave_identities
            )
            return {
                **(legacy_payload if isinstance(legacy_payload, dict) else {}),
                "date": date_str,
                "total_records": len(records),
                "present": sum(1 for status in summary_statuses if status == "PRESENT"),
                "absent": sum(1 for status in summary_statuses if status == "ABSENT"),
                "half_day": sum(1 for status in summary_statuses if status == "HALF_DAY"),
                "leave": leave_count,
                **summary,
                "attendance_summary": summary,
                "attendance_summaries": summaries,
                "records": records,
            }
        return get_shift_attendance_by_date

    import attendance

    # FastAPI 0.137+ retains included routers as lazy route nodes. Older
    # FastAPI releases flatten copies into app.api.routes. Patch the live source
    # router and any legacy flattened copies so behavior is consistent across
    # supported FastAPI versions.
    route_sets = [
        list(getattr(app_module.api, "routes", [])),
        list(getattr(attendance.router, "routes", [])),
    ]

    def patch_route(route, path: str, methods: set[str]) -> str | None:
        if path not in {"/api/attendance/check-in", "/check-in"} and path not in {
            "/api/attendance/check-out", "/check-out",
            "/api/attendance/employee/{employee_id}", "/employee/{employee_id}",
            "/api/attendance/date/{date_str}", "/date/{date_str}",
        }:
            return None

        route_methods = set(getattr(route, "methods", set()) or set())
        if not (route_methods & methods):
            return None

        if path.endswith("/check-in") and "POST" in route_methods:
            if getattr(route.endpoint, "__retail_mind_patch_kind__", None) != "check-in":
                route.endpoint = shift_check_in
                route.dependant.call = shift_check_in
            return "check-in"

        if path.endswith("/check-out") and "POST" in route_methods:
            if getattr(route.endpoint, "__retail_mind_patch_kind__", None) != "check-out":
                route.endpoint = shift_check_out
                route.dependant.call = shift_check_out
            return "check-out"

        if path.endswith("/employee/{employee_id}") and "GET" in route_methods:
            if getattr(route.endpoint, "__retail_mind_patch_kind__", None) != "employee":
                endpoint = make_shift_attendance_endpoint(route.endpoint)
                endpoint.__retail_mind_patch_kind__ = "employee"
                route.endpoint = endpoint
                route.dependant.call = endpoint
            return "employee"

        if path.endswith("/date/{date_str}") and "GET" in route_methods:
            if getattr(route.endpoint, "__retail_mind_patch_kind__", None) != "date":
                endpoint = make_shift_date_endpoint(route.endpoint)
                endpoint.__retail_mind_patch_kind__ = "date"
                route.endpoint = endpoint
                route.dependant.call = endpoint
            return "date"

        return None

    patched: set[str] = set()
    for routes in route_sets:
        for route in routes:
            path = str(getattr(route, "path", "") or "")
            kind = patch_route(route, path, {"GET", "POST"})
            if kind:
                patched.add(kind)

    expected = {"check-in", "check-out", "employee", "date"}
    if patched == expected:
        print(
            "[ATTENDANCE] production routes patched: check-in, check-out, employee, date",
            flush=True,
        )
    else:
        print(
            f"[ATTENDANCE] route patch warning; found {sorted(patched)}, "
            f"expected {sorted(expected)}",
            flush=True,
        )

    return app_module.api

if __name__ == "__main__":
    boot_started = time_module.perf_counter()

    stage_started = time_module.perf_counter()
    # Versioned schema repairs complete before importing the API module.
    _run_database_migrations()
    print(
        f"[BOOT] Alembic migrations completed in {time_module.perf_counter() - stage_started:.2f}s",
        flush=True,
    )

    stage_started = time_module.perf_counter()
    _ensure_online_order_status_enum()
    _ensure_sales_reference_order_id()
    _ensure_online_delivery_payment_trigger()
    _ensure_workers_table_schema()
    _ensure_shift_table()
    print(
        f"[BOOT] Compatibility database setup completed in {time_module.perf_counter() - stage_started:.2f}s",
        flush=True,
    )

    # app.py can now skip create_all/legacy ALTERs while it imports.
    os.environ["RETAIL_MIND_BOOTSTRAP_COMPLETE"] = "1"
    stage_started = time_module.perf_counter()
    api = _patch_routes()
    from production_hardening_middleware import install as install_production_hardening
    install_production_hardening(api)
    print(
        f"[BOOT] App import and route patch completed in {time_module.perf_counter() - stage_started:.2f}s",
        flush=True,
    )
    print(
        f"[BOOT] Total time before starting Uvicorn: {time_module.perf_counter() - boot_started:.2f}s",
        flush=True,
    )
    # The FastAPI startup hook starts the scheduler for both production_boot.py
    # and direct `uvicorn app:api` launches; do not start a duplicate thread here.
    import uvicorn
    uvicorn.run(api, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
