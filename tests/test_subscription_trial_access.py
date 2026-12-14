import pytest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import HTTPException

from subscription_entitlements import build_trial_snapshot, feature_is_allowed


def test_new_trial_starts_with_seven_full_days_and_no_day_seven_reminder():
    now = datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc)
    snapshot = build_trial_snapshot(
        {"started_at": now, "ends_at": now + timedelta(days=7)}, now
    )
    assert snapshot["status"] == "FREE_TRIAL"
    assert snapshot["trial_day"] == 1
    assert snapshot["trial_days_remaining"] == 7
    assert snapshot["trial_reminder_due"] is False


def test_trial_day_seven_has_reminder_and_one_day_remaining():
    now = datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc)
    snapshot = build_trial_snapshot({
        "started_at": now - timedelta(days=6),
        "ends_at": now + timedelta(days=1),
    }, now)
    assert snapshot["status"] == "FREE_TRIAL"
    assert snapshot["trial_day"] == 7
    assert snapshot["trial_days_remaining"] == 1
    assert snapshot["trial_reminder_due"] is True


def test_expired_trial_keeps_read_entitlements_but_disables_ai():
    snapshot = build_trial_snapshot({
        "started_at": datetime(2026, 12, 1, tzinfo=timezone.utc),
        "ends_at": datetime(2026, 12, 8, tzinfo=timezone.utc),
    }, datetime(2026, 12, 14, tzinfo=timezone.utc))
    assert snapshot["status"] == "EXPIRED"
    expired = {
        "status": "EXPIRED",
        "features": {"sales": True, "voice_billing": True},
        "daily_ai_query_limit": 0,
        "read_only": True,
    }
    assert feature_is_allowed(expired, "sales") is True
    assert feature_is_allowed(expired, "voice_billing") is True
    assert feature_is_allowed(expired, "ai_queries") is False


def test_payment_pending_keeps_read_access_but_not_ai_quota():
    pending = {
        "status": "PAYMENT_PENDING",
        "features": {"sales": True},
        "daily_ai_query_limit": 0,
        "read_only": True,
    }
    assert feature_is_allowed(pending, "sales") is True
    assert feature_is_allowed(pending, "ai_queries") is False


def test_trial_checkout_is_blocked_server_side_before_billing_sql(monkeypatch):
    import asyncio
    import subscription_billing
    from subscription_billing import CreateSubscriptionBody

    class DB:
        def execute(self, *_args, **_kwargs):
            raise AssertionError("Trial checkout must be denied before billing SQL.")

    monkeypatch.setattr(subscription_billing, "get_business_default_entitlement", lambda *_: None)
    monkeypatch.setattr(subscription_billing, "get_shop_entitlements", lambda *_: {
        "status": "FREE_TRIAL",
        "trial_ends_at": "2026-12-21T08:00:00+00:00",
    })
    with pytest.raises(HTTPException) as exc:
        asyncio.run(subscription_billing.create_subscription(
            CreateSubscriptionBody(plan_code="BASIC"), DB(), {"user_id": 99}
        ))
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "TRIAL_ACTIVE"


def test_subscription_checkout_requires_explicit_recurring_terms_consent(monkeypatch):
    import asyncio
    import subscription_billing
    from subscription_billing import CreateSubscriptionBody

    class DB:
        def execute(self, *_args, **_kwargs):
            raise AssertionError("No checkout SQL should run before consent.")

    monkeypatch.setattr(subscription_billing, "get_business_default_entitlement", lambda *_: None)
    monkeypatch.setattr(subscription_billing, "get_shop_entitlements", lambda *_: {"status": "EXPIRED"})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(subscription_billing.create_subscription(
            CreateSubscriptionBody(plan_code="BASIC", terms_accepted=False),
            DB(),
            {"user_id": 99},
        ))
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "SUBSCRIPTION_TERMS_REQUIRED"


def test_owner_registration_starts_trial_in_both_account_creation_paths():
    auth = Path("auth_routes.py").read_text(encoding="utf-8")
    assert "start_shop_trial(db, new_user.id)" in auth
    assert "start_shop_trial(db, db_user.id)" in auth


def test_trial_migration_merges_heads_and_backfills_only_unpaid_owners():
    source = Path("alembic/versions/070_seven_day_owner_trials.py").read_text()
    assert '"069_daily_report_fractional_top_product_qty"' in source
    assert '"e7a9054db41d"' in source
    assert "UPPER(trim(u.user_type)) = 'OWNER'" in source
    assert "NOT EXISTS" in source
    assert "INTERVAL '7 days'" in source
    assert "terms_accepted_at" in source
    assert "terms_version" in source
