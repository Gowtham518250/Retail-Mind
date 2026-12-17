"""Security and contract regressions for individual staff billing sessions."""

from inspect import getsource, signature
from pathlib import Path

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from invoices_billing import (
    InvoiceSyncCreate,
    create_invoice,
    create_invoice_payment,
    create_verified_payment_intent,
    get_next_bill_number,
    sync_offline_invoice,
    update_invoice_payment,
    _resolve_invoice_seller_identity,
)
from models import (
    Worker, WorkerBillingSession, WorkerIdentityArchive,
    WorkerOfflineAttributionProof, Invoice, Attendance, LeaveRequest,
)
from attendance import (
    owner_shop_id,
    create_worker,
    get_workers,
    update_worker,
    delete_worker,
)
from security import _validated_access_user_id
from worker_deletion import hard_delete_worker
from staff_sales import (
    WORKER_BILLING_SESSION_HOURS,
    WORKER_BILLING_TOKEN_TYPE,
    WorkerBillingLoginRequest,
    WorkerBillingPinUpdate,
    _worker_public,
    get_billing_actor,
    get_staff_sales_leaderboard,
    resolve_billing_worker_token,
    resolve_offline_seller_proof,
    worker_offline_invoice_sync,
    set_worker_billing_pin,
    disable_worker_billing_pin,
    deactivate_staff_sales_worker,
)


ROOT = Path(__file__).resolve().parents[1]


def read_source(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def _route_dependency(function, parameter: str):
    item = signature(function).parameters[parameter].default
    return getattr(item, "dependency", None)


def test_worker_billing_credentials_are_separate_from_attendance_pin():
    worker_columns = set(Worker.__table__.columns.keys())
    assert "pin" in worker_columns
    assert "billing_pin_hash" in worker_columns
    assert "billing_auth_version" in worker_columns
    assert "billing_pin_failed_attempts" in worker_columns
    assert "billing_pin_locked_until" in worker_columns


def test_worker_billing_session_is_persisted_and_revocable():
    columns = set(WorkerBillingSession.__table__.columns.keys())
    assert {
        "worker_id",
        "shop_id",
        "token_hash",
        "offline_attribution_hash",
        "offline_attribution_expires_at",
        "device_id",
        "expires_at",
        "revoked_at",
        "created_at",
        "last_seen_at",
    } <= columns
    assert WORKER_BILLING_SESSION_HOURS == 8
    assert WORKER_BILLING_TOKEN_TYPE == "billing_worker_access"


def test_billing_pin_requires_six_to_eight_digits():
    assert WorkerBillingLoginRequest(worker_id=1, pin="123456")
    assert WorkerBillingPinUpdate(pin="12345678")
    for bad_pin in ("1234", "12345", "123456789", "12ab56"):
        with pytest.raises(ValidationError):
            WorkerBillingLoginRequest(worker_id=1, pin=bad_pin)



def test_offline_seller_proof_is_a_distinct_sync_only_token():
    with pytest.raises(HTTPException) as exc:
        _validated_access_user_id({
            "sub": "1",
            "role": "WORKER_BILLING_OFFLINE",
            "type": "worker_offline_attribution",
        })
    assert exc.value.status_code == 401

    resolver = getsource(resolve_offline_seller_proof)
    assert "WORKER_OFFLINE_PROOF_TYPE" in resolver
    assert "proof_hash = token_fingerprint(token)" in resolver
    assert "WorkerBillingSession.offline_attribution_hash == proof_hash" in resolver
    assert "WorkerBillingSession.offline_attribution_expires_at > now" in resolver
    assert "WorkerBillingSession.revoked_at.is_(None)" in resolver
    assert "WorkerOfflineAttributionProof.offline_attribution_hash == proof_hash" in resolver
    assert "WorkerIdentityArchive" in resolver
    assert "WORKER_OFFLINE_PROOF_ROLE" in resolver


def test_worker_login_issues_separate_offline_seller_proof():
    source = read_source("staff_sales.py")
    login = source.split('@router.post("/login")', 1)[1].split('@router.post("/offline-sync")', 1)[0]
    assert "offline_attribution_token" in login
    assert "WORKER_OFFLINE_PROOF_DAYS" in login
    assert "session.offline_attribution_hash = token_fingerprint(offline_proof)" in login
    assert "session.offline_attribution_expires_at = offline_expires_at" in login


def test_offline_sync_accepts_proof_and_calls_invoice_sync_only():
    route = getsource(worker_offline_invoice_sync)
    assert "resolve_offline_seller_proof(db, token, payload)" in route
    assert "return sync_offline_invoice(data, db=db, current_user=actor)" in route
    assert "from invoices_billing import InvoiceSyncCreate, sync_offline_invoice" in route


def test_invoice_attribution_marks_only_server_verified_workers():
    fields = getattr(InvoiceSyncCreate, "model_fields", None) or InvoiceSyncCreate.__fields__
    assert "sold_by_worker_id" not in fields
    manual = getsource(create_invoice)
    offline = getsource(sync_offline_invoice)
    resolver = getsource(_resolve_invoice_seller_identity)
    assert "_resolve_invoice_seller_identity(db, current_user, shop_id)" in manual
    assert "_resolve_invoice_seller_identity(db, current_user, shop_id)" in offline
    assert "seller_attribution_source=seller_source" in manual
    assert "seller_attribution_source=seller_source" in offline
    assert "sold_by_worker_id=seller_worker_id" in manual
    assert "sold_by_worker_id=seller_worker_id" in offline
    assert "sold_by_worker_id_snapshot=seller_worker_id" in manual
    assert "sold_by_worker_name_snapshot=seller_worker_name" in offline
    assert 'actor.get("worker_id")' in resolver
    assert "with_for_update()" in resolver
    assert "data.sold_by_worker_id" not in manual
    assert "data.sold_by_worker_id" not in offline


def test_legacy_seller_ids_are_not_ranked_as_authenticated_workers():
    source = read_source("staff_sales.py")
    leaderboard = source.split('@router.get("/leaderboard")', 1)[1].split('@router.get("/workers/{worker_id}/products")', 1)[0]
    assert 'Invoice.seller_attribution_source == "AUTHENTICATED_WORKER"' in leaderboard
    assert 'Worker.shopkeeper_id == shop_id' in leaderboard
    assert 'ranking_basis' in leaderboard
    legacy = read_source("new_feature_routers.py")
    old_route = legacy.split('@router.get("/reports/staff-leaderboard")', 1)[1].split('@router.get("/reports/daily")', 1)[0]
    assert 'Invoice.seller_attribution_source == "AUTHENTICATED_WORKER"' in old_route
    assert 'Invoice.seller_attribution_source.is_(None)' in old_route


def test_invoice_model_has_explicit_seller_attribution_provenance():
    from models import Invoice
    assert "seller_attribution_source" in Invoice.__table__.columns
    migration = read_source("alembic/versions/076_worker_billing_auth.py")
    assert "seller_attribution_source" in migration


def test_custom_cashier_token_is_not_a_general_api_access_token():
    with pytest.raises(HTTPException) as exc:
        _validated_access_user_id({
            "sub": "1",
            "role": "BILLING_WORKER",
            "type": WORKER_BILLING_TOKEN_TYPE,
        })
    assert exc.value.status_code == 401


def test_billing_actor_accepts_only_owner_or_registered_cashier_session():
    source = getsource(get_billing_actor)
    validator = getsource(resolve_billing_worker_token)
    assert "get_current_user_dict(credentials, db)" in source
    assert 'current_user.get("role") != "OWNER"' in source
    assert "WorkerBillingSession.token_hash == token_fingerprint(token)" in validator
    assert "WorkerBillingSession.revoked_at.is_(None)" in validator
    assert "WorkerBillingSession.expires_at > now" in validator
    assert "worker.billing_auth_version" in validator
    assert "Worker.shopkeeper_id == shop_id" in validator


def test_worker_public_payload_never_exposes_pin_or_salary():
    payload = _worker_public(type("WorkerStub", (), {
        "id": 1,
        "name": "Cashier",
        "position": "Staff",
        "status": "active",
        "billing_pin_hash": "do-not-return",
        "pin": "legacy-pin",
        "salary": 10000,
    })())
    assert set(payload) == {"id", "name", "position", "status"}
    assert "pin" not in payload
    assert "billing_pin_hash" not in payload
    assert "salary" not in payload


def test_owner_controls_set_reset_disable_and_revoke_worker_billing_sessions():
    assert _route_dependency(set_worker_billing_pin, "current_user") is not None
    assert _route_dependency(disable_worker_billing_pin, "current_user") is not None
    set_source = getsource(set_worker_billing_pin)
    disable_source = getsource(disable_worker_billing_pin)
    deactivate_source = getsource(deactivate_staff_sales_worker)
    assert "hash_password(data.pin)" in set_source
    assert "billing_auth_version" in set_source
    assert "WorkerBillingSession" in set_source
    assert "revoked_at" in set_source
    assert "billing_pin_hash = None" in disable_source
    assert "WorkerBillingSession" in disable_source
    assert 'worker.status = "inactive"' in deactivate_source
    assert "billing_pin_hash = None" in deactivate_source
    assert "WorkerBillingSession" in deactivate_source


def test_invoice_write_routes_accept_restricted_billing_actor():
    for function in (
        sync_offline_invoice,
        get_next_bill_number,
        create_invoice,
        create_verified_payment_intent,
        create_invoice_payment,
        update_invoice_payment,
    ):
        assert _route_dependency(function, "current_user").__name__ == "get_billing_actor"


def test_clients_cannot_submit_seller_identity():
    fields = getattr(InvoiceSyncCreate, "model_fields", None) or InvoiceSyncCreate.__fields__
    assert "sold_by_worker_id" not in fields
    manual = getsource(create_invoice)
    offline = getsource(sync_offline_invoice)
    assert "_resolve_invoice_seller_identity(db, current_user, shop_id)" in manual
    assert "_resolve_invoice_seller_identity(db, current_user, shop_id)" in offline
    assert "seller_source" in manual and "seller_worker_id" in manual
    assert "seller_source" in offline and "seller_worker_id" in offline
    assert "data.sold_by_worker_id" not in manual
    assert "data.sold_by_worker_id" not in offline


def test_staff_catalog_is_shop_scoped_and_does_not_disclose_cost_or_customer_email():
    source = read_source("staff_sales.py")
    product_route = source.split('@router.get("/catalog/products")', 1)[1].split('@router.get("/catalog/customers")', 1)[0]
    customer_route = source.split('@router.get("/catalog/customers")', 1)[1].split('@router.get("/leaderboard")', 1)[0]
    assert "Product.user_id == shop_id" in product_route
    assert "Product.is_active.is_(True)" in product_route
    assert "purchase_price" not in product_route
    assert "Customer.user_id == shop_id" in customer_route
    assert "Customer.is_active.is_(True)" in customer_route
    assert '"email":' not in customer_route


def test_leaderboard_is_owner_only_and_excludes_cancelled_or_draft_invoices():
    assert _route_dependency(get_staff_sales_leaderboard, "current_user") is not None
    source = getsource(get_staff_sales_leaderboard)
    assert "InvoiceStatus.CANCELLED" in source
    assert "InvoiceStatus.DRAFT" in source
    assert "recognized_invoice_filters()" in source
    assert "items_sold" in source
    assert "total_sales" in source


def test_worker_directory_management_is_owner_only():
    assert _route_dependency(owner_shop_id, "current_user") is not None
    for route in (create_worker, get_workers, update_worker, delete_worker):
        parameter = "user_id"
        assert _route_dependency(route, parameter).__name__ == "owner_shop_id"


def test_attendance_worker_delete_physically_removes_worker_and_preserves_history():
    attendance_source = read_source("attendance.py")
    delete = attendance_source.split('@router.delete("/workers/{worker_id}")', 1)[1].split("# ==================== PYDANTIC MODELS", 1)[0]
    service = getsource(hard_delete_worker)
    assert "hard_delete_worker(db, shop_id=user_id, worker_id=worker_id)" in delete
    assert "db.delete(worker)" in service
    assert "WorkerIdentityArchive" in service
    assert "Invoice.sold_by_worker_id_snapshot" in service
    assert "sales.sold_by_worker_id_snapshot" in service
    assert "Attendance.worker_id_snapshot" in service
    assert "LeaveRequest.worker_id_snapshot" in service
    assert "WorkerOfflineAttributionProof" in service
    assert "offline_attribution_expires_at > now" in service
    assert "WorkerBillingSession.worker_id == worker_id" in service


def test_worker_history_snapshot_columns_are_not_foreign_keys():
    assert not Invoice.__table__.c.sold_by_worker_id_snapshot.foreign_keys
    assert not Attendance.__table__.c.worker_id_snapshot.foreign_keys
    assert not LeaveRequest.__table__.c.worker_id_snapshot.foreign_keys
    assert not WorkerIdentityArchive.__table__.c.worker_id.foreign_keys
    assert not WorkerOfflineAttributionProof.__table__.c.worker_id.foreign_keys


def test_subscription_middleware_validates_cashier_session_before_mutations():
    source = read_source("app.py")
    assert "is_billing_worker_session" in source
    assert "resolve_billing_worker_token(db, token, payload)" in source
    assert "resolve_offline_seller_proof(db, token, payload)" in source
    assert "is_billing_worker_offline_session" in source
    assert "/api/staff-sales/logout" in source


def test_worker_billing_migration_is_forward_only_and_linked_to_current_head():
    migration = read_source("alembic/versions/076_worker_billing_auth.py")
    assert 'revision = "076_worker_billing_auth"' in migration
    assert 'down_revision = "075_merge_transaction_integrity_heads"' in migration
    for name in (
        "billing_pin_hash",
        "billing_auth_version",
        "billing_pin_failed_attempts",
        "billing_pin_locked_until",
        "worker_billing_sessions",
        "token_hash",
        "offline_attribution_hash",
        "offline_attribution_expires_at",
        "device_id",
        "revoked_at",
        "seller_attribution_source",
    ):
        assert name in migration
