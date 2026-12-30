from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi import FastAPI, Request, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, Response
import os
import time
import logging
import threading
from datetime import datetime, timezone
from urllib.parse import urlencode
from performance_middleware import setup_performance_middleware

# ========================
# LOGGING SETUP
# ========================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
logger = logging.getLogger("ai_shop_pro")


def build_shop_frontend_redirect_url(request: Request, shop_id: str) -> str:
    """Build a safe shop deep link, using the current host unless a UI URL is set."""
    shop_key = str(shop_id or "").strip()
    if not shop_key or len(shop_key) > 64:
        raise ValueError("A valid shop identifier is required.")

    configured_frontend = (
        os.getenv("NEXTJS_FRONTEND_URL")
        or os.getenv("FRONTEND_URL")
        or os.getenv("PUBLIC_BASE_URL")
        or ""
    ).strip()
    query = urlencode({"shop_id": shop_key})
    if not configured_frontend:
        # A relative URL deliberately keeps the current request host, which
        # is important when the same app is served behind different domains.
        return f"/?{query}"

    base = configured_frontend.rstrip("/")
    if "://" not in base:
        scheme = getattr(getattr(request, "url", None), "scheme", "https") or "https"
        base = f"{scheme}://{base}"
    return f"{base}/?{query}"

# ========================
# FIREBASE ADMIN SETUP
# ========================
import firebase_admin
from firebase_admin import credentials
firebase_initialized = False
try:
    if not firebase_admin._apps:
        # 1. Try reading from Environment Variable (Render / Prod)
        firebase_env_json = os.environ.get("FIREBASE_CREDENTIALS_JSON")
        if firebase_env_json:
            import json
            cred_dict = json.loads(firebase_env_json)
            cred = credentials.Certificate(cred_dict)
            firebase_admin.initialize_app(cred)
            firebase_initialized = True
            logger.info("Firebase Admin SDK initialized successfully from ENV VAR.")
        # 2. Fallback to local file (Local Testing or Render Secret File)
        elif os.path.exists("firebase-adminsdk.json"):
            cred = credentials.Certificate("firebase-adminsdk.json")
            firebase_admin.initialize_app(cred)
            firebase_initialized = True
            logger.info("Firebase Admin SDK initialized successfully from file.")
        else:
            logger.warning("No Firebase credentials found! Phone authentication and push notifications will not work.")
    else:
        firebase_initialized = True
        logger.info("Firebase Admin SDK already initialized.")
except Exception as e:
    logger.error(f"Failed to initialize Firebase Admin SDK: {e}")
    firebase_initialized = False

# ========================
# IMPORT ALL ROUTERS
# ========================
# Core Auth & Session
from auth_routes import router as authentication_router
from subscription_billing import router as subscription_billing_router
from subscription_entitlements import router as subscription_entitlements_router
from subscription_quota_middleware import SubscriptionAIQuotaMiddleware
from auth_hardening_service import router as auth_hardening_router
from session_routes import router as session_router
from logs_routes import router as logs_router

# Core ERP
from inventory import router as inventory_router, get_products as inventory_get_products, ProductResponse
from inventory_sync_service import router as inventory_sync_router
from inventory_reconciliation_service import router as inventory_reconcile_router
from sales_restore_service import router as sales_restore_router
from attendance import router as attendance_router
from invoices_billing import router as invoices_router
from staff_sales import (
    router as staff_sales_router,
    resolve_billing_worker_token,
    resolve_offline_seller_proof,
)
from legacy_bill_routes import router as legacy_bill_router
from customers import router as customers_router, get_customers as customers_get_customers, CustomerResponse
from shop_management import router as shop_management_router

# New Enterprise Modules
from shop_settings import router as shop_settings_router
from khata_ledger import router as khata_router
from khata_router import router as new_khata_engine_router
from purchase_orders import router as purchase_orders_router
from online_store import router as online_store_router
from customer_ai_shopping import router as customer_ai_router
from growth_suite import router as growth_router, customer_router as customer_growth_router
from whatsapp_orders import router as whatsapp_orders_router
from retail_intelligence import router as intelligence_router
from gst_and_giftcards import router as gst_and_giftcards_router

# Legacy extended features (non-chatbot)
from new_feature_routers import router as new_features_router
from debug_routes import router as debug_router
from query_retrival import app as query_router

# Advanced system features
from caching_system import router as caching_router
from batch_operations import router as batch_operations_router
from security_hardening import router as security_hardening_router
from observability_service import router as observability_router
from operations_routes import router as operations_router
from realtime import router as realtime_router
from durable_sync import router as durable_sync_router
from notification_routes import router as notification_router
from health_routes import router as health_router
from agentic.routes import router as agent_router

# DB initialization
from db import engine, get_db
from models import Base
from sqlalchemy.orm import Session
from models import ShopProfile, Product

# ========================
# APP CREATION
# ========================
_API_DOCS_ENABLED = os.getenv("ENABLE_API_DOCS", "false").strip().lower() == "true"

api = FastAPI(
    title="AI Shop Pro Enterprise Backend",
    description=(
        "🏪 Complete retail ERP backend for AI Shop Pro.\n\n"
        "Modules: Auth (RBAC), Inventory, Invoices, Khata Ledger, "
        "Purchase Orders, Bank Reconciliation, Online Store, "
        "Worker Management, Expense Tracker, Enterprise P&L, Retail Intelligence."
    ),
    version="3.0.0",
    docs_url="/docs" if _API_DOCS_ENABLED else None,
    redoc_url="/redoc" if _API_DOCS_ENABLED else None,
    openapi_url="/openapi.json" if _API_DOCS_ENABLED else None,
)

def _subscription_guard_shop_id(payload: dict, db=None, token: str | None = None) -> int | None:
    """Resolve the subscription tenant for owner, legacy worker and cashier tokens."""
    if payload.get("type") == "billing_worker_access":
        if db is None or not token:
            raise HTTPException(status_code=401, detail="Worker billing session cannot be verified.")
        actor = resolve_billing_worker_token(db, token, payload)
        return int(actor["shop_id"])
    if payload.get("type") == "worker_offline_attribution":
        if db is None or not token:
            raise HTTPException(status_code=401, detail="Offline seller proof cannot be verified.")
        actor = resolve_offline_seller_proof(db, token, payload)
        return int(actor["shop_id"])
    if payload.get("type") not in (None, "access"):
        return None
    role = str(payload.get("role") or "").strip().upper()
    if role not in {"OWNER", "WORKER"}:
        return None
    try:
        principal_id = int(payload.get("sub"))
    except (TypeError, ValueError):
        return 0
    if principal_id <= 0:
        return 0

    if role == "OWNER":
        return principal_id
    if db is None:
        raise HTTPException(
            status_code=503,
            detail="Worker shop membership could not be verified.",
        )

    from security import resolve_worker_shop_id
    return resolve_worker_shop_id(db, principal_id)


@api.exception_handler(RequestValidationError)
async def _log_validation_error(request, exc):
    fields = [(".".join(str(p) for p in e["loc"]), e["type"]) for e in exc.errors()[:10]]
    logging.getLogger(__name__).warning("422 %s %s fields=%s", request.method, request.url.path, fields)
    return await request_validation_exception_handler(request, exc)


# Writes still permitted after the trial or subscription ends: sales and khata.
_EXPIRED_ALLOWED_POSTS = {
    # sales
    "/api/invoices/sync",
    "/api/sync/invoices",
    "/api/sync/invoices/chunked",
    # khata
    "/khata/credit",
    "/khata/repayment",
    "/api/khata/record-payment",
    "/api/khata/update-deadline",
    "/api/khata/update",
    "/api/sync/khata-balances",
    "/api/customers",
    # sign-in and read-only recovery
    "/auth/verify-worker-pin",  # workers must be able to sign in and sell
    "/auth/fcm-token",
    "/askquery/translate-batch",  # local screen-text translation
    "/api/session/logout",
    "/api/session/refresh",
    "/api/sales-restore/restore-all",
    "/api/inventory-sync/reconcile",
}


def _allowed_when_expired(method: str, path: str) -> bool:
    if method == "DELETE" and path.rstrip("/") == "/api/auth/account":
        return True  # expired shops retain the right to delete their account
    return method == "POST" and path.rstrip("/") in _EXPIRED_ALLOWED_POSTS


# Enforce online-order plan features and read-only account state on expired trials.
# GET requests and export endpoints remain available after expiry.
@api.middleware("http")
async def subscription_feature_enforcement(request: Request, call_next):
    path = request.url.path
    method = request.method.upper()
    mutation_methods = {"POST", "PUT", "PATCH", "DELETE"}
    online_order_prefixes = ("/store/owner/orders", "/store/owner/reviews")
    online_order_mutation = method in mutation_methods and path.startswith(online_order_prefixes)
    exempt_write_prefixes = ("/auth/", "/api/billing/", "/api/observability/log", "/store/customer/", "/api/staff-sales/logout")
    is_export = "export" in path.lower()
    expired_write_check = (
        method in mutation_methods
        and not path.startswith(exempt_write_prefixes)
        and not is_export
    )
    if not online_order_mutation and not expired_write_check:
        return await call_next(request)

    authorization = request.headers.get("Authorization", "")
    if not authorization.lower().startswith("bearer "):
        if online_order_mutation:
            return JSONResponse(status_code=401, content={"detail": "Authentication required."})
        return await call_next(request)

    try:
        from security import decode_token
        from subscription_entitlements import get_shop_entitlements, require_shop_feature
        bearer_token = authorization.split(" ", 1)[1].strip()
        payload = decode_token(bearer_token)
        payload_role = str(payload.get("role") or "").strip().upper()
        is_standard_shop_session = (
            payload.get("type") in (None, "access")
            and payload_role in {"OWNER", "WORKER"}
        )
        is_billing_worker_session = (
            payload.get("type") == "billing_worker_access"
            and payload_role == "BILLING_WORKER"
        )
        is_billing_worker_offline_session = (
            payload.get("type") == "worker_offline_attribution"
            and payload_role == "WORKER_BILLING_OFFLINE"
        )
        if not (
            is_standard_shop_session
            or is_billing_worker_session
            or is_billing_worker_offline_session
        ):
            return await call_next(request)

        def _verify_entitlement():
            db_generator = get_db()
            db = next(db_generator)
            try:
                # Resolve WORKER -> owning shop before looking up plan/trial state.
                resolved_shop_id = _subscription_guard_shop_id(payload, db, bearer_token)
                if resolved_shop_id is None:
                    return None
                if resolved_shop_id <= 0:
                    raise HTTPException(status_code=401, detail="Invalid access token.")

                entitlement = get_shop_entitlements(db, resolved_shop_id)
                if (expired_write_check and entitlement["status"] in {"EXPIRED", "PAYMENT_PENDING"}
                        and not _allowed_when_expired(method, path)):
                    raise HTTPException(status_code=403, detail={
                        "code": "SUBSCRIPTION_REQUIRED",
                        "status": entitlement["status"],
                        "read_only": True,
                        "message": (
                            "Your free trial or payment verification has ended. "
                            "Your business records remain available in read-only mode. "
                            "Choose a subscription to resume changes."
                        ),
                        "upgrade_path": "/subscriptions",
                    })
                if online_order_mutation:
                    require_shop_feature(db, resolved_shop_id, "online_orders")
                return resolved_shop_id
            finally:
                try:
                    db_generator.close()
                except Exception:
                    logger.exception("Could not close subscription entitlement DB session")

        shop_id = await run_in_threadpool(_verify_entitlement)
        if shop_id is None:
            return await call_next(request)
    except HTTPException as exc:
        if exc.status_code == 403:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            logger.warning(
                "SUBSCRIPTION_FEATURE_DENIED path=%s shop_id=%s feature=%s current_plan=%s code=%s",
                path,
                locals().get("shop_id", "unknown"),
                detail.get("feature", "online_orders"),
                detail.get("current_plan", "unknown"),
                detail.get("code", "OWNER_ACCESS_REQUIRED"),
            )
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    except Exception:
        logger.exception("Subscription entitlement enforcement failed")
        return JSONResponse(status_code=503, content={"detail": "Subscription access could not be verified."})
    return await call_next(request)


# Server-authoritative quota enforcement for text and direct voice AI requests.
api.add_middleware(SubscriptionAIQuotaMiddleware)

# ========================
# ATTENDANCE AUTO-CHECKOUT LIFECYCLE
# Start reconciliation for every supported ASGI launch command (including
# `uvicorn app:api`), not only when production_boot.py is executed directly.
# ========================
@api.on_event("startup")
def _start_attendance_auto_checkout_on_startup():
    try:
        from production_boot import (
            _ensure_shift_table,
            _ensure_workers_table_schema,
            _start_attendance_auto_checkout,
        )
        if os.getenv("RETAIL_MIND_BOOTSTRAP_COMPLETE", "").strip() != "1":
            # Also repair worker schema when Render launches app:api directly
            # instead of the recommended production_boot.py entrypoint.
            _ensure_workers_table_schema()
            _ensure_shift_table()
        _start_attendance_auto_checkout()
        logger.info("Attendance auto-checkout scheduler initialized")
    except Exception:
        logger.exception("Attendance auto-checkout scheduler failed to initialize")

# ========================
# GROW MY SHOP AUTOMATION WORKER
# ========================
_growth_marketing_worker_started = False


@api.on_event("startup")
def _start_growth_marketing_automation_worker():
    """Run the idempotent campaign-draft queue on one Postgres replica at a time."""
    global _growth_marketing_worker_started
    if _growth_marketing_worker_started:
        return
    if os.getenv("GROWTH_MARKETING_AUTOMATION_WORKER_ENABLED", "1").strip().lower() in {"0", "false", "no", "off"}:
        logger.info("Grow My Shop automation worker disabled by configuration")
        return
    if os.getenv("PYTEST_CURRENT_TEST") or os.getenv("TESTING", "").strip() == "1":
        return

    stop_event = threading.Event()

    def _worker_loop():
        while not stop_event.is_set():
            def _process_batch():
                from db import sessionLocal
                from growth_marketing_automation import process_pending_marketing_triggers

                session = sessionLocal()
                try:
                    outcome = process_pending_marketing_triggers(session, limit=50)
                    if outcome.get("processed") or outcome.get("weekly_triggers_queued"):
                        logger.info("Grow My Shop automation batch: %s", outcome)
                except Exception:
                    session.rollback()
                    logger.exception("Grow My Shop automation batch failed")
                finally:
                    session.close()

            try:
                from distributed_job_lock import run_with_advisory_lock
                run_with_advisory_lock(
                    _process_batch,
                    lock_id=7412061106,
                )
            except Exception:
                logger.exception("Could not run Grow My Shop automation batch")
            stop_event.wait(60)

    worker = threading.Thread(
        target=_worker_loop,
        name="growth-marketing-automation",
        daemon=True,
    )
    worker.start()
    _growth_marketing_worker_started = True
    logger.info("Grow My Shop automatic draft worker initialized")


# ========================
# LEGACY SCHEMA REPAIR (DEVELOPMENT / DIRECT ASGI ONLY)
# ========================
# Production uses production_boot.py, which runs versioned Alembic migrations
# first. Do not issue dozens of DDL statements on every API module import.
if os.getenv("RETAIL_MIND_BOOTSTRAP_COMPLETE", "").strip() != "1":
    # ========================
    # DB INIT ON STARTUP
    # ========================
    try:
        Base.metadata.create_all(bind=engine)
        logger.info("Database connected successfully! All database tables initialized.")
    except Exception as e:
        logger.warning(f"⚠️ Database initialization deferred: {e}")

    # ========================
    # SAFE COLUMN MIGRATIONS
    # Run ALTER TABLE for any columns added after initial DB creation.
    # Uses IF NOT EXISTS — safe to run on every startup, never crashes.
    # ========================
    try:
        from sqlalchemy import text
        from db import sessionLocal
        _db = sessionLocal()
        safe_migrations = [
            # user_details table — new columns added after initial deploy
            "ALTER TABLE user_details ADD COLUMN IF NOT EXISTS fcm_token VARCHAR(255)",
            "ALTER TABLE user_details ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE",
            # invoices table — due_date made nullable
            "ALTER TABLE invoices ALTER COLUMN due_date DROP NOT NULL",
            # invoice offline_id index
            "CREATE INDEX IF NOT EXISTS ix_invoices_offline_id ON invoices(offline_id)",
            # products — purchase_price added later
            "ALTER TABLE products ADD COLUMN IF NOT EXISTS purchase_price NUMERIC(10,2) DEFAULT 0",
            # Product imagery — repair legacy production databases even when the Render service does not run Alembic.
            "ALTER TABLE products ADD COLUMN IF NOT EXISTS image_url TEXT",
            # customers — state/postal_code added later
            "ALTER TABLE customers ADD COLUMN IF NOT EXISTS state VARCHAR(50)",
            "ALTER TABLE customers ADD COLUMN IF NOT EXISTS postal_code VARCHAR(20)",
            # shop_profiles — ensure table schema matches current model
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS shop_tagline VARCHAR(500)",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS shop_description TEXT",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS shop_type VARCHAR(100) DEFAULT 'General'",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS phone VARCHAR(20)",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS email VARCHAR(100)",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS website VARCHAR(200)",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS gst_number VARCHAR(50)",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS logo_url VARCHAR(500)",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS logo_base64 TEXT",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS logo_content_type VARCHAR(100)",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS latitude FLOAT",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS longitude FLOAT",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS address TEXT",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS address_line1 VARCHAR(200)",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS address_line2 VARCHAR(200)",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS location VARCHAR(300)",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS city VARCHAR(100)",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS state VARCHAR(100)",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS postal_code VARCHAR(10)",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS upi_id VARCHAR(100)",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS upi_ids TEXT",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS shop_categories TEXT",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS is_online_store_enabled BOOLEAN DEFAULT FALSE",
            # Marketplace ratings — added after older production databases were initialized.
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS rating_score FLOAT NOT NULL DEFAULT 0",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS rating_count INTEGER NOT NULL DEFAULT 0",
            # Online-only store configuration — source of truth for owner/customer flows.
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS online_setup_fee NUMERIC(10,2) NOT NULL DEFAULT 0",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS online_min_order NUMERIC(10,2) NOT NULL DEFAULT 0",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS online_delivery_fee NUMERIC(10,2) NOT NULL DEFAULT 0",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS online_offer_delivery BOOLEAN NOT NULL DEFAULT TRUE",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS online_offer_pickup BOOLEAN NOT NULL DEFAULT TRUE",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS online_accept_cod BOOLEAN NOT NULL DEFAULT TRUE",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS online_accept_online BOOLEAN NOT NULL DEFAULT FALSE",

            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS pan_number VARCHAR(50)",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS registration_number VARCHAR(100)",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS contact_person_name VARCHAR(100)",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS contact_person_phone VARCHAR(20)",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS contact_person_email VARCHAR(100)",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS color_primary VARCHAR(20)",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS color_secondary VARCHAR(20)",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS logo_file_path VARCHAR(500)",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS logo_version INTEGER DEFAULT 0",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS created_at TIMESTAMP",
            "ALTER TABLE shop_profiles ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP",
            "UPDATE shop_profiles SET is_active = TRUE WHERE is_active IS NULL",
            # online_customers — extra fields for delivery
            "ALTER TABLE online_customers ADD COLUMN IF NOT EXISTS phone VARCHAR(20)",
            "ALTER TABLE online_customers ADD COLUMN IF NOT EXISTS city VARCHAR(100)",
            "ALTER TABLE online_customers ADD COLUMN IF NOT EXISTS address TEXT",
            # online_orders — payment tracking must exist before customer-order queries run.
            # Safe defaults keep legacy orders unpaid; notification-confirmed UPI is never assumed paid.
            "ALTER TABLE online_orders ADD COLUMN IF NOT EXISTS payment_method VARCHAR(20) NOT NULL DEFAULT 'COD'",
            "ALTER TABLE online_orders ADD COLUMN IF NOT EXISTS payment_status VARCHAR(24) NOT NULL DEFAULT 'COD_DUE'",
            "ALTER TABLE online_orders ADD COLUMN IF NOT EXISTS payment_reference VARCHAR(128)",
            "ALTER TABLE online_orders ADD COLUMN IF NOT EXISTS payment_confirmation_source VARCHAR(50)",
            "ALTER TABLE online_orders ADD COLUMN IF NOT EXISTS payment_detection_key VARCHAR(128)",
            "ALTER TABLE online_orders ADD COLUMN IF NOT EXISTS payment_confirmed_at TIMESTAMP",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_online_order_shop_payment_key ON online_orders(shop_id, payment_detection_key)",
            # online_orders — idempotent checkout retries
            "ALTER TABLE online_orders ADD COLUMN IF NOT EXISTS idempotency_key VARCHAR(128)",
            "CREATE INDEX IF NOT EXISTS ix_online_orders_idempotency_key ON online_orders(idempotency_key)",
            "ALTER TABLE online_orders ADD COLUMN IF NOT EXISTS online_setup_fee NUMERIC(10,2) NOT NULL DEFAULT 0",
            "ALTER TABLE online_orders ADD COLUMN IF NOT EXISTS branch_id INTEGER",
            "ALTER TABLE online_orders ADD COLUMN IF NOT EXISTS coupon_code VARCHAR(50)",
            "ALTER TABLE online_orders ADD COLUMN IF NOT EXISTS discount_amount NUMERIC(12,2) NOT NULL DEFAULT 0",
            "ALTER TABLE products ADD COLUMN IF NOT EXISTS branch_id INTEGER",
            "ALTER TABLE invoices ADD COLUMN IF NOT EXISTS branch_id INTEGER",
            "ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS branch_id INTEGER",
            "ALTER TABLE shop_expenses ADD COLUMN IF NOT EXISTS branch_id INTEGER",
        ]
        for migration_sql in safe_migrations:
            try:
                _db.execute(text(migration_sql))
                _db.commit()
            except Exception as col_err:
                _db.rollback()
                logger.warning(f"Migration skipped (non-critical): {col_err}")
        _db.close()
        logger.info("✅ Safe column migrations applied successfully.")
    except Exception as migration_err:
        logger.error(f"❌ Migration block failed: {migration_err}")


else:
    logger.info("Alembic bootstrap completed; skipping import-time schema DDL")

# ========================
# SECURITY MIDDLEWARE
# ========================

from host_validation import (
    build_allowed_hosts,
    build_allowed_origins,
    filter_preview_amplify_origins,
)

# Render can assign a new onrender.com hostname when a service is recreated.
# Keep explicit ALLOWED_HOSTS restrictions, but always add Render's authoritative
# RENDER_EXTERNAL_HOSTNAME (or hostname parsed from RENDER_EXTERNAL_URL). This
# prevents TrustedHostMiddleware from rejecting the service's own URL with 400.
ALLOWED_HOSTS = build_allowed_hosts(os.environ)
# The customer storefront at retail-mind-1.onrender.com creates online orders,
# so allow this exact HTTPS origin even when ALLOWED_ORIGINS is also configured.
# Keep any deployment-specific origins from the environment.
_EXTRA_ALLOWED_ORIGINS = ",".join(
    value
    for value in (
        filter_preview_amplify_origins(os.getenv("ALLOWED_ORIGINS", "")),
        "https://retail-mind-1-8fpk.onrender.com",
        "https://final-production-nwkl.onrender.com",
        "https://retail-mind-2gwn.onrender.com",
        "https://retail-mind-vkbp.onrender.com",
        "https://retail-mind-flutter-web.workers.dev",
        "https://final-production.amplify.app",
    )
    if value
)
ALLOWED_ORIGINS = build_allowed_origins(
    ALLOWED_HOSTS,
    _EXTRA_ALLOWED_ORIGINS,
)

# 1. CORS — Restrict to known origins only (no wildcard *)
_MANAGED_PROXY_ENV = any(
    bool(os.getenv(var, "").strip())
    for var in ("RENDER", "RENDER_SERVICE_ID", "FLY_APP_NAME", "RAILWAY_ENVIRONMENT")
)
_IS_PRODUCTION = (
    os.getenv("ENVIRONMENT", os.getenv("ENV", "")).strip().lower() in {"prod", "production"}
    or _MANAGED_PROXY_ENV
)
_TRUST_PROXY_HEADERS = (
    os.getenv("TRUST_PROXY_HEADERS", "false").strip().lower() in {"1", "true", "yes", "on"}
    or _MANAGED_PROXY_ENV
)
_ALLOW_LOCALHOST_CORS = (
    not _IS_PRODUCTION
    or os.getenv("ALLOW_LOCALHOST_CORS", "false").strip().lower() in {"1", "true", "yes", "on"}
)

api.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    # Allow arbitrary localhost ports in local development (e.g. `flutter run -d chrome`),
    # but disable the localhost regex in production unless explicitly opted in.
    allow_origin_regex=(
        r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$"
        if _ALLOW_LOCALHOST_CORS
        else None
    ),
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=[
        "Authorization",
        "Content-Type",
        "Accept",
        "Accept-Language",
        "Content-Language",
        "X-Device-ID",
        "X-Guest-Tracking-Token",
        "Idempotency-Key",
        "X-Idempotency-Key",
        "X-Admin-API-Key",
    ],
)

# 2. Trusted Host — prevent Host header injection attacks
class _HealthExemptTrustedHostMiddleware(TrustedHostMiddleware):
    """Validate hosts while allowing only the static load-balancer liveness probe."""

    _EXEMPT_PATHS = frozenset({"/health/live"})

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path") in self._EXEMPT_PATHS:
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


api.add_middleware(_HealthExemptTrustedHostMiddleware, allowed_hosts=ALLOWED_HOSTS)

# 2b. Security response headers — these were previously only exposed via an
# informational GET endpoint (/security-headers) and never actually attached
# to real responses. Attach them for real here.
@api.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    forwarded_proto = ""
    client_host = request.client.host if request.client else ""
    is_private_proxy = False
    if client_host:
        try:
            import ipaddress
            ip_obj = ipaddress.ip_address(client_host)
            is_private_proxy = ip_obj.is_private or ip_obj.is_loopback
        except ValueError:
            is_private_proxy = False
    if _TRUST_PROXY_HEADERS or is_private_proxy:
        forwarded_proto = (
            (request.headers.get("x-forwarded-proto") or "")
            .split(",")[0]
            .strip()
            .lower()
        )
    if request.url.scheme == "https" or forwarded_proto == "https":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response

# 3. Request Logging & Timing Middleware
@api.middleware("http")
async def log_requests(request: Request, call_next):
    start = time.time()
    response = await call_next(request)
    duration_ms = round((time.time() - start) * 1000, 2)

    # Mask sensitive paths in logs

    path = request.url.path
    from rate_limiter import get_client_ip
    client_ip = get_client_ip(request)
    logger.info(f"{request.method} {path} -> {response.status_code} [{duration_ms}ms] from {client_ip}")
    response.headers["X-Response-Time"] = f"{duration_ms}ms"
    return response

# 4. Ask Query structured errors: same `detail` string as before plus a
# machine-readable `code`, `retryable` and (for real rate limits) Retry-After.
from ask_query_errors import AskQueryError as _AskQueryError


@api.exception_handler(_AskQueryError)
async def ask_query_error_handler(request: Request, exc: _AskQueryError):
    return JSONResponse(
        status_code=exc.status_code,
        content=exc.to_body(),
        headers=exc.headers,
    )


# 5. Global Exception Handler — never leak stack traces to clients
@api.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    # TODO: Integrate sentry_sdk.capture_exception(exc) here
    logger.error(f"CRITICAL: Unhandled exception on {request.url.path}: {exc}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={
            # `detail` + `code` added so clients that read `detail` (every other
            # route) show this message instead of a generic fallback. The legacy
            # `error`, `path` and `incident_id` keys are unchanged.
            "detail": "Internal server error. Our team has been notified.",
            "code": "INTERNAL_ERROR",
            "retryable": True,
            "error": "Internal server error. Our team has been notified.",
            "path": request.url.path,
            "incident_id": str(time.time())  # Provide a trace ID for support
        }
    )


# ========================
# REGISTER ALL ROUTERS
# ========================

# Auth
api.include_router(authentication_router, prefix="/auth", tags=["Authentication"])
api.include_router(subscription_billing_router, tags=["Subscription Billing"])
api.include_router(subscription_entitlements_router, tags=["Subscription Entitlements"])
api.include_router(auth_hardening_router, tags=["Authentication Hardened"])
from account_deletion import router as account_deletion_router
api.include_router(account_deletion_router, tags=["Account"])
api.include_router(session_router, tags=["Session Management"])
api.include_router(logs_router, tags=["Client Logging"])

# Core ERP
api.include_router(inventory_router, tags=["Inventory Management"])
api.include_router(inventory_sync_router, tags=["Inventory Sync Service"])
api.include_router(inventory_reconcile_router, tags=["Inventory Reconciliation"])
api.include_router(sales_restore_router, tags=["Sales Restoration"])
api.include_router(attendance_router, tags=["Attendance Management"])
api.include_router(invoices_router, tags=["Invoices & Billing"])
api.include_router(staff_sales_router, tags=["Staff Sales & Worker Billing"])
# Legacy temporary QR-bill URLs return 410 instead of reviving in-memory storage.
api.include_router(legacy_bill_router, prefix="/bill", tags=["Retired Bill API"])
api.include_router(customers_router, tags=["Customer Management"])

# Compatibility aliases for older Flutter clients. Keep the canonical routes
# above; these direct registrations guarantee the legacy paths are mounted.
api.add_api_route(
    "/api/inventory/products",
    inventory_get_products,
    methods=["GET"],
    response_model=list[ProductResponse],
)
api.add_api_route(
    "/api/products",
    inventory_get_products,
    methods=["GET"],
    response_model=list[ProductResponse],
    include_in_schema=False,
)
api.add_api_route(
    "/api/customers",
    customers_get_customers,
    methods=["GET"],
    response_model=list[CustomerResponse],
    include_in_schema=False,
)
api.add_api_route(
    "/api/customers/",
    customers_get_customers,
    methods=["GET"],
    response_model=list[CustomerResponse],
    include_in_schema=False,
)

api.include_router(shop_management_router, tags=["Shop Management"])

# Enterprise Modules
api.include_router(shop_settings_router)          # /shop/*
api.include_router(khata_router)                  # /khata/*
api.include_router(new_khata_engine_router)          # /api/khata/*
api.include_router(purchase_orders_router)        # /purchase-orders/*
api.include_router(online_store_router)           # /store/*
api.include_router(customer_ai_router)              # /store/customer-ai
api.include_router(growth_router)                   # /growth/*
api.include_router(customer_growth_router)           # /store/customer growth
api.include_router(whatsapp_orders_router)
api.include_router(intelligence_router)           # /expenses, /workers, /bank-recon, /enterprise/*, /retail/*
api.include_router(gst_and_giftcards_router)      # /gift-cards, /gst/*

# Legacy extended features
api.include_router(new_features_router, tags=["Legacy Features"])

# Debug routes are disabled in production by default. Enable explicitly with
# ENABLE_DEBUG_ROUTES=true for controlled diagnostics.
if os.getenv("ENABLE_DEBUG_ROUTES", "false").strip().lower() == "true":
    api.include_router(debug_router)
api.include_router(query_router, tags=["Query Retrieval"])

# Advanced System Features
api.include_router(caching_router,tags=["Caching System"])
api.include_router(batch_operations_router, tags=["Batch Operations"])
api.include_router(security_hardening_router, tags=["Security Hardening"])
api.include_router(observability_router, tags=["Observability"])
api.include_router(operations_router, prefix="/api", tags=["Operations"])
api.include_router(realtime_router)
api.include_router(durable_sync_router)
api.include_router(notification_router)
api.include_router(health_router)
api.include_router(agent_router)
# Optional Streamable HTTP MCP endpoint; default-off in Render.
if (
    os.getenv("RETAIL_MIND_MCP_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
    and os.getenv("RETAIL_MIND_AGENT_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
):
    from agentic.mcp_server import mount_mcp_server
    mount_mcp_server(api)

# 🚀 PERFORMANCE & SECURITY: Setup performance + global rate-limit ASGI middleware
setup_performance_middleware(api)
from rate_limiter import GlobalRateLimitMiddleware
api.add_middleware(GlobalRateLimitMiddleware, window_seconds=60)

# ========================
# ROOT & HEALTH ENDPOINTS
# ========================
@api.api_route("/", methods=["GET", "HEAD"], tags=["System"])
async def root(request: Request):
    # Render and other platform probes may issue HEAD / before GET /. Return
    # a body-less success response so that probe traffic does not get a 405.
    if request.method == "HEAD":
        return Response(status_code=200, headers={"Cache-Control": "no-store"})

    return {
        "status": "operational",
        "app": "AI Shop Pro Enterprise Backend",
        "version": "3.0.0",
        "modules": [
            "Authentication (RBAC: OWNER/CUSTOMER/WORKER)",
            "Shop Settings & UPI QR",
            "Inventory Management",
            "Invoices & Billing (with auto-sync)",
            "Khata Ledger",
            "Purchase Orders",
            "Expense Tracker",
            "Worker Management",
            "Bank Reconciliation",
            "Online Store",
            "Enterprise P&L Tracker",
            "Retail Intelligence",
            "Attendance Management",
        ],
        "security": [
            "JWT RBAC enforced",
            "Rate limiting active",
            "Brute-force login protection",
            "SQL injection blocking",
            "XSS input sanitization",
            "CORS restricted",
            "No data leakage across shops",
        ]
    }

@api.get("/api/time", tags=["System"])
async def api_time():
    """Return UTC server time for client clock-drift checks."""
    return {"timestamp": datetime.now(timezone.utc).isoformat()}

@api.get("/health", tags=["System"])
def health_check():
    from db import sessionLocal
    from sqlalchemy import text
    db_ok = False
    db = sessionLocal()
    try:
        db.execute(text("SELECT 1"))
        db_ok = True
    except Exception:
        pass
    finally:
        db.close()
    return {
        "status": "healthy" if db_ok else "degraded",
        "database": "connected" if db_ok else "unreachable",
        "timestamp": time.time(),
    }

@api.get("/shop/{shop_id}", tags=["Online Store API"])
def serve_shop_frontend(request: Request, shop_id: str):
    """Return shop data as JSON - frontend handles rendering."""
    from db import sessionLocal
    from models import ShopProfile

    try:
        parsed_shop_id = int(shop_id)
    except (TypeError, ValueError):
        return JSONResponse(status_code=404, content={"error": "Shop not found", "shop_id": shop_id})

    db = sessionLocal()
    try:
        shop = db.query(ShopProfile).filter(ShopProfile.id == parsed_shop_id).first()
        if shop:
            return {
                "shop_id": shop.id,
                "shop_name": shop.shop_name,
                "address": shop.address,
                "phone": shop.phone,
                "upi_id": getattr(shop, 'upi_id', None),
                "is_online": getattr(shop, 'is_online_store_enabled', False),
                "message": "Shop data retrieved successfully"
            }
        return JSONResponse(status_code=404, content={"error": "Shop not found", "shop_id": shop_id})
    except Exception:
        logger.exception("Failed to retrieve shop data for /shop/%s", shop_id)
        return JSONResponse(status_code=500, content={"error": "Failed to retrieve shop data"})
    finally:
        db.close()

# Adobe Express Creative Studio is a separate app route and directory.
# Keep it isolated from the existing /static asset mount below.
@api.get("/creative-studio", include_in_schema=False)
async def serve_creative_studio():
    page_path = os.path.join(
        os.path.dirname(__file__),
        "creative_studio",
        "index.html",
    )
    if not os.path.isfile(page_path):
        raise HTTPException(status_code=404, detail="Creative Studio page is not installed.")
    return FileResponse(page_path, media_type="text/html")


@api.get("/api/creative-studio/config", tags=["Creative Studio"])
async def get_creative_studio_config():
    # The Embed SDK Client ID is a public client identifier, not a client secret.
    client_id = os.getenv("ADOBE_EXPRESS_CLIENT_ID", "").strip()
    app_name = (
        os.getenv("ADOBE_EXPRESS_APP_NAME", "Retail Mind Creative Studio").strip()
        or "Retail Mind Creative Studio"
    )
    return {
        "configured": bool(client_id),
        "client_id": client_id or None,
        "app_name": app_name,
    }


# Serve backend-managed media such as uploaded shop logos.
static_root = os.path.join(os.path.dirname(__file__), "static")
os.makedirs(static_root, exist_ok=True)
api.mount("/static", StaticFiles(directory=static_root), name="static")


@api.get("/shop/{shop_id}/ssr", tags=["Online Store API"])
def serve_shop_frontend_ssr(request: Request, shop_id: str, db: Session = Depends(get_db)):
    """Return shop data as JSON - frontend handles rendering (SSR endpoint)."""
    from models import ShopProfile

    try:
        parsed_shop_id = int(shop_id)
    except (TypeError, ValueError):
        return JSONResponse(status_code=404, content={"error": "Shop not found", "shop_id": shop_id})

    try:
        shop = db.query(ShopProfile).filter(ShopProfile.id == parsed_shop_id).first()
        if shop:
            return {
                "shop_id": shop.id,
                "shop_name": shop.shop_name,
                "address": shop.address,
                "phone": shop.phone,
                "upi_id": getattr(shop, 'upi_id', None),
                "is_online": getattr(shop, 'is_online_store_enabled', False),
                "message": "Shop data retrieved successfully"
            }
        return JSONResponse(status_code=404, content={"error": "Shop not found", "shop_id": shop_id})
    except Exception:
        logger.exception("Failed to retrieve shop SSR data for /shop/%s/ssr", shop_id)
        return JSONResponse(status_code=500, content={"error": "Failed to retrieve shop data"})

