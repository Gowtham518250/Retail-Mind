"""Shared, transactional hard deletion for operational worker records."""
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy.orm import Session

from models import (
    Attendance,
    Invoice,
    LeaveRequest,
    Worker,
    WorkerBillingSession,
    WorkerIdentityArchive,
    WorkerOfflineAttributionProof,
    sales,
)


def hard_delete_worker(db: Session, *, shop_id: int, worker_id: int) -> dict:
    """Archive history and still-valid offline proofs, then physically delete Worker.

    The caller commits/rolls back. The worker row lock serializes deletion with
    billing and attendance operations that also lock that same row.
    """
    shop_id, worker_id = int(shop_id), int(worker_id)
    worker = (
        db.query(Worker)
        .filter(Worker.id == worker_id, Worker.shopkeeper_id == shop_id)
        .with_for_update()
        .first()
    )
    if worker is None:
        raise HTTPException(status_code=404, detail="Worker not found.")

    if db.query(WorkerIdentityArchive.worker_id).filter(
        WorkerIdentityArchive.worker_id == worker_id,
        WorkerIdentityArchive.shop_id == shop_id,
    ).first():
        raise HTTPException(status_code=409, detail="Worker history is already archived.")

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    worker_name = str(worker.name or "Worker")[:100]
    db.add(WorkerIdentityArchive(
        worker_id=worker_id,
        shop_id=shop_id,
        worker_name=worker_name,
        position=(str(worker.position)[:100] if worker.position else None),
        salary=worker.salary,
        join_date=worker.join_date,
        deleted_at=now,
    ))

    # The invoice FK becomes NULL on deletion; capture immutable seller fields first.
    db.query(Invoice).filter(
        Invoice.user_id == shop_id,
        Invoice.sold_by_worker_id == worker_id,
        Invoice.seller_attribution_source == "AUTHENTICATED_WORKER",
    ).update({
        Invoice.sold_by_worker_id_snapshot: worker_id,
        Invoice.sold_by_worker_name_snapshot: worker_name,
    }, synchronize_session=False)

    db.query(sales).filter(
        sales.shopkeeper_id == shop_id,
        sales.sold_by_worker_id == worker_id,
        sales.seller_attribution_source == "AUTHENTICATED_WORKER",
    ).update({
        sales.sold_by_worker_id_snapshot: worker_id,
        sales.sold_by_worker_name_snapshot: worker_name,
    }, synchronize_session=False)

    db.query(Attendance).filter(
        Attendance.employee_id == shop_id,
        Attendance.worker_id == worker_id,
    ).update({
        Attendance.worker_id_snapshot: worker_id,
        Attendance.worker_name_snapshot: worker_name,
    }, synchronize_session=False)

    db.query(LeaveRequest).filter(
        LeaveRequest.employee_id == shop_id,
        LeaveRequest.worker_id == worker_id,
    ).update({
        LeaveRequest.worker_id_snapshot: worker_id,
        LeaveRequest.worker_name_snapshot: worker_name,
    }, synchronize_session=False)

    # Preserve only unexpired proofs for already-created offline bills. The
    # resulting archive row is accepted exclusively by /offline-sync; it cannot
    # be used for normal billing/login or to create fresh worker sessions.
    sessions = (
        db.query(WorkerBillingSession)
        .filter(
            WorkerBillingSession.worker_id == worker_id,
            WorkerBillingSession.shop_id == shop_id,
            WorkerBillingSession.revoked_at.is_(None),
            WorkerBillingSession.offline_attribution_hash.is_not(None),
            WorkerBillingSession.offline_attribution_expires_at > now,
        )
        .with_for_update()
        .all()
    )
    for session in sessions:
        db.add(WorkerOfflineAttributionProof(
            worker_id=worker_id,
            shop_id=shop_id,
            session_id=int(session.id),
            worker_name=worker_name,
            billing_auth_version=int(worker.billing_auth_version or 1),
            offline_attribution_hash=session.offline_attribution_hash,
            expires_at=session.offline_attribution_expires_at,
            created_at=now,
        ))

    # Explicitly remove every normal billing session after preserving only
    # the sync-only proofs above. This keeps behavior correct on databases
    # where FK cascade enforcement is not enabled in the test environment.
    db.query(WorkerBillingSession).filter(
        WorkerBillingSession.worker_id == worker_id,
        WorkerBillingSession.shop_id == shop_id,
    ).delete(synchronize_session=False)

    db.delete(worker)
    db.flush()
    return {
        "worker_id": worker_id,
        "worker_name": worker_name,
        "offline_proofs_preserved": len(sessions),
    }
