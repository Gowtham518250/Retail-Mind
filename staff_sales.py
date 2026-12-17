"""Secure staff billing sessions and worker sales performance.

A cashier receives a short-lived, revocable token after verifying a worker-
specific billing PIN. This token is intentionally NOT a general OWNER/WORKER
JWT and is accepted only by explicitly opted-in billing endpoints.
"""
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Optional
import secrets
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, distinct, or_
from sqlalchemy.orm import Session

from db import get_db
from models import (
    Customer,
    Invoice,
    InvoiceLineItem,
    InvoiceStatus,
    Product,
    User,
    Worker,
    WorkerBillingSession,
    WorkerIdentityArchive,
    WorkerOfflineAttributionProof,
)
from rate_limiter import rate_limit_endpoint
from sales_recognition import recognized_invoice_filters
from security import (
    create_access_token,
    decode_token,
    get_current_user_dict,
    hash_password,
    owner_only,
    security_scheme,
    token_fingerprint,
    verify_password,
)

router = APIRouter(prefix="/api/staff-sales", tags=["Staff Sales"])
IST = ZoneInfo("Asia/Kolkata")
WORKER_BILLING_TOKEN_TYPE = "billing_worker_access"
WORKER_BILLING_TOKEN_ROLE = "BILLING_WORKER"
WORKER_OFFLINE_PROOF_TYPE = "worker_offline_attribution"
WORKER_OFFLINE_PROOF_ROLE = "WORKER_BILLING_OFFLINE"
WORKER_BILLING_SESSION_HOURS = 8
WORKER_OFFLINE_PROOF_DAYS = 7
WORKER_BILLING_MAX_FAILED_PINS = 5
WORKER_BILLING_LOCK_MINUTES = 5


def _now_utc_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _worker_public(worker: Worker) -> dict:
    """Never return billing PIN hashes, attendance PINs, salary, or contact data."""
    return {
        "id": worker.id,
        "name": worker.name,
        "position": worker.position or "Staff",
        "status": worker.status or "active",
    }


def _active_worker(worker: Optional[Worker]) -> bool:
    return bool(worker and str(worker.status or "active").strip().casefold() == "active")


def resolve_billing_worker_token(db: Session, token: str, payload: dict) -> dict:
    """Validate a cashier token against live worker, owner, session and auth-version rows."""
    if (
        payload.get("type") != WORKER_BILLING_TOKEN_TYPE
        or str(payload.get("role") or "").strip().upper() != WORKER_BILLING_TOKEN_ROLE
    ):
        raise HTTPException(status_code=401, detail="Invalid staff billing session.")

    try:
        shop_id = int(payload.get("shop_id"))
        subject_shop_id = int(payload.get("sub"))
        worker_id = int(payload.get("worker_id"))
        session_id = int(payload.get("sid"))
        token_version = int(payload.get("billing_auth_version"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid staff billing session.")

    if (
        shop_id <= 0
        or worker_id <= 0
        or session_id <= 0
        or subject_shop_id != shop_id
    ):
        raise HTTPException(status_code=401, detail="Invalid staff billing session.")

    now = _now_utc_naive()
    owner = db.query(User).filter(
        User.id == shop_id,
        User.user_type == "OWNER",
        User.is_active.is_(True),
    ).first()
    if owner is None:
        raise HTTPException(status_code=401, detail="Shop account is no longer active.")

    worker = db.query(Worker).filter(
        Worker.id == worker_id,
        Worker.shopkeeper_id == shop_id,
    ).first()
    if not _active_worker(worker) or not worker.billing_pin_hash:
        raise HTTPException(status_code=401, detail="Worker billing access is no longer active.")

    if int(worker.billing_auth_version or 1) != token_version:
        raise HTTPException(status_code=401, detail="Worker billing session has been revoked.")

    session = db.query(WorkerBillingSession).filter(
        WorkerBillingSession.id == session_id,
        WorkerBillingSession.worker_id == worker_id,
        WorkerBillingSession.shop_id == shop_id,
        WorkerBillingSession.token_hash == token_fingerprint(token),
        WorkerBillingSession.revoked_at.is_(None),
        WorkerBillingSession.expires_at > now,
    ).first()
    if session is None:
        raise HTTPException(status_code=401, detail="Worker billing session has expired or been revoked.")

    return {
        "user_id": shop_id,
        "shop_id": shop_id,
        "worker_id": worker_id,
        "worker_name": worker.name,
        "role": WORKER_BILLING_TOKEN_ROLE,
        "session_id": session.id,
        "payload": payload,
    }


def resolve_offline_seller_proof(db: Session, token: str, payload: dict) -> dict:
    """Validate a 7-day, sync-only proof tied to the original cashier session.

    This proof cannot authenticate normal API routes. It only identifies the
    worker who created queued bills while their cashier session was active.
    """
    if (
        payload.get("type") != WORKER_OFFLINE_PROOF_TYPE
        or str(payload.get("role") or "").strip().upper() != WORKER_OFFLINE_PROOF_ROLE
    ):
        raise HTTPException(status_code=401, detail="Invalid offline seller proof.")

    try:
        shop_id = int(payload.get("shop_id"))
        worker_id = int(payload.get("worker_id"))
        session_id = int(payload.get("sid"))
        token_version = int(payload.get("billing_auth_version"))
        subject_shop_id = int(payload.get("sub"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid offline seller proof.")

    if min(shop_id, worker_id, session_id) <= 0 or subject_shop_id != shop_id:
        raise HTTPException(status_code=401, detail="Invalid offline seller proof.")

    now = _now_utc_naive()
    owner = db.query(User).filter(
        User.id == shop_id,
        User.user_type == "OWNER",
        User.is_active.is_(True),
    ).first()
    if owner is None:
        raise HTTPException(status_code=401, detail="Offline seller access is no longer active.")
    worker = db.query(Worker).filter(
        Worker.id == worker_id,
        Worker.shopkeeper_id == shop_id,
    ).first()
    proof_hash = token_fingerprint(token)

    # While the worker remains active, validate against the original session.
    if worker is not None:
        if not _active_worker(worker) or not worker.billing_pin_hash:
            raise HTTPException(status_code=401, detail="Offline seller access is no longer active.")
        if int(worker.billing_auth_version or 1) != token_version:
            raise HTTPException(status_code=401, detail="Offline seller proof has been revoked.")
        session = db.query(WorkerBillingSession).filter(
            WorkerBillingSession.id == session_id,
            WorkerBillingSession.worker_id == worker_id,
            WorkerBillingSession.shop_id == shop_id,
            WorkerBillingSession.offline_attribution_hash == proof_hash,
            WorkerBillingSession.offline_attribution_expires_at > now,
            WorkerBillingSession.revoked_at.is_(None),
        ).first()
        if session is None:
            raise HTTPException(status_code=401, detail="Offline seller proof has expired or been revoked.")
        worker_name = worker.name
    else:
        # Hard deletion removes normal sessions and all ordinary worker access.
        # Only the previously copied, short-lived proof can identify an already
        # queued sale on this dedicated sync route.
        archived = db.query(WorkerIdentityArchive).filter(
            WorkerIdentityArchive.worker_id == worker_id,
            WorkerIdentityArchive.shop_id == shop_id,
        ).first()
        grant = db.query(WorkerOfflineAttributionProof).filter(
            WorkerOfflineAttributionProof.worker_id == worker_id,
            WorkerOfflineAttributionProof.shop_id == shop_id,
            WorkerOfflineAttributionProof.session_id == session_id,
            WorkerOfflineAttributionProof.billing_auth_version == token_version,
            WorkerOfflineAttributionProof.offline_attribution_hash == proof_hash,
            WorkerOfflineAttributionProof.expires_at > now,
        ).first()
        if archived is None or grant is None:
            raise HTTPException(status_code=401, detail="Offline seller proof has expired or been revoked.")
        worker_name = archived.worker_name
        session_id = grant.session_id

    return {
        "user_id": shop_id,
        "shop_id": shop_id,
        "worker_id": worker_id,
        "worker_name": worker_name,
        "role": WORKER_BILLING_TOKEN_ROLE,
        "session_id": session_id,
        "offline_attribution": True,
        "payload": payload,
    }


def get_billing_actor(
    credentials: HTTPAuthorizationCredentials = Depends(security_scheme),
    db: Session = Depends(get_db),
) -> dict:
    """Allow an owner token or the limited staff billing token, never a generic worker token."""
    token = credentials.credentials
    payload = decode_token(token)
    if payload.get("type") == WORKER_BILLING_TOKEN_TYPE:
        return resolve_billing_worker_token(db, token, payload)

    current_user = get_current_user_dict(credentials, db)
    if current_user.get("role") != "OWNER":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="A shop owner or authenticated billing worker is required.",
        )
    return current_user


def get_billing_worker(
    actor: dict = Depends(get_billing_actor),
) -> dict:
    if actor.get("role") != WORKER_BILLING_TOKEN_ROLE or not actor.get("worker_id"):
        raise HTTPException(status_code=403, detail="This action requires an authenticated worker session.")
    return actor


class WorkerBillingLoginRequest(BaseModel):
    worker_id: int = Field(..., gt=0)
    pin: str = Field(..., min_length=6, max_length=8, pattern=r"^[0-9]{6,8}$")
    device_id: Optional[str] = Field(default=None, max_length=100)


class WorkerBillingPinUpdate(BaseModel):
    pin: str = Field(..., min_length=6, max_length=8, pattern=r"^[0-9]{6,8}$")


def _performance_range(days: int, start_date: Optional[date], end_date: Optional[date]):
    today = datetime.now(IST).date()
    if start_date is None:
        start_date = today - timedelta(days=max(1, min(days, 365)) - 1)
    if end_date is None:
        end_date = today
    if start_date > end_date:
        raise HTTPException(status_code=422, detail="start_date must be on or before end_date.")
    local_start = datetime.combine(start_date, time.min, tzinfo=IST)
    local_end = datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=IST)
    start_utc = local_start.astimezone(timezone.utc).replace(tzinfo=None)
    end_utc = local_end.astimezone(timezone.utc).replace(tzinfo=None)
    return start_date, end_date, start_utc, end_utc


def _recognized_invoice_query(db: Session, shop_id: int, start_utc, end_utc):
    return (
        db.query(Invoice)
        .filter(
            Invoice.user_id == shop_id,
            Invoice.created_at >= start_utc,
            Invoice.created_at < end_utc,
            Invoice.status.notin_([InvoiceStatus.CANCELLED, InvoiceStatus.DRAFT]),
            *recognized_invoice_filters(),
        )
    )


def _worker_sales_summary(db: Session, shop_id: int, worker_id: int, start_utc, end_utc) -> dict:
    invoices = _recognized_invoice_query(db, shop_id, start_utc, end_utc).filter(
        or_(
            Invoice.sold_by_worker_id == worker_id,
            Invoice.sold_by_worker_id_snapshot == worker_id,
        ),
        Invoice.seller_attribution_source == "AUTHENTICATED_WORKER",
    )
    bill_count, total_sales = invoices.with_entities(
        func.count(Invoice.id),
        func.coalesce(func.sum(Invoice.total_amount), 0),
    ).one()
    items_sold = (
        db.query(func.coalesce(func.sum(InvoiceLineItem.quantity), 0))
        .join(Invoice, Invoice.id == InvoiceLineItem.invoice_id)
        .filter(
            Invoice.user_id == shop_id,
            Invoice.sold_by_worker_id == worker_id,
            Invoice.seller_attribution_source == "AUTHENTICATED_WORKER",
            Invoice.created_at >= start_utc,
            Invoice.created_at < end_utc,
            Invoice.status.notin_([InvoiceStatus.CANCELLED, InvoiceStatus.DRAFT]),
            *recognized_invoice_filters(),
        )
        .scalar()
    )
    return {
        "bill_count": int(bill_count or 0),
        "total_sales": float(total_sales or 0),
        "items_sold": float(items_sold or 0),
        "average_bill_value": float(total_sales or 0) / int(bill_count or 1),
    }


@router.post("/login")
@rate_limit_endpoint(max_requests=5, window_seconds=60)
def worker_billing_login(
    data: WorkerBillingLoginRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """Verify a worker-specific billing PIN and issue an eight-hour restricted session."""
    now = _now_utc_naive()
    worker = (
        db.query(Worker)
        .filter(Worker.id == data.worker_id)
        .with_for_update()
        .first()
    )
    # Use one generic credential error to avoid disclosing whether a worker ID exists.
    if worker is None or not worker.billing_pin_hash or not _active_worker(worker):
        raise HTTPException(status_code=401, detail="Invalid worker ID or billing PIN.")

    owner = db.query(User).filter(
        User.id == worker.shopkeeper_id,
        User.user_type == "OWNER",
        User.is_active.is_(True),
    ).first()
    if owner is None:
        raise HTTPException(status_code=401, detail="Invalid worker ID or billing PIN.")

    locked_until = worker.billing_pin_locked_until
    if locked_until and locked_until > now:
        raise HTTPException(
            status_code=429,
            detail="Billing login is temporarily locked. Ask the owner to reset access or try again later.",
        )

    try:
        pin_matches = verify_password(data.pin, worker.billing_pin_hash)
    except Exception:
        pin_matches = False

    if not pin_matches:
        worker.billing_pin_failed_attempts = int(worker.billing_pin_failed_attempts or 0) + 1
        lock_applied = worker.billing_pin_failed_attempts >= WORKER_BILLING_MAX_FAILED_PINS
        if lock_applied:
            worker.billing_pin_locked_until = now + timedelta(minutes=WORKER_BILLING_LOCK_MINUTES)
        try:
            db.commit()
        except Exception:
            db.rollback()
            raise HTTPException(status_code=503, detail="Unable to verify worker credentials right now.")
        if lock_applied:
            raise HTTPException(
                status_code=429,
                detail="Too many incorrect billing PIN attempts. Ask the owner to reset access.",
            )
        raise HTTPException(status_code=401, detail="Invalid worker ID or billing PIN.")

    worker.billing_pin_failed_attempts = 0
    worker.billing_pin_locked_until = None
    expires_at = now + timedelta(hours=WORKER_BILLING_SESSION_HOURS)
    session = WorkerBillingSession(
        worker_id=worker.id,
        shop_id=worker.shopkeeper_id,
        token_hash=secrets.token_hex(32),
        device_id=(data.device_id or "").strip()[:100] or None,
        expires_at=expires_at,
    )
    db.add(session)
    try:
        db.flush()
        auth_claims = {
            "sub": str(worker.shopkeeper_id),
            "shop_id": worker.shopkeeper_id,
            "worker_id": worker.id,
            "billing_auth_version": int(worker.billing_auth_version or 1),
            "sid": session.id,
        }
        token = create_access_token(
            {
                **auth_claims,
                "role": WORKER_BILLING_TOKEN_ROLE,
                "type": WORKER_BILLING_TOKEN_TYPE,
            },
            expires_delta=timedelta(hours=WORKER_BILLING_SESSION_HOURS),
        )
        offline_expires_at = now + timedelta(days=WORKER_OFFLINE_PROOF_DAYS)
        offline_proof = create_access_token(
            {
                **auth_claims,
                "role": WORKER_OFFLINE_PROOF_ROLE,
                "type": WORKER_OFFLINE_PROOF_TYPE,
            },
            expires_delta=timedelta(days=WORKER_OFFLINE_PROOF_DAYS),
        )
        session.token_hash = token_fingerprint(token)
        session.offline_attribution_hash = token_fingerprint(offline_proof)
        session.offline_attribution_expires_at = offline_expires_at
        db.commit()
    except Exception:
        db.rollback()
        raise HTTPException(status_code=503, detail="Unable to create a worker billing session.")

    return {
        "access_token": token,
        "token_type": "bearer",
        "role": WORKER_BILLING_TOKEN_ROLE,
        "expires_in": WORKER_BILLING_SESSION_HOURS * 60 * 60,
        "expires_at": expires_at.isoformat() + "Z",
        "offline_attribution_token": offline_proof,
        "offline_attribution_expires_at": offline_expires_at.isoformat() + "Z",
        "offline_attribution_valid_days": WORKER_OFFLINE_PROOF_DAYS,
        "worker": _worker_public(worker),
        "shop_id": worker.shopkeeper_id,
    }


@router.post("/offline-sync")
def worker_offline_invoice_sync(
    data_payload: dict = Body(...),
    credentials: HTTPAuthorizationCredentials = Depends(security_scheme),
    db: Session = Depends(get_db),
):
    """Sync queued invoices using the signed seller proof from the original login.

    Only this route accepts WORKER_OFFLINE_PROOF_TYPE. The proof cannot read
    catalogs or use normal billing/payment endpoints.
    """
    token = credentials.credentials
    payload = decode_token(token)
    actor = resolve_offline_seller_proof(db, token, payload)
    try:
        from invoices_billing import InvoiceSyncCreate, sync_offline_invoice
        validator = getattr(InvoiceSyncCreate, "model_validate", None)
        data = validator(data_payload) if validator else InvoiceSyncCreate.parse_obj(data_payload)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=422, detail="Invalid offline invoice payload.") from exc
    return sync_offline_invoice(data, db=db, current_user=actor)


@router.get("/me")
def worker_billing_me(actor: dict = Depends(get_billing_worker)):
    return {
        "worker": {
            "id": actor["worker_id"],
            "name": actor["worker_name"],
        },
        "shop_id": actor["shop_id"],
        "session_id": actor["session_id"],
    }


@router.post("/logout")
def worker_billing_logout(
    actor: dict = Depends(get_billing_worker),
    db: Session = Depends(get_db),
):
    session = db.query(WorkerBillingSession).filter(
        WorkerBillingSession.id == actor["session_id"],
        WorkerBillingSession.worker_id == actor["worker_id"],
        WorkerBillingSession.shop_id == actor["shop_id"],
        WorkerBillingSession.revoked_at.is_(None),
    ).first()
    if session:
        session.revoked_at = _now_utc_naive()
        try:
            db.commit()
        except Exception:
            db.rollback()
            raise HTTPException(status_code=503, detail="Unable to close worker session.")
    return {"success": True, "message": "Worker billing session closed."}


@router.get("/workers")
def list_staff_sales_workers(
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    shop_id = int(current_user["user_id"])
    workers = db.query(Worker).filter(
        Worker.shopkeeper_id == shop_id
    ).order_by(Worker.name.asc(), Worker.id.asc()).all()
    return {
        "workers": [
            {
                **_worker_public(worker),
                "billing_enabled": bool(worker.billing_pin_hash),
            }
            for worker in workers
        ]
    }


@router.put("/workers/{worker_id}/billing-pin")
def set_worker_billing_pin(
    worker_id: int,
    data: WorkerBillingPinUpdate,
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    """Owner-managed PIN setup/reset revokes every existing worker device session."""
    shop_id = int(current_user["user_id"])
    worker = db.query(Worker).filter(
        Worker.id == worker_id,
        Worker.shopkeeper_id == shop_id,
    ).with_for_update().first()
    if worker is None:
        raise HTTPException(status_code=404, detail="Worker not found.")
    if not _active_worker(worker):
        raise HTTPException(status_code=409, detail="Reactivate the worker before enabling billing access.")

    old_version = int(worker.billing_auth_version or 1)
    worker.billing_pin_hash = hash_password(data.pin)
    worker.billing_auth_version = old_version + 1
    worker.billing_pin_failed_attempts = 0
    worker.billing_pin_locked_until = None
    now = _now_utc_naive()
    db.query(WorkerBillingSession).filter(
        WorkerBillingSession.worker_id == worker.id,
        WorkerBillingSession.shop_id == shop_id,
        WorkerBillingSession.revoked_at.is_(None),
    ).update({"revoked_at": now}, synchronize_session=False)
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise HTTPException(status_code=503, detail="Unable to update worker billing access.")

    return {
        "success": True,
        "worker_id": worker.id,
        "billing_enabled": True,
        "message": "Billing PIN updated. All previous worker sessions have been revoked.",
    }


@router.delete("/workers/{worker_id}/billing-pin")
def disable_worker_billing_pin(
    worker_id: int,
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    shop_id = int(current_user["user_id"])
    worker = db.query(Worker).filter(
        Worker.id == worker_id,
        Worker.shopkeeper_id == shop_id,
    ).with_for_update().first()
    if worker is None:
        raise HTTPException(status_code=404, detail="Worker not found.")
    worker.billing_pin_hash = None
    worker.billing_auth_version = int(worker.billing_auth_version or 1) + 1
    worker.billing_pin_failed_attempts = 0
    worker.billing_pin_locked_until = None
    now = _now_utc_naive()
    db.query(WorkerBillingSession).filter(
        WorkerBillingSession.worker_id == worker.id,
        WorkerBillingSession.shop_id == shop_id,
        WorkerBillingSession.revoked_at.is_(None),
    ).update({"revoked_at": now}, synchronize_session=False)
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise HTTPException(status_code=503, detail="Unable to disable worker billing access.")
    return {"success": True, "worker_id": worker.id, "billing_enabled": False}


@router.post("/workers/{worker_id}/deactivate")
def deactivate_staff_sales_worker(
    worker_id: int,
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    shop_id = int(current_user["user_id"])
    worker = db.query(Worker).filter(
        Worker.id == worker_id,
        Worker.shopkeeper_id == shop_id,
    ).with_for_update().first()
    if worker is None:
        raise HTTPException(status_code=404, detail="Worker not found.")
    worker.status = "inactive"
    worker.billing_pin_hash = None
    worker.billing_auth_version = int(worker.billing_auth_version or 1) + 1
    worker.billing_pin_failed_attempts = 0
    worker.billing_pin_locked_until = None
    now = _now_utc_naive()
    db.query(WorkerBillingSession).filter(
        WorkerBillingSession.worker_id == worker.id,
        WorkerBillingSession.shop_id == shop_id,
        WorkerBillingSession.revoked_at.is_(None),
    ).update({"revoked_at": now}, synchronize_session=False)
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise HTTPException(status_code=503, detail="Unable to deactivate worker.")
    return {"success": True, "worker_id": worker.id, "status": "inactive"}


@router.post("/workers/{worker_id}/reactivate")
def reactivate_staff_sales_worker(
    worker_id: int,
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    shop_id = int(current_user["user_id"])
    worker = db.query(Worker).filter(
        Worker.id == worker_id,
        Worker.shopkeeper_id == shop_id,
    ).with_for_update().first()
    if worker is None:
        raise HTTPException(status_code=404, detail="Worker not found.")
    worker.status = "active"
    worker.billing_auth_version = int(worker.billing_auth_version or 1) + 1
    worker.billing_pin_failed_attempts = 0
    worker.billing_pin_locked_until = None
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise HTTPException(status_code=503, detail="Unable to reactivate worker.")
    return {
        "success": True,
        "worker_id": worker.id,
        "status": "active",
        "billing_enabled": bool(worker.billing_pin_hash),
        "message": "Worker reactivated. Set a new billing PIN if billing access is required.",
    }


@router.get("/catalog/products")
def get_staff_billing_products(
    search: Optional[str] = Query(default=None, max_length=100),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=250),
    actor: dict = Depends(get_billing_actor),
    db: Session = Depends(get_db),
):
    shop_id = int(actor["shop_id"])
    query = db.query(Product).filter(
        Product.user_id == shop_id,
        Product.is_active.is_(True),
    )
    clean = (search or "").strip()
    if clean:
        pattern = f"%{clean}%"
        query = query.filter(or_(
            Product.product_name.ilike(pattern),
            Product.sku.ilike(pattern),
        ))
    total = query.count()
    rows = query.order_by(Product.product_name.asc(), Product.id.asc()).offset(skip).limit(limit).all()
    return {
        "items": [
            {
                "id": row.id,
                "product_name": row.product_name,
                "sku": row.sku,
                "category": row.category,
                "unit": row.unit or "pcs",
                "unit_price": float(row.unit_price or 0),
                "current_stock": float(row.current_stock or 0),
                "is_active": bool(row.is_active),
            }
            for row in rows
        ],
        "total": total,
        "skip": skip,
        "limit": limit,
    }


@router.get("/catalog/customers")
def get_staff_billing_customers(
    search: Optional[str] = Query(default=None, max_length=100),
    limit: int = Query(default=50, ge=1, le=100),
    actor: dict = Depends(get_billing_actor),
    db: Session = Depends(get_db),
):
    shop_id = int(actor["shop_id"])
    query = db.query(Customer).filter(
        Customer.user_id == shop_id,
        Customer.is_active.is_(True),
    )
    clean = (search or "").strip()
    if clean:
        pattern = f"%{clean}%"
        query = query.filter(or_(
            Customer.customer_name.ilike(pattern),
            Customer.phone.ilike(pattern),
        ))
    rows = query.order_by(Customer.customer_name.asc(), Customer.id.asc()).limit(limit).all()
    return {
        "customers": [
            {
                "id": row.id,
                "customer_name": row.customer_name,
                "phone": row.phone,
            }
            for row in rows
        ],
        "count": len(rows),
    }


@router.get("/leaderboard")
def get_staff_sales_leaderboard(
    days: int = Query(default=7, ge=1, le=365),
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    """Owner-only sales ranking that retains deleted workers through snapshots."""
    shop_id = int(current_user["user_id"])
    _start_date, _end_date, start_utc, end_utc = _performance_range(days, start_date, end_date)

    seller_worker_key = func.coalesce(
        Invoice.sold_by_worker_id_snapshot,
        Invoice.sold_by_worker_id,
    )
    verified_worker_join = and_(
        Worker.id == seller_worker_key,
        Worker.shopkeeper_id == shop_id,
        Invoice.seller_attribution_source == "AUTHENTICATED_WORKER",
    )
    archived_worker_join = and_(
        WorkerIdentityArchive.worker_id == seller_worker_key,
        WorkerIdentityArchive.shop_id == shop_id,
        Invoice.seller_attribution_source == "AUTHENTICATED_WORKER",
    )
    seller_name = func.coalesce(
        Worker.name,
        WorkerIdentityArchive.worker_name,
        Invoice.sold_by_worker_name_snapshot,
    )
    seller_position = func.coalesce(Worker.position, WorkerIdentityArchive.position)

    base_query = (
        _recognized_invoice_query(db, shop_id, start_utc, end_utc)
        .filter(Invoice.seller_attribution_source == "AUTHENTICATED_WORKER")
        .outerjoin(Worker, verified_worker_join)
        .outerjoin(WorkerIdentityArchive, archived_worker_join)
    )
    invoice_rows = (
        base_query.with_entities(
            seller_worker_key,
            seller_name,
            seller_position,
            func.count(Invoice.id),
            func.coalesce(func.sum(Invoice.total_amount), 0),
        )
        .group_by(seller_worker_key, seller_name, seller_position)
        .all()
    )
    units_rows = (
        db.query(
            seller_worker_key,
            func.coalesce(func.sum(InvoiceLineItem.quantity), 0),
            func.count(distinct(InvoiceLineItem.product_id)),
        )
        .join(Invoice, Invoice.id == InvoiceLineItem.invoice_id)
        .outerjoin(Worker, verified_worker_join)
        .outerjoin(WorkerIdentityArchive, archived_worker_join)
        .filter(
            Invoice.user_id == shop_id,
            Invoice.created_at >= start_utc,
            Invoice.created_at < end_utc,
            Invoice.status.notin_([InvoiceStatus.CANCELLED, InvoiceStatus.DRAFT]),
            Invoice.seller_attribution_source == "AUTHENTICATED_WORKER",
            *recognized_invoice_filters(),
        )
        .group_by(seller_worker_key)
        .all()
    )
    units_by_worker = {
        worker_id: {"items_sold": float(quantity or 0), "unique_products": int(unique_count or 0)}
        for worker_id, quantity, unique_count in units_rows
    }

    # Owner sales are reported separately using the shop owner's tenant ID.
    owner_bill_count, owner_total_sales = (
        _recognized_invoice_query(db, shop_id, start_utc, end_utc)
        .filter(Invoice.seller_attribution_source == "OWNER")
        .with_entities(
            func.count(Invoice.id),
            func.coalesce(func.sum(Invoice.total_amount), 0),
        )
        .one()
    )
    owner_item_stats = (
        db.query(
            func.coalesce(func.sum(InvoiceLineItem.quantity), 0),
            func.count(distinct(InvoiceLineItem.product_id)),
        )
        .join(Invoice, Invoice.id == InvoiceLineItem.invoice_id)
        .filter(
            Invoice.user_id == shop_id,
            Invoice.created_at >= start_utc,
            Invoice.created_at < end_utc,
            Invoice.status.notin_([InvoiceStatus.CANCELLED, InvoiceStatus.DRAFT]),
            Invoice.seller_attribution_source == "OWNER",
            *recognized_invoice_filters(),
        )
        .one()
    )
    owner_sales = {
        "seller_type": "OWNER",
        "seller_id": shop_id,
        "seller_name": "Owner",
        "bill_count": int(owner_bill_count or 0),
        "total_sales": float(owner_total_sales or 0),
        "items_sold": float(owner_item_stats[0] or 0),
        "unique_products": int(owner_item_stats[1] or 0),
        "average_bill_value": float(owner_total_sales or 0) / int(owner_bill_count or 1),
    }

    leaderboard = []
    unattributed = None
    for worker_id, worker_name, position, bill_count, total_sales in invoice_rows:
        item_stats = units_by_worker.get(worker_id, {"items_sold": 0.0, "unique_products": 0})
        entry = {
            "worker_id": worker_id,
            "seller_type": "WORKER" if worker_id is not None else "UNATTRIBUTED",
            "seller_id": worker_id,
            "worker_name": worker_name or "Unattributed",
            "position": position,
            "bill_count": int(bill_count or 0),
            "total_sales": float(total_sales or 0),
            "items_sold": item_stats["items_sold"],
            "unique_products": item_stats["unique_products"],
            "average_bill_value": float(total_sales or 0) / int(bill_count or 1),
        }
        if worker_id is None:
            unattributed = entry
        else:
            leaderboard.append(entry)

    leaderboard.sort(key=lambda row: (-row["total_sales"], -row["items_sold"], row["worker_name"].casefold()))
    for rank, entry in enumerate(leaderboard, start=1):
        entry["rank"] = rank

    return {
        "period": {"start": _start_date.isoformat(), "end": _end_date.isoformat()},
        "ranking_basis": "authenticated worker invoice value after discounts; cancelled, draft and unverified legacy invoices are excluded",
        "owner_sales": owner_sales,
        "leaderboard": leaderboard,
        "unattributed": unattributed or {
            "worker_id": None,
            "worker_name": "Owner / unattributed",
            "bill_count": 0,
            "total_sales": 0.0,
            "items_sold": 0.0,
            "unique_products": 0,
            "average_bill_value": 0.0,
        },
    }


@router.get("/workers/{worker_id}/products")
def get_worker_product_performance(
    worker_id: int,
    days: int = Query(default=30, ge=1, le=365),
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    shop_id = int(current_user["user_id"])
    worker = db.query(Worker).filter(
        Worker.id == worker_id,
        Worker.shopkeeper_id == shop_id,
    ).first()
    if worker is None:
        raise HTTPException(status_code=404, detail="Worker not found.")
    _start_date, _end_date, start_utc, end_utc = _performance_range(days, start_date, end_date)
    rows = (
        db.query(
            InvoiceLineItem.product_id,
            InvoiceLineItem.description,
            func.coalesce(func.sum(InvoiceLineItem.quantity), 0),
            func.coalesce(func.sum(InvoiceLineItem.line_total), 0),
            func.count(distinct(Invoice.id)),
        )
        .join(Invoice, Invoice.id == InvoiceLineItem.invoice_id)
        .filter(
            Invoice.user_id == shop_id,
            Invoice.sold_by_worker_id == worker_id,
            Invoice.seller_attribution_source == "AUTHENTICATED_WORKER",
            Invoice.created_at >= start_utc,
            Invoice.created_at < end_utc,
            Invoice.status.notin_([InvoiceStatus.CANCELLED, InvoiceStatus.DRAFT]),
            *recognized_invoice_filters(),
        )
        .group_by(InvoiceLineItem.product_id, InvoiceLineItem.description)
        .order_by(func.sum(InvoiceLineItem.quantity).desc(), InvoiceLineItem.description.asc())
        .all()
    )
    return {
        "worker": _worker_public(worker),
        "period": {"start": _start_date.isoformat(), "end": _end_date.isoformat()},
        "products": [
            {
                "product_id": product_id,
                "product_name": description or "Unknown product",
                "quantity_sold": float(quantity or 0),
                "sales_value": float(sales_value or 0),
                "bill_count": int(bill_count or 0),
            }
            for product_id, description, quantity, sales_value, bill_count in rows
        ],
    }


@router.get("/me/summary")
def get_worker_own_sales_summary(
    days: int = Query(default=7, ge=1, le=365),
    actor: dict = Depends(get_billing_worker),
    db: Session = Depends(get_db),
):
    today = datetime.now(IST).date()
    start = today - timedelta(days=days - 1)
    _start_date, _end_date, start_utc, end_utc = _performance_range(days, start, today)
    summary = _worker_sales_summary(
        db,
        int(actor["shop_id"]),
        int(actor["worker_id"]),
        start_utc,
        end_utc,
    )
    return {
        "worker": {"id": actor["worker_id"], "name": actor["worker_name"]},
        "period": {"start": start.isoformat(), "end": today.isoformat()},
        **summary,
    }


@router.get("/me/invoices")
def get_worker_own_invoices(
    limit: int = Query(default=50, ge=1, le=100),
    actor: dict = Depends(get_billing_worker),
    db: Session = Depends(get_db),
):
    rows = (
        db.query(Invoice)
        .filter(
            Invoice.user_id == actor["shop_id"],
            Invoice.sold_by_worker_id == actor["worker_id"],
            Invoice.seller_attribution_source == "AUTHENTICATED_WORKER",
        )
        .order_by(Invoice.created_at.desc(), Invoice.id.desc())
        .limit(limit)
        .all()
    )
    return {
        "invoices": [
            {
                "id": row.id,
                "invoice_number": row.invoice_number,
                "customer_name": row.customer_name,
                "total_amount": float(row.total_amount or 0),
                "paid_amount": float(row.paid_amount or 0),
                "payment_status": str(getattr(row.payment_status, "value", row.payment_status)),
                "status": str(getattr(row.status, "value", row.status)),
                "invoice_date": row.invoice_date.isoformat() if row.invoice_date else None,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in rows
        ]
    }
