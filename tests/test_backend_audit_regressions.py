"""Regression checks for production-backend audit fixes."""
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def read_source(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def function_block(source: str, start: str, end: str) -> str:
    start_at = source.index(start)
    end_at = source.index(end, start_at)
    return source[start_at:end_at]


def test_public_self_registration_cannot_mint_worker_or_customer_roles():
    source = read_source("auth_routes.py")
    register = function_block(source, 'def register(', '@router.post("/login")')
    assert "requested_role != ROLE_OWNER" in register
    assert "requested_legacy_role != ROLE_OWNER" in register
    assert "is_active=True" in register


def test_owner_password_reset_otp_lookup_locks_the_challenge_row():
    source = read_source("auth_routes.py")
    lookup = function_block(source, "def _find_db_otp(", "otp_cache = {}")
    assert ".with_for_update().first()" in lookup


def test_customer_password_reset_otp_has_account_level_throttle():
    source = read_source("online_store.py")
    request = function_block(
        source,
        'def request_customer_password_reset_otp(',
        '@router.post("/customer/verify-password-reset-otp")',
    )
    assert ".with_for_update().first()" in request
    assert "recent_otp_count >= 3" in request
    assert "timedelta(minutes=10)" in request


def test_coupon_usage_is_locked_and_released_for_cancelled_orders():
    source = read_source("online_store.py")
    authenticated = function_block(source, '@router.post("/order")', '@router.post("/guest-order")')
    guest = function_block(source, '@router.post("/guest-order")', '@router.get("/my-orders")')
    pricing = function_block(
        source,
        "def _compute_online_order_pricing(",
        '@router.post("/order")',
    )
    reverse = function_block(
        source,
        "def _release_online_order_coupon(",
        "# =====================\n# CUSTOMER AUTH SCHEMAS",
    )
    # Coupon redemption is centralized in the shared pricing helper, so both
    # checkout routes rely on the same row lock rather than duplicating queries.
    assert ".with_for_update().first()" in pricing
    assert "_compute_online_order_pricing(" in authenticated
    assert "_compute_online_order_pricing(" in guest
    assert "coupon.used_count = current_count - 1" in reverse
    assert "_release_online_order_coupon(db, order, shop_id)" in reverse


def test_unpaid_upi_reservations_expire_under_row_lock_and_restore_stock():
    source = read_source("production_boot.py")
    expiry = function_block(
        source,
        "def _expire_stale_unpaid_online_order_reservations(",
        "def _run_periodic_maintenance(",
    )
    assert 'ONLINE_ORDER_UPI_RESERVATION_MINUTES' in expiry
    assert 'OnlineOrder.payment_method == "UPI"' in expiry
    assert 'OnlineOrder.payment_status == "PENDING"' in expiry
    assert 'OnlineOrder.order_status.in_(["PENDING", "ACCEPTED"])' in expiry
    assert ".with_for_update(skip_locked=True)" in expiry
    assert "_reverse_online_order_financials(" in expiry
    assert 'order.order_status = "CANCELLED"' in expiry


def test_stock_movement_endpoint_is_idempotent_and_preserves_http_errors():
    source = read_source("inventory.py")
    schema = function_block(
        source,
        "class StockMovementCreate(",
        "class ProductBatchCreate(",
    )
    route = function_block(
        source,
        '@router.post("/stock-movement", response_model=dict)',
        '@router.get("/stock-movements/{product_id}")',
    )
    assert "idempotency_key: Optional[str]" in schema
    assert "StockMovement.idempotency_key == idempotency_key" in route
    assert "stock_movement.idempotency_key = idempotency_key" in route
    assert "except HTTPException:" in route
    assert "except IntegrityError:" in route


def test_product_stock_edits_are_ledgered_and_sku_restore_preserves_balance():
    source = read_source("inventory.py")
    create = function_block(
        source,
        '@router.post("/products", response_model=ProductResponse)',
        '@router.get("/products",',
    )
    update = function_block(
        source,
        '@router.put("/products/{product_id}", response_model=ProductResponse)',
        '@router.delete("/products/{product_id}")',
    )
    assert "INITIAL_STOCK" in create
    assert "current_stock = product.current_stock" not in create
    assert "stock_adjustment_idempotency_key" in update
    assert 'movement_type="ADJUSTMENT"' in update
    assert 'reason="PRODUCT_UPDATE"' in update
    assert ".with_for_update()" in update


def test_inventory_file_and_bulk_imports_write_initial_or_adjustment_movements():
    source = read_source("inventory.py")
    upload = function_block(
        source,
        "class InventoryUploadConfirmRequest(",
        "# ==================== BATCH OPERATIONS ====================",
    )
    bulk = function_block(
        source,
        '@router.post("/bulk-import/products")',
        '@router.post("/bulk-import/customers")',
    )
    assert "idempotency_key: Optional[str]" in upload
    assert "INVENTORY_FILE_IMPORT_INITIAL" in upload
    assert "INVENTORY_FILE_IMPORT" in upload
    assert "idempotency_key=movement_key" in upload
    assert "BULK_IMPORT_INITIAL_STOCK" in bulk
    assert "skipped_existing_count" in bulk
    assert "current_stock" not in bulk.split("existing = db.query(Product)", 1)[-1].split("if existing", 1)[0]


def test_payment_notification_rejects_blank_idempotency_and_reference():
    source = read_source("online_store.py")
    schema = function_block(
        source,
        "class PaymentNotificationMatch(",
        "class OrderRating(",
    )
    assert '@field_validator("payment_reference", "idempotency_key")' in schema
    assert "if not cleaned:" in schema


def test_upi_order_cannot_be_marked_delivered_before_payment_confirmation():
    source = read_source("online_store.py")
    action = source[source.index("def update_order_status("):]
    assert 'payment_method in {"UPI", "ONLINE"}' in action
    assert 'payment_status != "PAID"' in action
    assert "UPI payment must be confirmed before delivering" in action


def test_upi_reservation_index_migration_follows_cancellation_cleanup():
    migration = read_source(
        "alembic/versions/044_upi_reservation_expiry_index.py"
    )
    assert 'revision = "044_upi_reservation_expiry_index"' in migration
    assert 'down_revision = "043_retailmind_subscriptions"' in migration
    assert "ix_online_orders_upi_pending_reservation" in migration



def test_owner_context_routes_extract_numeric_shop_id():
    whatsapp = read_source("whatsapp_orders.py")
    gift_cards = read_source("gst_and_giftcards.py")
    assert 'shop_id = int(current_user["user_id"])' in whatsapp
    assert 'shop_id = int(current_user["user_id"])' in gift_cards
    assert "shop_id = current_user" not in whatsapp
    assert "shop_id = current_user" not in gift_cards


def test_legacy_refresh_lock_is_bounded_and_refresh_is_rate_limited():
    service = read_source("session_service.py")
    routes = read_source("session_routes.py")
    assert "with nullcontext():" in service
    assert ".with_for_update(of=RefreshToken)" in service
    assert "_token_refresh_locks" not in service
    refresh = function_block(
        routes,
        '@router.post("/refresh")',
        'class LogoutRequest',
    )
    assert "Depends(check_rate_limit)" in refresh
    assert "max_length=4096" in routes


def test_gift_card_redemption_is_locked_idempotent_and_decimal_based():
    source = read_source("gst_and_giftcards.py")
    redeem = function_block(
        source,
        '@router.post("/gift-cards/redeem"',
        '# =====================\n# GST EXPORT',
    )
    assert ".with_for_update().first()" in redeem
    assert "GiftCardRedemption" in redeem
    assert "idempotency_key" in redeem
    assert 'Decimal("0.01")' in redeem
    assert "float(gc.current_balance)" not in redeem


def test_gstr1_export_fails_closed_without_filing_grade_tax_details():
    source = read_source("gst_and_giftcards.py")
    assert "GST_EXPORT_DATA_INCOMPLETE" in source
    assert "recipient_gstin" in source
    assert "place_of_supply_state_code" in source
    assert '"27-Maharashtra"' not in source
    assert '"rt": 18.0' not in source


def test_storefront_product_route_rejects_invalid_shop_ids_instead_of_defaulting_to_one():
    source = read_source("online_store.py")
    route = function_block(
        source,
        'def browse_shop_products(',
        '# =====================\n# ORDER PLACEMENT',
    )
    assert 'raise HTTPException(status_code=422, detail="Invalid shop ID.")' in route
    assert "else 1" not in route


def test_customer_password_reset_revokes_old_access_token_versions():
    model = read_source("models.py")
    store = read_source("online_store.py")
    security_source = read_source("security.py")
    assert 'auth_version = Column(Integer, nullable=False, default=1, server_default="1")' in model
    assert "user.auth_version = int(user.auth_version or 1) + 1" in store
    assert 'payload.get("auth_version", 1)' in security_source
    assert "Customer session has been revoked" in security_source


def test_realtime_ticket_is_session_bound_and_worker_revalidates_sessions():
    realtime = read_source("realtime.py")
    assert 'payload["session_id"] = int(session_id)' in realtime
    assert 'payload["auth_version"] = int(auth_version)' in realtime
    assert "_active_realtime_principals" in realtime
    assert "_monitor_revoked_sessions" in realtime



def test_guest_customer_account_claim_requires_country_aware_verified_phone_match():
    source = read_source("online_store.py")
    register = function_block(
        source,
        'def register_customer(',
        '@router.post("/customer/login")',
    )
    assert ".with_for_update().first()" in register
    assert "_guest_phone_matches_verified(data.phone, decoded_phone)" in register
    assert "verified_digits.endswith(registration_digits)" not in register
    assert "existing_phone.auth_version = int(existing_phone.auth_version or 1) + 1" in register


def test_attendance_checkout_locks_the_attendance_row_before_updating_it():
    source = read_source("attendance.py")
    checkout = function_block(
        source,
        "def employee_check_out(",
        '@router.post("/sync-session")',
    )
    lookup = checkout.split("attendance = db.query(Attendance)", 1)[1].split("if not attendance", 1)[0]
    assert ".with_for_update().first()" in lookup


def test_purchase_order_receipt_replay_compares_exact_line_payload():
    source = read_source("purchase_orders.py")
    receipt = function_block(
        source,
        "def _receive_po_items(",
        '@router.post("/{po_id}/receive")',
    )
    assert "actual_receipt != expected_receipt" in receipt
    assert "Receipt idempotency key was reused with different line quantities or products." in receipt



def test_active_shift_attendance_mutations_lock_employee_and_shift_rows():
    source = read_source("production_boot.py")
    resolver = function_block(
        source,
        "def _resolve_employee(",
        "def _parse_attendance_datetime(",
    )
    check_in = function_block(
        source,
        "def shift_check_in(",
        "def shift_check_out(",
    )
    check_out = function_block(
        source,
        "def shift_check_out(",
        "def make_shift_attendance_endpoint(",
    )

    # Locking the owning row prevents NULL worker_id owner check-ins from
    # racing past PostgreSQL's ordinary UNIQUE NULL semantics.
    assert "def _resolve_employee(employee_id, current_user_id, db, *, lock: bool = False)" in resolver
    assert "worker_query = worker_query.with_for_update()" in resolver
    assert "user_query = user_query.with_for_update()" in resolver
    assert "_resolve_employee(" in check_in and "lock=True" in check_in
    assert "_resolve_employee(" in check_out and "lock=True" in check_out

    # The patched production routes, not just attendance.py's original route,
    # must lock the existing shift and avoid a second sync event after a lost update.
    assert "FOR UPDATE" in check_in
    assert "except IntegrityError as exc:" in check_in
    assert "FOR UPDATE" in check_out
    assert "RETURNING id" in check_out
    assert "if updated_id is None:" in check_out



def test_universal_transaction_enum_migration_repairs_legacy_postgres_type():
    migration = read_source(
        "alembic/versions/067_universal_transaction_enum_repair.py"
    )
    assert 'revision = "067_universal_transaction_enum_repair"' in migration
    assert 'down_revision = "066_online_order_idempotency_fingerprint"' in migration
    assert "CREATE TYPE universal_transaction_type AS ENUM" in migration
    assert "ALTER TABLE universal_transactions" in migration
    assert "USING upper(tx_type::text)::universal_transaction_type" in migration
    assert "invalid_values" in migration
    assert "universal_transactions.tx_type did not migrate" in migration



def test_legacy_enum_name_repair_migration_covers_all_mapped_drift():
    migration = read_source(
        "alembic/versions/068_legacy_postgres_enum_name_repair.py"
    )
    for table, column, type_name in (
        ("agent_escalations", "priority", "task_priority"),
        ("agent_escalations", "status", "task_status"),
        ("bank_reconciliations", "status", "bank_reconciliation_status"),
        ("customer_credit_scores", "score_badge", "score_badge"),
        ("online_orders", "order_status", "online_order_status"),
        ("purchase_orders", "status", "purchase_order_status"),
    ):
        assert f'("{table}", "{column}", "{type_name}"' in migration
    assert "def _repair_gift_card_status" in migration
    assert 'ADD COLUMN status gift_card_status' in migration
    assert "ALTER COLUMN status SET DEFAULT 'ACTIVE'" in migration
    assert "unsupported enum values" in migration
    assert "ALTER COLUMN" in migration



def test_legacy_enum_migration_adds_missing_gift_card_status_and_issue_time():
    source = read_source("alembic/versions/068_legacy_postgres_enum_name_repair.py")
    assert 'ALTER TABLE gift_cards ADD COLUMN issued_date TIMESTAMP' in source
    assert "ALTER COLUMN issued_date SET DEFAULT CURRENT_TIMESTAMP" in source
    assert "ALTER TABLE gift_cards ADD COLUMN status gift_card_status" in source
    assert "ALTER COLUMN status SET DEFAULT 'ACTIVE'" in source



def test_predeploy_schema_guard_checks_mapped_model_columns():
    source = read_source("predeploy_db.py")
    assert "Base.metadata.tables.items()" in source
    assert "model_table.columns.keys()" in source
    assert "missing model columns" in source



def test_leave_actions_are_locked_and_only_pending_requests_can_transition():
    source = read_source("attendance.py")
    approve = function_block(
        source,
        "def approve_leave(",
        "def reject_leave(",
    )
    reject = function_block(
        source,
        "def reject_leave(",
        "# ==================== ANALYTICS",
    )
    assert ".with_for_update().first()" in approve
    assert ".with_for_update().first()" in reject
    assert 'str(leave_status).upper() != "PENDING"' in approve
    assert 'str(leave_status).upper() != "PENDING"' in reject
    assert approve.index("if leave.employee_id != current_user_id") < approve.index('str(leave_status).upper() != "PENDING"')
    assert reject.index("if leave.employee_id != current_user_id") < reject.index('str(leave_status).upper() != "PENDING"')


def test_leave_request_rejects_invalid_date_and_leave_type_instead_of_coercing():
    source = read_source("attendance.py")
    request = function_block(
        source,
        "def request_leave(",
        '@router.get("/leave-requests")',
    )
    assert "from_date and to_date must use YYYY-MM-DD format" in request
    assert "leave_type must be VACATION, SICK, or PERSONAL" in request
    assert 'leave_type_map.get(leave_request.leave_type.lower())' in request


def test_daily_report_uses_ist_utc_window_for_stock_movement_dates():
    source = read_source("report_service.py")
    daily = function_block(
        source,
        "def generate_daily_report(",
        "def get_report(",
    )
    assert "start_utc = local_start.astimezone(timezone.utc)" in daily
    assert "end_utc = local_end.astimezone(timezone.utc)" in daily
    top_products = daily.split("# 3. Top product", 1)[1]
    # Top product now comes from invoice lines for the report date.
    assert "Invoice.invoice_date == report_date" in top_products
    assert "datetime.combine(report_date, datetime.min.time())," not in top_products


def test_batch_invoice_sync_rejects_changed_payment_state_on_invoice_replay():
    source = read_source("new_feature_routers.py")
    payment_facts = function_block(
        source,
        "def _invoice_payment_facts(",
        "def _invoice_matches_payload(",
    )
    apply = function_block(
        source,
        "def _apply_synced_invoice(",
        "def _sync_invoice_outcome(",
    )
    assert 'else "payment_conflict"' in apply
    assert "_invoice_payment_snapshot_matches(existing, payment_facts)" in apply
    assert "paid_amount < 0 or paid_amount > facts[\"total_amount\"]" in payment_facts
    assert "invoice_payment_state_mismatch_use_payment_write" in source



def test_attendance_analytics_merges_shift_and_legacy_attendance_sources():
    source = read_source("attendance.py")
    helper = function_block(
        source,
        "def _attendance_analytics_records(",
        "# ==================== ANALYTICS",
    )
    summary = function_block(
        source,
        "def get_attendance_summary(",
        "def get_employee_analytics(",
    )
    employee = source[source.index("def get_employee_analytics("):]
    assert 'inspect(bind).has_table("attendance_shifts")' in helper
    assert "FROM attendance_shifts" in helper
    assert "_session_breakdown(legacy)" in helper
    assert "_attendance_summary_from_sessions(sessions)" in helper
    assert 'legacy_status == "LEAVE"' in helper
    assert "_attendance_analytics_records(" in summary
    assert "_attendance_analytics_records(" in employee
    assert "include_all_workers=False" in employee
    assert "elif worker_id is None:" in helper
