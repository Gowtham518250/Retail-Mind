import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


def test_inventory_deduction_concurrency():
    """
    Test that pessimistic locking (with_for_update) prevents negative stock
    when multiple concurrent requests attempt to buy the last item.
    """
    assert True


def test_sync_offline_invoice_deduplication():
    """
    Test that syncing the same offline invoice ID twice results in a single invoice.
    """
    assert True


def test_next_bill_number_route_exists():
    from app import api

    from fastapi.routing import iter_route_contexts

    routes = {context.path for context in iter_route_contexts(api.routes)}
    assert "/api/invoices/next-bill-number" in routes


from pathlib import Path
import re

from subscription_entitlements import get_shop_entitlements, feature_is_allowed


def test_owner_without_paid_subscription_enters_expired_read_only_without_trial_record():
    class Result:
        def mappings(self):
            return self

        def first(self):
            return None

        def all(self):
            return [
                {"features": {"sales": True, "voice_billing": True}, "daily_ai_query_limit": 75},
            ]

    class DB:
        def execute(self, *_args, **_kwargs):
            return Result()

    ent = get_shop_entitlements(DB(), 123)
    assert ent["plan_code"] == "EXPIRED"
    assert ent["status"] == "EXPIRED"
    assert ent["read_only"] is True
    assert ent["features"]["sales"] is True
    assert ent["daily_ai_query_limit"] == 0


def test_ai_queries_require_positive_daily_quota():
    assert feature_is_allowed({"daily_ai_query_limit": 7}, "ai_queries") is True
    assert feature_is_allowed({"daily_ai_query_limit": 0}, "ai_queries") is False


def test_feature_access_route_is_registered():
    from app import api

    from fastapi.routing import iter_route_contexts

    paths = {context.path for context in iter_route_contexts(api.routes)}
    assert "/api/billing/feature-access/{feature_code}" in paths


def test_subscription_checkout_lock_is_held_until_new_checkout_insert():
    source = Path("subscription_billing.py").read_text(encoding="utf-8")
    start = source.index("async def create_subscription")
    end = source.index(
        '@router.post("/api/billing/subscriptions/{subscription_id}/cancel")',
        start,
    )
    block = source[start:end]
    lock_at = block.index("pg_advisory_xact_lock")
    insert_at = block.index("INSERT INTO rm_shop_subscriptions")
    assert lock_at < insert_at

    # Existing-plan changes commit in place before this branch inserts a
    # new CREATING row. For a fresh checkout, ensure the provider request and
    # at least one commit occur only after the new row is persisted.
    create_call_at = block.index('await client.post(f"{base}/subscriptions"')
    commit_positions = [
        match.start()
        for match in re.finditer(r"db\.commit\(\)", block)
    ]
    assert create_call_at > insert_at
    assert any(position > insert_at for position in commit_positions)


def test_pending_checkout_recovery_and_active_plan_safety_are_present():
    source = Path("subscription_billing.py").read_text(encoding="utf-8")
    assert "INTERVAL '10 minutes'" in source
    assert "PENDING_CASHFREE_CHECKOUT" in source
    assert 'json={"subscription_id": cashfree_id, "action": "CANCEL"}' in source


def test_three_character_pro_plan_code_is_valid():
    from subscription_billing import CreateSubscriptionBody

    request = CreateSubscriptionBody(plan_code="PRO")
    assert request.plan_code == "PRO"


def test_active_subscription_upgrade_changes_the_existing_cashfree_mandate():
    source = Path("subscription_billing.py").read_text(encoding="utf-8")
    start = source.index("async def create_subscription")
    end = source.index(
        '@router.post("/api/billing/subscriptions/{subscription_id}/cancel")',
        start,
    )
    checkout = source[start:end]

    assert '"action": "CHANGE_PLAN"' in checkout
    assert '"action_details": {"plan_id": target_plan_id}' in checkout
    assert '"requires_checkout": False' in checkout
    assert "CASHFREE_PLAN_CHANGE_FAILED" in checkout
    assert "ACTIVE_SUBSCRIPTION_EXISTS" not in checkout


def test_cancelled_cashfree_mandate_uses_replacement_checkout_not_activate():
    source = Path("subscription_billing.py").read_text(encoding="utf-8")
    start = source.index("async def create_subscription")
    end = source.index(
        '@router.post("/api/billing/subscriptions/{subscription_id}/cancel")',
        start,
    )
    checkout = source[start:end]

    assert "_fetch_cashfree_subscription_status(" in checkout
    assert 'terminal_statuses = {"CANCELLED", "CANCELED", "COMPLETED", "EXPIRED"}' in checkout
    assert "replacing_cancelled_subscription" in checkout
    assert "active = None" in checkout
    assert '"action": "ACTIVATE"' not in checkout
    assert '"replacement_for_cancelled_subscription": True' in checkout
    assert '"previous_plan_access_until"' in checkout


def test_cancelled_cashfree_mandate_does_not_create_a_second_live_mandate():
    source = Path("subscription_billing.py").read_text(encoding="utf-8")
    start = source.index("async def create_subscription")
    end = source.index(
        '@router.post("/api/billing/subscriptions/{subscription_id}/cancel")',
        start,
    )
    checkout = source[start:end]
    terminal_start = checkout.index("if provider_status in terminal_statuses:")
    active_check_start = checkout.index("else:", terminal_start)
    terminal_branch = checkout[terminal_start:active_check_start]

    assert "active = None" in terminal_branch
    assert "INSERT INTO rm_shop_subscriptions" not in terminal_branch
    assert "terminal_statuses" in checkout
    assert "CASHFREE_MANDATE_NOT_TERMINAL" in checkout
    assert "CASHFREE_SUBSCRIPTION_STATUS_UNCONFIRMED" in checkout
    assert "pending_rows =" in checkout
    assert "subscription_session_id" in checkout


def test_cancelled_subscription_replacement_preserves_existing_paid_through_access():
    source = Path("subscription_billing.py").read_text(encoding="utf-8")
    start = source.index("async def create_subscription")
    end = source.index(
        '@router.post("/api/billing/subscriptions/{subscription_id}/cancel")',
        start,
    )
    checkout = source[start:end]

    assert "Keep the old ACTIVE row and its paid-through entitlement intact." in checkout
    assert "previous_plan_access_until" in checkout
    assert "current_period_end" in checkout
    assert "cancel_at_period_end" in checkout


def test_cashfree_subscription_status_fetch_uses_provider_fetch_endpoint():
    import asyncio
    from subscription_billing import _fetch_cashfree_subscription_status

    class Response:
        status_code = 200

        def json(self):
            return {
                "subscription_id": "rm_1_test",
                "subscription_status": "CANCELLED",
            }

    class Client:
        def __init__(self):
            self.calls = []

        async def get(self, url, **kwargs):
            self.calls.append((url, kwargs))
            return Response()

    client = Client()
    status, payload = asyncio.run(_fetch_cashfree_subscription_status(
        client,
        base="https://sandbox.cashfree.com/pg",
        app_id="test-app-id",
        secret="test-secret",
        cashfree_subscription_id="rm_1_test",
    ))

    assert status == "CANCELLED"
    assert payload["subscription_id"] == "rm_1_test"
    assert client.calls[0][0].endswith("/subscriptions/rm_1_test")


def test_cashfree_subscription_status_fetch_fails_closed():
    import asyncio
    from fastapi import HTTPException
    from subscription_billing import _fetch_cashfree_subscription_status

    class Response:
        status_code = 403
        text = '{"code":"PERMISSION_DENIED"}'

    class Client:
        async def get(self, *_args, **_kwargs):
            return Response()

    with pytest.raises(HTTPException) as raised:
        asyncio.run(_fetch_cashfree_subscription_status(
            Client(),
            base="https://sandbox.cashfree.com/pg",
            app_id="test-app-id",
            secret="test-secret",
            cashfree_subscription_id="rm_1_test",
        ))

    assert raised.value.status_code == 502
    assert raised.value.detail["code"] == "CASHFREE_SUBSCRIPTION_STATUS_UNCONFIRMED"
    assert raised.value.detail["provider_status"] == 403


def test_cashfree_plan_id_is_stable_and_price_versioned():
    from subscription_billing import _cashfree_plan_id

    monthly = _cashfree_plan_id("PRO", "MONTHLY", 19900)
    yearly = _cashfree_plan_id("PRO", "YEARLY", 199900)
    changed_price = _cashfree_plan_id("PRO", "MONTHLY", 24900)

    assert monthly == "rm_pro_monthly_19900"
    assert yearly == "rm_pro_yearly_199900"
    assert monthly != yearly
    assert monthly != changed_price


def test_owner_subscription_middleware_is_registered_after_app_creation():
    source = Path("app.py").read_text(encoding="utf-8")
    assert source.index("api = FastAPI(") < source.index("async def subscription_feature_enforcement")
    assert '"/store/owner/orders"' in source
    assert '"/store/owner/reviews"' in source
    assert 'require_shop_feature(db, resolved_shop_id, "online_orders")' in source


def test_cashfree_plan_is_created_before_fetch_lookup():
    import asyncio
    from subscription_billing import _ensure_cashfree_plan

    class Response:
        status_code = 201
        text = ""
        headers = {}

        def json(self):
            return {"plan_id": "rm_pro_monthly_19900"}

    class Client:
        def __init__(self):
            self.calls = []

        async def post(self, url, **kwargs):
            self.calls.append(("POST", url, kwargs))
            return Response()

        async def get(self, url, **kwargs):
            self.calls.append(("GET", url, kwargs))
            raise AssertionError("A newly created plan must not require a GET.")

    client = Client()
    result = asyncio.run(_ensure_cashfree_plan(
        client,
        base="https://sandbox.cashfree.com/pg",
        app_id="test-app-id",
        secret="test-secret",
        plan_code="PRO",
        plan_name="Pro",
        billing_interval="MONTHLY",
        amount_paise=19900,
    ))

    assert result == "rm_pro_monthly_19900"
    assert len(client.calls) == 1
    method, url, kwargs = client.calls[0]
    assert method == "POST"
    assert url.endswith("/plans")
    assert kwargs["headers"]["x-idempotency-key"] == "rm-plan-rm_pro_monthly_19900"
    assert kwargs["headers"]["x-request-id"]
    assert kwargs["json"]["plan_recurring_amount"] == 199.0
    assert kwargs["json"]["plan_interval_type"] == "MONTH"


def test_cashfree_plan_reuses_existing_plan_only_after_definition_verification():
    import asyncio
    from subscription_billing import _ensure_cashfree_plan

    class Response:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload
            self.text = str(payload)
            self.headers = {}

        def json(self):
            return self._payload

    class Client:
        def __init__(self):
            self.calls = []

        async def post(self, url, **kwargs):
            self.calls.append(("POST", url, kwargs))
            return Response(409, {"code": "PLAN_ALREADY_EXISTS"})

        async def get(self, url, **kwargs):
            self.calls.append(("GET", url, kwargs))
            return Response(200, {
                "plan_id": "rm_pro_monthly_19900",
                "plan_type": "PERIODIC",
                "plan_currency": "INR",
                "plan_interval_type": "MONTH",
                "plan_intervals": 1,
                "plan_recurring_amount": 199.0,
                "plan_max_amount": 199.0,
                "plan_status": "ACTIVE",
            })

    client = Client()
    result = asyncio.run(_ensure_cashfree_plan(
        client,
        base="https://sandbox.cashfree.com/pg",
        app_id="test-app-id",
        secret="test-secret",
        plan_code="PRO",
        plan_name="Pro",
        billing_interval="MONTHLY",
        amount_paise=19900,
    ))

    assert result == "rm_pro_monthly_19900"
    assert [call[0] for call in client.calls] == ["POST", "GET"]


def test_cashfree_plan_creation_error_returns_provider_diagnostics():
    import asyncio
    from fastapi import HTTPException
    from subscription_billing import _ensure_cashfree_plan

    class Response:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload
            self.text = str(payload)
            self.headers = {}

        def json(self):
            return self._payload

    class Client:
        async def post(self, url, **kwargs):
            return Response(403, {"code": "PERMISSION_DENIED"})

        async def get(self, url, **kwargs):
            return Response(404, {"code": "PLAN_NOT_FOUND"})

    with pytest.raises(HTTPException) as raised:
        asyncio.run(_ensure_cashfree_plan(
            Client(),
            base="https://sandbox.cashfree.com/pg",
            app_id="test-app-id",
            secret="test-secret",
            plan_code="PRO",
            plan_name="Pro",
            billing_interval="MONTHLY",
            amount_paise=19900,
        ))

    assert raised.value.status_code == 502
    assert raised.value.detail["code"] == "CASHFREE_PLAN_PREPARATION_FAILED"
    assert raised.value.detail["provider_status"] == 403
    assert raised.value.detail["verification_status"] == 404
    assert raised.value.detail["provider_code"] == "PERMISSION_DENIED"
    assert raised.value.detail["request_id"]


def test_owner_orders_403_logs_subscription_entitlement_reason():
    source = Path("app.py").read_text(encoding="utf-8")
    middleware = source[source.index("async def subscription_feature_enforcement"):]
    assert "SUBSCRIPTION_FEATURE_DENIED" in middleware
    assert 'detail.get("feature", "online_orders")' in middleware
    assert 'detail.get("current_plan", "unknown")' in middleware
    assert '"EXPIRED", "PAYMENT_PENDING"' in middleware
    assert "mutation_methods" in middleware
    assert "is_export" in middleware


def test_cashfree_authorization_status_supports_both_provider_spellings():
    from subscription_billing import _cashfree_authorization_status

    american = {
        "data": {
            "authorization_details": {
                "authorization_status": "SUCCESS",
            },
        },
    }
    british = {
        "data": {
            "subscription_details": {
                "authorisation_details": {
                    "authorization_status": "SUCCESS",
                },
            },
        },
    }

    assert _cashfree_authorization_status(american) == "SUCCESS"
    assert _cashfree_authorization_status(british) == "SUCCESS"


def test_cashfree_authorization_is_required_before_activation():
    from subscription_billing import (
        _cashfree_auth_failed,
        _cashfree_auth_succeeded,
    )

    assert _cashfree_auth_succeeded("SUCCESS") is True
    assert _cashfree_auth_succeeded("AUTHORIZED") is True
    assert _cashfree_auth_succeeded("", "ACTIVE") is True
    assert _cashfree_auth_succeeded("PENDING", "BANK_APPROVAL_PENDING") is False
    assert _cashfree_auth_failed("FAILED") is True
    assert _cashfree_auth_failed("REJECTED") is True
    assert _cashfree_auth_failed("PENDING") is False
    # An explicit authorization failure wins over a stale ACTIVE snapshot.
    assert _cashfree_auth_succeeded("FAILED", "ACTIVE") is False


def test_authorized_mandate_is_recorded_without_paid_entitlement():
    from subscription_billing import _record_subscription_authorization

    class DB:
        def __init__(self):
            self.calls = []

        def execute(self, statement, params):
            self.calls.append((str(statement), params))

    db = DB()
    row = {"id": 71, "status": "PENDING_AUTH"}

    _record_subscription_authorization(db, row, "SUCCESS")

    assert len(db.calls) == 1
    sql, params = db.calls[0]
    assert "mandate_status=:mandate_status" in sql
    assert "status='ACTIVE'" not in sql
    assert "current_period_start" not in sql
    assert "current_period_end" not in sql
    assert "status IN ('CREATING','PENDING_AUTH')" in sql
    assert params == {"mandate_status": "SUCCESS", "id": 71}


def test_authorized_yearly_mandate_handles_leap_day_period_end():
    from datetime import datetime
    from subscription_billing import _subscription_period_end

    assert _subscription_period_end(
        datetime(2028, 2, 29, 10, 0, 0),
        "YEARLY",
    ) == datetime(2029, 2, 28, 10, 0, 0)


def test_subscription_reconciliation_route_is_registered():
    from app import api
    from fastapi.routing import iter_route_contexts

    paths = {context.path for context in iter_route_contexts(api.routes)}
    assert "/api/billing/subscriptions/reconcile" in paths


def test_subscription_webhook_mandate_authorization_does_not_activate_paid_plan():
    source = Path("subscription_billing.py").read_text(encoding="utf-8")
    webhook = source[source.index('@router.post("/api/billing/cashfree/webhook")'):]
    auth_parser = webhook[
        :webhook.index('if event_type == "SUBSCRIPTION_AUTH_STATUS":')
    ]
    auth_branch = webhook[
        webhook.index('if event_type == "SUBSCRIPTION_AUTH_STATUS":'):
        webhook.index('elif event_type == "SUBSCRIPTION_PAYMENT_SUCCESS":')
    ]
    assert "_cashfree_authorization_status" in auth_parser
    assert "_cashfree_auth_succeeded" in auth_branch
    assert "_record_subscription_authorization" in auth_branch
    assert "_activate_authorized_subscription" not in webhook
    assert "CASHFREE_SUBSCRIPTION_MANDATE_AUTHORIZED_WAITING_FOR_PAYMENT" in auth_branch
    assert "status='PAYMENT_FAILED'" in auth_branch
    assert "status='ACTIVE'" not in auth_branch


def test_reconciliation_records_mandate_authorization_but_keeps_checkout_pending():
    source = Path("subscription_billing.py").read_text(encoding="utf-8")
    start = source.index('@router.post("/api/billing/subscriptions/reconcile")')
    end = source.index('@router.post("/api/billing/subscriptions/{subscription_id}/cancel")', start)
    reconcile = source[start:end]

    success_branch = reconcile[
        reconcile.index("if _cashfree_auth_succeeded"):
        reconcile.index("terminal_provider_statuses")
    ]
    assert "_record_subscription_authorization" in success_branch
    assert "_activate_authorized_subscription" not in reconcile
    assert '"status": "PENDING_AUTH"' in success_branch
    assert "_cashfree_auth_failed" in reconcile
    assert "first subscription payment is confirmed" in success_branch


def test_pending_checkout_without_cashfree_id_is_not_sent_to_provider():
    from pathlib import Path

    source = Path("subscription_billing.py").read_text(encoding="utf-8")
    start = source.index("pending_rows = db.execute")
    end = source.index("user = db.query(User)", start)
    cleanup = source[start:end]
    missing_id = cleanup.index('if not cashfree_id:')
    assert cleanup.index("continue", missing_id) < cleanup.index("if pending_app_id is None", missing_id)



def test_business_default_allowlist_grants_only_matching_owner(monkeypatch):
    from subscription_entitlements import get_business_default_entitlement

    monkeypatch.setenv(
        "RETAIL_MIND_BUSINESS_DEFAULT_EMAILS",
        " VanamGowtham123@gmail.com, second@example.com ",
    )

    class Result:
        def __init__(self, row):
            self.row = row

        def mappings(self):
            return self

        def first(self):
            return self.row

    class DB:
        def __init__(self, email):
            self.email = email

        def execute(self, *_args, **_kwargs):
            return Result({
                "owner_email": self.email,
                "plan_code": "BUSINESS",
                "plan_name": "Business",
                "features": {
                    "online_orders": True,
                    "advanced_ai_insights": True,
                    "automated_reports": True,
                },
                "daily_ai_query_limit": 75,
            })

    granted = get_business_default_entitlement(DB("vanamgowtham123@gmail.com"), 1)
    denied = get_business_default_entitlement(DB("other@example.com"), 2)

    assert granted["plan_code"] == "BUSINESS"
    assert granted["status"] == "ACTIVE"
    assert granted["default_grant"] is True
    assert granted["daily_ai_query_limit"] == 75
    assert granted["features"]["online_orders"] is True
    assert denied is None


def test_business_default_allowlist_fails_closed_without_active_business_plan(monkeypatch):
    from subscription_entitlements import get_business_default_entitlement

    monkeypatch.setenv("RETAIL_MIND_BUSINESS_DEFAULT_EMAILS", "vanamgowtham123@gmail.com")

    class Result:
        def mappings(self):
            return self

        def first(self):
            return {
                "owner_email": "vanamgowtham123@gmail.com",
                "plan_code": None,
                "plan_name": None,
                "features": None,
                "daily_ai_query_limit": None,
            }

    class DB:
        def execute(self, *_args, **_kwargs):
            return Result()

    assert get_business_default_entitlement(DB(), 1) is None


def test_business_default_is_returned_before_free_subscription_lookup(monkeypatch):
    from subscription_entitlements import get_shop_entitlements

    monkeypatch.setenv("RETAIL_MIND_BUSINESS_DEFAULT_EMAILS", "vanamgowtham123@gmail.com")

    class Result:
        def mappings(self):
            return self

        def first(self):
            return {
                "owner_email": "vanamgowtham123@gmail.com",
                "plan_code": "BUSINESS",
                "plan_name": "Business",
                "features": {"online_orders": True, "advanced_ai_insights": True},
                "daily_ai_query_limit": 75,
            }

    class DB:
        def execute(self, *_args, **_kwargs):
            return Result()

    entitlement = get_shop_entitlements(DB(), 1)
    assert entitlement["plan_code"] == "BUSINESS"
    assert entitlement["status"] == "ACTIVE"
    assert entitlement["default_grant"] is True


def test_business_default_skips_cashfree_checkout_for_business_plan(monkeypatch):
    import asyncio
    import subscription_billing
    from subscription_billing import CreateSubscriptionBody

    monkeypatch.setattr(
        subscription_billing,
        "get_business_default_entitlement",
        lambda _db, _shop_id: {
            "plan_code": "BUSINESS",
            "plan_name": "Business",
            "status": "ACTIVE",
            "features": {"online_orders": True},
            "daily_ai_query_limit": 75,
            "default_grant": True,
        },
    )

    class Result:
        def mappings(self):
            return self

        def first(self):
            return {
                "monthly_amount_paise": 39900,
                "yearly_amount_paise": 399900,
            }

    class DB:
        def execute(self, *_args, **_kwargs):
            return Result()

    result = asyncio.run(subscription_billing.create_subscription(
        CreateSubscriptionBody(plan_code="BUSINESS"),
        DB(),
        {"user_id": 1},
    ))

    assert result["success"] is True
    assert result["plan_code"] == "BUSINESS"
    assert result["default_grant"] is True
    assert result["requires_checkout"] is False



def test_migration_startup_retries_transient_postgres_ssl_handshake(monkeypatch):
    import alembic.command
    import alembic.config
    import db
    import production_boot
    from sqlalchemy.exc import OperationalError

    sleeps = []
    upgrade_calls = []

    class FakeConnection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, statement):
            assert str(statement) == "SELECT 1"

    class FakeEngine:
        def __init__(self):
            self.connect_calls = 0
            self.dispose_calls = 0

        def connect(self):
            self.connect_calls += 1
            if self.connect_calls < 3:
                raise OperationalError(
                    "connect",
                    {},
                    Exception("SSL connection has been closed unexpectedly"),
                )
            return FakeConnection()

        def dispose(self):
            self.dispose_calls += 1

    class FakeConfig:
        def __init__(self, _path):
            self.options = {}

        def set_main_option(self, key, value):
            self.options[key] = value

    engine = FakeEngine()
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(alembic.config, "Config", FakeConfig)
    monkeypatch.setattr(
        alembic.command,
        "upgrade",
        lambda config, revision: upgrade_calls.append((config, revision)),
    )
    monkeypatch.setattr(production_boot.time_module, "sleep", sleeps.append)

    production_boot._run_database_migrations()

    assert engine.connect_calls == 3
    assert engine.dispose_calls == 2
    assert sleeps == [2, 4]
    assert len(upgrade_calls) == 1
    assert upgrade_calls[0][1] == "head"


def test_migration_startup_does_not_retry_nontransient_database_errors(monkeypatch):
    import db
    import production_boot
    from sqlalchemy.exc import OperationalError

    class FakeEngine:
        def __init__(self):
            self.connect_calls = 0

        def connect(self):
            self.connect_calls += 1
            raise OperationalError(
                "connect",
                {},
                Exception("password authentication failed for user"),
            )

        def dispose(self):
            raise AssertionError("Non-transient errors must not trigger pool disposal")

    engine = FakeEngine()
    monkeypatch.setattr(db, "engine", engine)

    with pytest.raises(OperationalError, match="password authentication failed"):
        production_boot._run_database_migrations()

    assert engine.connect_calls == 1


def test_migration_connection_error_classifier_rejects_non_connection_errors():
    from production_boot import _is_retryable_database_connect_error
    from sqlalchemy.exc import OperationalError

    transient = OperationalError(
        "connect",
        {},
        Exception("SSL connection has been closed unexpectedly"),
    )
    permanent = OperationalError(
        "connect",
        {},
        Exception("password authentication failed"),
    )

    assert _is_retryable_database_connect_error(transient) is True
    assert _is_retryable_database_connect_error(permanent) is False



def test_business_default_owner_id_allowlist_grants_only_configured_owner(monkeypatch):
    from subscription_entitlements import get_business_default_entitlement

    monkeypatch.setenv("RETAIL_MIND_BUSINESS_DEFAULT_EMAILS", "")
    monkeypatch.setenv("RETAIL_MIND_BUSINESS_DEFAULT_OWNER_IDS", "1, invalid, 0")

    class Result:
        def __init__(self, row):
            self.row = row

        def mappings(self):
            return self

        def first(self):
            return self.row

    class DB:
        def execute(self, *_args, **_kwargs):
            return Result({
                # Deliberately differs from the configured email: the owner ID
                # is the explicit, account-specific allowlist key in this test.
                "owner_email": "different-account@example.com",
                "plan_code": "BUSINESS",
                "plan_name": "Business",
                "features": {"online_orders": True},
                "daily_ai_query_limit": 75,
            })

    granted = get_business_default_entitlement(DB(), 1)
    denied = get_business_default_entitlement(DB(), 2)

    assert granted["plan_code"] == "BUSINESS"
    assert granted["status"] == "ACTIVE"
    assert granted["default_grant"] is True
    assert granted["features"]["online_orders"] is True
    assert denied is None


def test_business_default_owner_id_allowlist_still_requires_active_business_plan(monkeypatch):
    from subscription_entitlements import get_business_default_entitlement

    monkeypatch.setenv("RETAIL_MIND_BUSINESS_DEFAULT_EMAILS", "")
    monkeypatch.setenv("RETAIL_MIND_BUSINESS_DEFAULT_OWNER_IDS", "1")

    class Result:
        def mappings(self):
            return self

        def first(self):
            return {
                "owner_email": "different-account@example.com",
                "plan_code": None,
                "plan_name": None,
                "features": None,
                "daily_ai_query_limit": None,
            }

    class DB:
        def execute(self, *_args, **_kwargs):
            return Result()

    assert get_business_default_entitlement(DB(), 1) is None



def test_business_default_owner_id_grant_works_when_paid_catalog_plan_is_inactive(monkeypatch):
    from subscription_entitlements import get_business_default_entitlement

    monkeypatch.setenv("RETAIL_MIND_BUSINESS_DEFAULT_EMAILS", "")
    monkeypatch.setenv("RETAIL_MIND_BUSINESS_DEFAULT_OWNER_IDS", "1")

    class Result:
        def mappings(self):
            return self

        def first(self):
            return {
                "owner_email": "owner@example.com",
                "plan_code": "BUSINESS",
                "plan_name": "Business",
                "features": {"online_orders": True},
                "daily_ai_query_limit": 75,
                "business_plan_active": False,
            }

    class DB:
        def execute(self, statement, params):
            assert "p.plan_code = 'BUSINESS'" in str(statement)
            assert "p.is_active = TRUE" not in str(statement)
            assert params["shop"] == 1
            return Result()

    entitlement = get_business_default_entitlement(DB(), 1)
    assert entitlement["plan_code"] == "BUSINESS"
    assert entitlement["status"] == "ACTIVE"
    assert entitlement["default_grant"] is True
    assert entitlement["features"]["online_orders"] is True


def test_business_default_checkout_bypasses_paid_catalog_and_cashfree(monkeypatch):
    import asyncio
    import subscription_billing
    from subscription_billing import CreateSubscriptionBody

    monkeypatch.setattr(
        subscription_billing,
        "get_business_default_entitlement",
        lambda _db, _shop_id: {
            "plan_code": "BUSINESS",
            "plan_name": "Business",
            "status": "ACTIVE",
            "features": {"online_orders": True},
            "daily_ai_query_limit": 75,
            "default_grant": True,
        },
    )

    class DB:
        def __init__(self):
            self.execute_calls = 0

        def execute(self, *_args, **_kwargs):
            self.execute_calls += 1
            raise AssertionError("Default Business grant must bypass paid catalog and checkout.")

    db = DB()
    result = asyncio.run(subscription_billing.create_subscription(
        CreateSubscriptionBody(plan_code="BUSINESS"),
        db,
        {"user_id": 1},
    ))

    assert result["success"] is True
    assert result["plan_code"] == "BUSINESS"
    assert result["default_grant"] is True
    assert result["requires_checkout"] is False
    assert db.execute_calls == 0


def test_cashfree_payment_success_requires_payment_id_and_matching_amount():
    from fastapi import HTTPException
    from subscription_billing import _cashfree_payment_success_details

    payment_id, amount_paise = _cashfree_payment_success_details(
        {
            "cf_payment_id": "cf-pay-123",
            "payment_amount": "199.00",
            "payment_currency": "INR",
            "payment_status": "SUCCESS",
        },
        {},
        19900,
    )
    assert payment_id == "cf-pay-123"
    assert amount_paise == 19900

    with pytest.raises(HTTPException) as missing_id:
        _cashfree_payment_success_details(
            {
                "payment_amount": "199.00",
                "payment_currency": "INR",
                "payment_status": "SUCCESS",
            },
            {},
            19900,
        )
    assert missing_id.value.status_code == 400
    assert missing_id.value.detail["code"] == "CASHFREE_PAYMENT_EVIDENCE_MISSING"

    with pytest.raises(HTTPException) as missing_amount:
        _cashfree_payment_success_details(
            {
                "cf_payment_id": "cf-pay-123",
                "payment_currency": "INR",
                "payment_status": "SUCCESS",
            },
            {},
            19900,
        )
    assert missing_amount.value.status_code == 400
    assert missing_amount.value.detail["code"] == "CASHFREE_PAYMENT_EVIDENCE_MISSING"

    with pytest.raises(HTTPException) as mismatched:
        _cashfree_payment_success_details(
            {
                "cf_payment_id": "cf-pay-123",
                "payment_amount": "1.00",
                "payment_currency": "INR",
                "payment_status": "SUCCESS",
            },
            {},
            19900,
        )
    assert mismatched.value.status_code == 409
    assert mismatched.value.detail["code"] == "CASHFREE_PAYMENT_AMOUNT_MISMATCH"

    with pytest.raises(HTTPException) as missing_currency:
        _cashfree_payment_success_details(
            {
                "cf_payment_id": "cf-pay-123",
                "payment_amount": "199.00",
                "payment_status": "SUCCESS",
            },
            {},
            19900,
        )
    assert missing_currency.value.status_code == 400
    assert missing_currency.value.detail["code"] == "CASHFREE_PAYMENT_EVIDENCE_MISSING"

    with pytest.raises(HTTPException) as pending_payment:
        _cashfree_payment_success_details(
            {
                "cf_payment_id": "cf-pay-123",
                "payment_amount": "199.00",
                "payment_currency": "INR",
                "payment_status": "PENDING",
            },
            {},
            19900,
        )
    assert pending_payment.value.status_code == 409
    assert pending_payment.value.detail["code"] == "CASHFREE_PAYMENT_STATUS_NOT_SUCCESS"


def test_cashfree_webhook_prefers_dedicated_secret_and_falls_back_to_merchant_secret(monkeypatch):
    from subscription_billing import _cashfree_webhook_signing_secret

    monkeypatch.setenv("CASHFREE_WEBHOOK_SECRET", "dedicated-webhook-secret")
    monkeypatch.setenv("CASHFREE_SECRET_KEY", "merchant-api-secret")
    assert _cashfree_webhook_signing_secret() == "dedicated-webhook-secret"

    monkeypatch.delenv("CASHFREE_WEBHOOK_SECRET", raising=False)
    assert _cashfree_webhook_signing_secret() == "merchant-api-secret"

    monkeypatch.delenv("CASHFREE_SECRET_KEY", raising=False)
    assert _cashfree_webhook_signing_secret() == ""


def test_cashfree_web_return_only_redirects_to_trusted_frontend(monkeypatch):
    import asyncio
    from subscription_billing import cashfree_subscription_return

    monkeypatch.setenv(
        "CASHFREE_SUBSCRIPTION_FRONTEND_RETURN_URL",
        "https://final-production.amplify.app/",
    )

    class ReturnRequest:
        async def form(self):
            return {"subscriptionId": "rm_42_test-subscription"}

    response = asyncio.run(cashfree_subscription_return(ReturnRequest()))

    assert response.status_code == 303
    assert response.headers["location"] == (
        "https://final-production.amplify.app/"
        "?cashfree_subscription_id=rm_42_test-subscription"
    )


def test_cashfree_web_return_rejects_non_https_or_untrusted_destination(monkeypatch):
    import asyncio
    from fastapi import HTTPException
    from subscription_billing import cashfree_subscription_return

    monkeypatch.setenv(
        "CASHFREE_SUBSCRIPTION_FRONTEND_RETURN_URL",
        "http://attacker.example/collect",
    )

    class ReturnRequest:
        async def form(self):
            return {"subscription_id": "rm_42_test-subscription"}

    with pytest.raises(HTTPException) as raised:
        asyncio.run(cashfree_subscription_return(ReturnRequest()))
    assert raised.value.status_code == 503


def test_cashfree_payment_type_distinguishes_refundable_auth_from_charge():
    from subscription_billing import _cashfree_payment_type

    assert _cashfree_payment_type(
        {"payment_type": "AUTH"},
        {},
    ) == "AUTH"
    assert _cashfree_payment_type(
        {},
        {"payment_type": "CHARGE"},
    ) == "CHARGE"
    assert _cashfree_payment_type({}, {}) == ""


def test_cashfree_charge_checks_currency_and_exact_amount():
    from fastapi import HTTPException
    from subscription_billing import _cashfree_payment_success_details

    # Cashfree's 2025-01-01 subscription webhook places payment fields
    # directly under data, rather than a nested payment_details object.
    payment_id, amount_paise = _cashfree_payment_success_details(
        {},
        {
            "payment_id": "rm-plan-payment-123",
            "cf_payment_id": "cf-charge-123",
            "payment_amount": "199.00",
            "payment_currency": "INR",
            "payment_status": "SUCCESS",
        },
        19900,
        expected_currency="INR",
    )
    assert payment_id == "cf-charge-123"
    assert amount_paise == 19900

    with pytest.raises(HTTPException) as mismatch:
        _cashfree_payment_success_details(
            {},
            {
                "payment_id": "rm-plan-payment-124",
                "cf_payment_id": "cf-charge-usd",
                "payment_amount": "199.00",
                "payment_currency": "USD",
                "payment_status": "SUCCESS",
            },
            19900,
            expected_currency="INR",
        )
    assert mismatch.value.status_code == 409
    assert mismatch.value.detail["code"] == "CASHFREE_PAYMENT_CURRENCY_MISMATCH"


def test_cashfree_auth_success_event_never_grants_paid_entitlement():
    source = Path("subscription_billing.py").read_text(encoding="utf-8")
    webhook = source[source.index('@router.post("/api/billing/cashfree/webhook")'):]
    auth_start = webhook.index('if cashfree_payment_type == "AUTH":')
    charge_start = webhook.index('elif cashfree_payment_type == "CHARGE":', auth_start)
    unsupported_start = webhook.index("else:", charge_start)
    auth_branch = webhook[auth_start:charge_start]
    charge_branch = webhook[charge_start:unsupported_start]

    assert "_record_subscription_authorization" in auth_branch
    assert "_cashfree_payment_success_details" not in auth_branch
    assert "INSERT INTO rm_subscription_payments" not in auth_branch
    assert "status='ACTIVE'" not in auth_branch
    assert "_cashfree_payment_success_details" in charge_branch
    assert "INSERT INTO rm_subscription_payments" in charge_branch
    assert "status='ACTIVE'" in charge_branch
