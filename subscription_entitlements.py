"""Server-side Retail Mind subscription entitlement resolution and enforcement."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

import os
import logging
import math
from datetime import datetime, timezone

from db import get_db
from security import owner_only

router = APIRouter()
logger = logging.getLogger(__name__)


def get_business_default_entitlement(db: Session, shop_id: int) -> dict | None:
    """Return a configured, account-specific Business grant without creating a paid mandate.

    Configure either RETAIL_MIND_BUSINESS_DEFAULT_EMAILS (comma-separated exact
    owner emails) or RETAIL_MIND_BUSINESS_DEFAULT_OWNER_IDS (comma-separated
    positive user_details IDs). The active Business catalog row remains the
    source of features and AI quota; the grant never applies to other owners.
    """
    configured_emails = {
        value.strip().casefold()
        for value in os.getenv("RETAIL_MIND_BUSINESS_DEFAULT_EMAILS", "").split(",")
        if value.strip()
    }
    configured_owner_ids = set()
    for value in os.getenv("RETAIL_MIND_BUSINESS_DEFAULT_OWNER_IDS", "").split(","):
        try:
            owner_id = int(value.strip())
        except (TypeError, ValueError):
            continue
        if owner_id > 0:
            configured_owner_ids.add(owner_id)

    if not configured_emails and not configured_owner_ids:
        logger.warning(
            "BUSINESS_DEFAULT_GRANT_NOT_CONFIGURED shop_id=%s",
            shop_id,
        )
        return None

    # Do not filter the catalog row by is_active here. An explicitly allowlisted
    # owner grant is independent of whether new paid Business checkouts are
    # currently offered. The catalog row still supplies the plan's features
    # and quota, and a missing row still fails closed.
    row = db.execute(text("""
        SELECT lower(trim(u.email)) AS owner_email,
               p.plan_code, p.name AS plan_name, p.features,
               p.daily_ai_query_limit, p.is_active AS business_plan_active
        FROM user_details u
        LEFT JOIN rm_subscription_plans p
          ON p.plan_code = 'BUSINESS'
        WHERE u.id = :shop
        LIMIT 1
    """), {"shop": shop_id}).mappings().first()

    if not row:
        return None

    email_matches = str(row["owner_email"] or "").strip().casefold() in configured_emails
    owner_id_matches = int(shop_id) in configured_owner_ids
    logger.info(
        "BUSINESS_DEFAULT_GRANT_CHECK shop_id=%s email_match=%s owner_id_match=%s "
        "business_plan_found=%s business_plan_active=%s",
        shop_id,
        email_matches,
        owner_id_matches,
        str(row["plan_code"] or "").upper() == "BUSINESS",
        bool(row.get("business_plan_active", False)),
    )
    if not (email_matches or owner_id_matches):
        return None

    if str(row["plan_code"] or "").upper() != "BUSINESS":
        logger.error(
            "BUSINESS_DEFAULT_GRANT_BLOCKED shop_id=%s reason=business_plan_row_missing",
            shop_id,
        )
        return None

    logger.info(
        "BUSINESS_DEFAULT_GRANT_APPLIED shop_id=%s matched_by=%s catalog_active=%s",
        shop_id,
        "owner_id" if owner_id_matches else "email",
        bool(row.get("business_plan_active", False)),
    )

    raw_features = row["features"] or {}
    return {
        "plan_code": "BUSINESS",
        "plan_name": row["plan_name"] or "Business",
        "status": "ACTIVE",
        "features": {str(key): value is True for key, value in raw_features.items()},
        "daily_ai_query_limit": int(row["daily_ai_query_limit"] or 0),
        "default_grant": True,
    }


def start_shop_trial(db: Session, shop_id: int) -> None:
    """Create one seven-day owner trial, idempotently and in the account transaction."""
    db.execute(text("""
        INSERT INTO rm_shop_trials (shop_id, started_at, ends_at)
        SELECT u.id, NOW(), NOW() + INTERVAL '7 days'
        FROM user_details u
        WHERE u.id = :shop AND UPPER(trim(u.user_type)) = 'OWNER'
        ON CONFLICT (shop_id) DO NOTHING
    """), {"shop": int(shop_id)})


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def build_trial_snapshot(row, now: datetime | None = None) -> dict:
    """Derive trial state exclusively from persisted server timestamps."""
    if not row:
        return {
            "status": "EXPIRED", "trial_started_at": None, "trial_ends_at": None,
            "trial_day": 7, "trial_days_remaining": 0, "trial_reminder_due": False,
        }
    started, ends = row.get("started_at"), row.get("ends_at")
    if not isinstance(started, datetime) or not isinstance(ends, datetime):
        return {
            "status": "EXPIRED", "trial_started_at": None, "trial_ends_at": None,
            "trial_day": 7, "trial_days_remaining": 0, "trial_reminder_due": False,
        }
    current, started, ends = _as_utc(now or datetime.now(timezone.utc)), _as_utc(started), _as_utc(ends)
    remaining = ends - current
    active = remaining.total_seconds() > 0
    days_remaining = max(0, int(math.ceil(remaining.total_seconds() / 86400))) if active else 0
    elapsed_days = max(0, int((current - started).total_seconds() // 86400))
    trial_day = min(7, elapsed_days + 1)
    return {
        "status": "FREE_TRIAL" if active else "EXPIRED",
        "trial_started_at": started.isoformat(),
        "trial_ends_at": ends.isoformat(),
        "trial_day": trial_day,
        "trial_days_remaining": days_remaining,
        "trial_reminder_due": bool(active and trial_day == 7),
    }


def _trial_feature_catalog(db: Session) -> tuple[dict, int]:
    """Union available paid-plan entitlements for unrestricted trial access."""
    rows = db.execute(text("""
        SELECT features, daily_ai_query_limit
        FROM rm_subscription_plans
        WHERE is_active = TRUE AND plan_code <> 'FREE'
    """)).mappings().all()
    features: dict[str, bool] = {}
    daily_limit = 0
    for row in rows:
        raw = row.get("features") or {}
        if isinstance(raw, dict):
            for key, enabled in raw.items():
                if enabled is True:
                    features[str(key)] = True
        try:
            daily_limit = max(daily_limit, int(row.get("daily_ai_query_limit") or 0))
        except (TypeError, ValueError):
            continue
    for code in (
        "online_orders", "ai_agent", "ai_agent_voice", "ai_agent_actions",
        "growth_marketing", "grow_my_shop", "payment_detection",
    ):
        features[code] = True
    return features, daily_limit


def get_shop_entitlements(db: Session, shop_id: int) -> dict:
    default_entitlement = get_business_default_entitlement(db, shop_id)
    if default_entitlement:
        return default_entitlement

    row = db.execute(text("""
        SELECT p.plan_code, p.name AS plan_name, p.features,
               p.daily_ai_query_limit, s.status, s.current_period_end,
               s.grace_period_end, s.cancel_at_period_end
        FROM rm_shop_subscriptions s
        JOIN rm_subscription_plans p ON p.plan_code = s.plan_code
        WHERE s.shop_id = :shop
          AND (
            (s.status = 'ACTIVE' AND
              (s.current_period_end IS NULL OR s.current_period_end >= NOW()))
            OR
            (s.status = 'CANCELLED' AND
              s.current_period_end IS NOT NULL AND s.current_period_end >= NOW())
            OR
            (s.status = 'GRACE_PERIOD' AND
              s.current_period_end IS NOT NULL AND s.grace_period_end >= NOW())
          )
        ORDER BY s.created_at DESC, s.id DESC
        LIMIT 1
    """), {"shop": shop_id}).mappings().first()
    if row:
        raw_features = row["features"] or {}
        return {
            "plan_code": row["plan_code"],
            "plan_name": row["plan_name"],
            "status": row["status"],
            "features": {str(k): v is True for k, v in raw_features.items()},
            "daily_ai_query_limit": int(row["daily_ai_query_limit"] or 0),
            "current_period_end": row["current_period_end"],
            "cancel_at_period_end": bool(row.get("cancel_at_period_end", False)),
            "read_only": False,
        }

    trial_row = db.execute(text("""
        SELECT started_at, ends_at, day7_reminder_sent_at
        FROM rm_shop_trials
        WHERE shop_id = :shop
        LIMIT 1
    """), {"shop": shop_id}).mappings().first()
    trial = build_trial_snapshot(trial_row)
    trial_features, trial_ai_limit = _trial_feature_catalog(db)
    if trial["status"] == "FREE_TRIAL":
        return {
            "plan_code": "FREE_TRIAL",
            "plan_name": "7-day Free Trial",
            "status": "FREE_TRIAL",
            "features": trial_features,
            "daily_ai_query_limit": trial_ai_limit,
            "read_only": False,
            **trial,
        }

    pending = db.execute(text("""
        SELECT status, plan_code
        FROM rm_shop_subscriptions
        WHERE shop_id = :shop AND status IN ('CREATING', 'PENDING_AUTH')
        ORDER BY created_at DESC, id DESC
        LIMIT 1
    """), {"shop": shop_id}).mappings().first()
    state = "PAYMENT_PENDING" if pending else "EXPIRED"
    return {
        "plan_code": pending["plan_code"] if pending else "EXPIRED",
        "plan_name": "Payment verification pending" if pending else "Trial expired",
        "status": state,
        "features": trial_features,
        "daily_ai_query_limit": 0,
        "read_only": True,
        "provider_status": pending["status"] if pending else None,
        **trial,
    }


def feature_is_allowed(entitlement: dict, feature_code: str) -> bool:
    if feature_code == "ai_queries":
        return int(entitlement.get("daily_ai_query_limit") or 0) > 0
    if entitlement.get("status") in {"EXPIRED", "PAYMENT_PENDING"}:
        return True
    return entitlement.get("features", {}).get(feature_code) is True


def require_shop_feature(db: Session, shop_id: int, feature_code: str) -> dict:
    entitlement = get_shop_entitlements(db, shop_id)
    if not feature_is_allowed(entitlement, feature_code):
        raise HTTPException(status_code=403, detail={
            "code": "SUBSCRIPTION_REQUIRED",
            "feature": feature_code,
            "current_plan": entitlement["plan_code"],
            "message": "This feature is not included in your current plan.",
            "upgrade_path": "/subscriptions",
        })
    return entitlement


@router.get("/api/billing/feature-access")
def check_all_feature_access(
    db: Session = Depends(get_db),
    owner: dict = Depends(owner_only),
):
    """Return all owner feature entitlements in one DB round trip."""
    entitlement = get_shop_entitlements(db, int(owner["user_id"]))
    feature_codes = set(entitlement["features"].keys())
    # These features use the same authoritative rules as the single-feature
    # endpoint and are required by the app's route gates.
    feature_codes.update({
        "online_orders", "ai_queries",
        "ai_agent", "ai_agent_voice", "ai_agent_actions",
    })
    return {
        "plan_code": entitlement["plan_code"],
        "plan_name": entitlement["plan_name"],
        "status": entitlement["status"],
        "read_only": bool(entitlement.get("read_only", False)),
        "trial_started_at": entitlement.get("trial_started_at"),
        "trial_ends_at": entitlement.get("trial_ends_at"),
        "trial_day": entitlement.get("trial_day"),
        "trial_days_remaining": entitlement.get("trial_days_remaining"),
        "trial_reminder_due": bool(entitlement.get("trial_reminder_due", False)),
        "daily_ai_query_limit": entitlement["daily_ai_query_limit"],
        "features": {
            code: feature_is_allowed(entitlement, code)
            for code in sorted(feature_codes)
        },
    }


@router.get("/api/billing/feature-access/{feature_code}")
def check_feature_access(
    feature_code: str,
    db: Session = Depends(get_db),
    owner: dict = Depends(owner_only),
):
    if not feature_code or not feature_code.replace("_", "").isalnum():
        raise HTTPException(status_code=400, detail="Invalid feature code")
    entitlement = get_shop_entitlements(db, int(owner["user_id"]))
    allowed = feature_is_allowed(entitlement, feature_code)
    return {
        "allowed": allowed,
        "feature": feature_code,
        "plan_code": entitlement["plan_code"],
        "plan_name": entitlement["plan_name"],
        "daily_ai_query_limit": entitlement["daily_ai_query_limit"],
        "status": entitlement["status"],
        "read_only": bool(entitlement.get("read_only", False)),
        "trial_ends_at": entitlement.get("trial_ends_at"),
        "upgrade_path": None if allowed else "/subscriptions",
    }
