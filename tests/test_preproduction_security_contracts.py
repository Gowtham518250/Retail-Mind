"""Regression contracts for the pre-production tenant isolation hardening."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def source(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def test_integrity_check_queries_only_current_shop():
    text = source("new_feature_routers.py")
    block = text.split('def verify_data_integrity', 1)[1].split('# ==========================================', 1)[0]
    assert "KhataBalance.shop_id == user_id" in block
    assert "Invoice.user_id == user_id" in block
    assert "KhataHistory.khata_id.in_(shop_khata_ids)" in block


def test_invoice_sync_is_tenant_scoped_and_replays_do_not_mutate_totals():
    text = source("new_feature_routers.py")
    normal = text.split('@router.post("/sync/invoices")', 1)[1].split('@router.post("/sync/khata-balances")', 1)[0]
    chunked = text.split('@router.post("/sync/invoices/chunked")', 1)[1].split('@router.post("/sync/', 1)[0]
    assert "Invoice.user_id == user_id" in normal
    assert "Invoice.user_id == user_id" in chunked
    assert "existing.total_amount =" not in normal + chunked
    assert "shop_id=shop_id" not in normal + chunked


def test_guest_claim_requires_verified_matching_phone():
    text = source("online_store.py")
    register = text.split('def register_customer', 1)[1].split('@router.post("/customer/login")', 1)[0]
    assert "if not data.firebase_id_token" in register
    assert "auth.verify_id_token(data.firebase_id_token)" in register
    assert "verified_digits.endswith(registration_digits)" in register


def test_customer_routes_recheck_active_database_account():
    text = source("online_store.py")
    assert "def get_active_store_customer(" in text
    assert text.count("Depends(get_active_store_customer)") >= 5
    assert "OnlineCustomerAuth.is_active == True" in text


def test_order_pii_tracking_denies_unmapped_roles_and_requires_hmac():
    text = source("online_store.py")
    track = text.split('def track_order', 1)[1].split('@router.get("/order/{order_id}/guest-track")', 1)[0]
    guest = text.split('def guest_track_order', 1)[1].split('@router.post("/order/{order_id}/rating")', 1)[0]
    assert "raise HTTPException(status_code=403" in track
    assert "X-Guest-Tracking-Token" in text
    assert "_tracking_token(order_id, phone)" in guest
    assert "hmac.compare_digest" in guest


def test_production_entrypoints_install_hardening_middleware():
    assert "install_production_hardening(api)" in source("production_boot.py")
    assert "install_production_hardening(app)" in source("production_app.py")


def test_telemetry_has_rate_and_payload_limits():
    text = source("logs_routes.py")
    assert "Depends(check_rate_limit)" in text
    assert "max_length=50" in text
    assert "total_bytes > 64 * 1024" in text
    assert "async for chunk in request.stream()" in text
    assert "max_body_bytes = 64 * 1024" in text


def test_ai_owner_context_extracts_integer_shop_id():
    text = source("ai_endpoints.py")
    assert text.count('current_user["user_id"]') == 2


def test_generic_operation_write_path_is_not_exposed_until_implemented():
    text = source("operations_routes.py")
    assert text.count("status_code=501") == 2
    assert "WHERE operation_id = :op_id AND user_id = :user_id" in text
    assert "hashlib.sha256(f\"{int(user_id)}:{operation_id}\"" in text
