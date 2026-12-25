"""Retail Mind owner subscriptions and Cashfree recurring billing."""
import base64
import calendar
import hashlib
import hmac
import json
import logging
import os
import re
import uuid
from datetime import datetime, timedelta, date
from datetime_utils import utc_now_naive
from decimal import Decimal
from zoneinfo import ZoneInfo
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from db import get_db
from models import User, ShopProfile
from security import owner_only
from subscription_entitlements import get_business_default_entitlement, get_shop_entitlements

logger = logging.getLogger(__name__)
router = APIRouter()
CASHFREE_API_VERSION = os.getenv("CASHFREE_API_VERSION", "2025-01-01")
SUBSCRIPTION_TERMS_VERSION = "retailmind-subscription-v1-2026-12-14"

PLANS = {
    "FREE": {"name": "Free Starter", "daily": 0},
    "BASIC": {"name": "Basic", "daily": 7},
    "PRO": {"name": "Pro", "daily": 25},
    "BUSINESS": {"name": "Business", "daily": 75},
}

class CreateSubscriptionBody(BaseModel):
    plan_code: str = Field(min_length=3, max_length=24)
    billing_interval: str = Field(default="MONTHLY", pattern="^(MONTHLY|YEARLY)$")
    terms_accepted: bool = False

    @field_validator("billing_interval", mode="before")
    @classmethod
    def _upper_interval(cls, value):
        return value.strip().upper() if isinstance(value, str) else value

def _shop_id(owner: dict) -> int:
    return int(owner["user_id"])

def _cashfree_config():
    app_id = (os.getenv("CASHFREE_APP_ID") or "").strip()
    secret = (os.getenv("CASHFREE_SECRET_KEY") or "").strip()
    env = (os.getenv("CASHFREE_ENV") or "sandbox").strip().lower()
    if not app_id or not secret:
        raise HTTPException(status_code=503, detail="Cashfree is not configured on the Retail Mind backend.")
    if env not in {"sandbox", "production"}:
        raise HTTPException(status_code=503, detail="CASHFREE_ENV must be sandbox or production.")
    base = "https://sandbox.cashfree.com/pg" if env == "sandbox" else "https://api.cashfree.com/pg"
    return app_id, secret, base

def _cashfree_headers(app_id, secret, idem=None):
    headers = {
        "accept": "application/json",
        "content-type": "application/json",
        "x-api-version": CASHFREE_API_VERSION,
        "x-client-id": app_id,
        "x-client-secret": secret,
    }
    if idem:
        headers["x-idempotency-key"] = idem
    return headers

async def _fetch_cashfree_subscription_status(
    client: httpx.AsyncClient,
    *,
    base: str,
    app_id: str,
    secret: str,
    cashfree_subscription_id: str,
) -> tuple[str, dict]:
    """Read Cashfree's authoritative state before deciding whether a mandate is reusable."""
    response = await client.get(
        f"{base}/subscriptions/{cashfree_subscription_id}",
        headers=_cashfree_headers(app_id, secret),
    )
    if response.status_code != 200:
        logger.error(
            "Cashfree subscription status fetch failed: subscription_id=%s status=%s body=%s",
            cashfree_subscription_id,
            response.status_code,
            response.text[:700],
        )
        raise HTTPException(status_code=502, detail={
            "code": "CASHFREE_SUBSCRIPTION_STATUS_UNCONFIRMED",
            "provider_status": response.status_code,
            "message": (
                "Retail Mind could not verify the existing Cashfree mandate. "
                "No new mandate was created. Refresh subscription status or contact support."
            ),
        })

    try:
        payload = response.json()
    except (ValueError, json.JSONDecodeError) as exc:
        logger.error(
            "Cashfree returned invalid subscription status JSON: subscription_id=%s",
            cashfree_subscription_id,
        )
        raise HTTPException(status_code=502, detail={
            "code": "CASHFREE_SUBSCRIPTION_STATUS_INVALID",
            "message": "Cashfree returned an invalid subscription status. No new mandate was created.",
        }) from exc

    provider_status = str(payload.get("subscription_status") or "").strip().upper()
    if not provider_status:
        logger.error(
            "Cashfree subscription response omitted subscription_status: subscription_id=%s",
            cashfree_subscription_id,
        )
        raise HTTPException(status_code=502, detail={
            "code": "CASHFREE_SUBSCRIPTION_STATUS_MISSING",
            "message": "Cashfree did not return the mandate status. No new mandate was created.",
        })
    return provider_status, payload


def _cashfree_authorization_status(payload: dict) -> str:
    """Read Cashfree auth status across the API and webhook payload spellings."""
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    details = (
        data.get("subscription_details")
        or data.get("subscription")
        or payload.get("subscription_details")
        or payload.get("subscription")
        or {}
    )
    sources = (payload, data, details)
    for source in sources:
        if not isinstance(source, dict):
            continue
        auth = (
            source.get("authorization_details")
            or source.get("authorisation_details")
            or source.get("authorization")
            or source.get("authorisation")
            or {}
        )
        if isinstance(auth, dict):
            value = (
                auth.get("authorization_status")
                or auth.get("authorisation_status")
                or auth.get("status")
            )
            if value:
                return str(value).strip().upper()
        value = source.get("authorization_status") or source.get("authorisation_status")
        if value:
            return str(value).strip().upper()
    return ""


def _cashfree_auth_succeeded(auth_status: str, subscription_status: str = "") -> bool:
    normalized_auth = str(auth_status or "").strip().upper()
    successful_auth = {
        "SUCCESS", "SUCCEEDED", "AUTHORIZED", "AUTHORISED", "ACTIVE", "APPROVED",
    }
    # An explicit failure must never be overridden by a conflicting or stale
    # provider subscription status.
    if normalized_auth and _cashfree_auth_failed(normalized_auth):
        return False
    return (
        normalized_auth in successful_auth
        or str(subscription_status or "").strip().upper() == "ACTIVE"
    )


def _cashfree_auth_failed(auth_status: str) -> bool:
    return str(auth_status or "").strip().upper() in {
        "FAILED", "FAILURE", "REJECTED", "DECLINED", "CANCELLED",
        "CANCELED", "EXPIRED", "AUTHORIZATION_FAILED", "AUTHENTICATION_FAILED",
    }


def _subscription_period_end(start: datetime, billing_interval: str) -> datetime:
    if str(billing_interval or "").upper() == "YEARLY":
        next_year = start.year + 1
        return start.replace(
            year=next_year,
            day=min(start.day, calendar.monthrange(next_year, start.month)[1]),
        )
    next_month = start.month + 1
    next_year = start.year + (1 if next_month > 12 else 0)
    next_month = 1 if next_month > 12 else next_month
    return start.replace(
        year=next_year,
        month=next_month,
        day=min(start.day, calendar.monthrange(next_year, next_month)[1]),
    )


def _record_subscription_authorization(
    db: Session,
    row,
    mandate_status: str,
) -> None:
    """Record mandate authorization without granting paid entitlements."""
    db.execute(text("""
        UPDATE rm_shop_subscriptions
        SET mandate_status=:mandate_status,
            updated_at=NOW()
        WHERE id=:id AND status IN ('CREATING','PENDING_AUTH')
    """), {
        "mandate_status": mandate_status or "AUTHORIZED",
        "id": row["id"],
    })


def _cashfree_payment_type(payment: dict, data: dict) -> str:
    """Return Cashfree's AUTH/CHARGE event subtype from either payload shape."""
    return str(
        data.get("payment_type") or payment.get("payment_type") or ""
    ).strip().upper()


def _cashfree_payment_success_details(
    payment: dict,
    data: dict,
    expected_amount_paise: int,
    expected_currency: str = "INR",
) -> tuple[str, int]:
    """Require a real CHARGE payment ID, expected amount and expected currency."""
    payment_id = (
        payment.get("cf_payment_id")
        or payment.get("payment_id")
        or data.get("cf_payment_id")
        or data.get("payment_id")
    )
    amount_raw = payment.get("payment_amount")
    if amount_raw is None:
        amount_raw = payment.get("amount")
    if amount_raw is None:
        amount_raw = data.get("payment_amount")
    if amount_raw is None:
        amount_raw = data.get("amount")
    currency_raw = payment.get("payment_currency") or data.get("payment_currency")
    payment_status = str(
        payment.get("payment_status") or data.get("payment_status") or ""
    ).strip().upper()

    payment_id = str(payment_id or "").strip()
    if not payment_id or amount_raw is None or not currency_raw:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "CASHFREE_PAYMENT_EVIDENCE_MISSING",
                "message": "The payment webhook did not contain a payment ID, amount, and currency. Paid access was not changed.",
            },
        )

    if payment_status != "SUCCESS":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "CASHFREE_PAYMENT_STATUS_NOT_SUCCESS",
                "message": "Cashfree has not confirmed a successful charge. Paid access was not changed.",
            },
        )

    try:
        amount = Decimal(str(amount_raw))
        amount_minor = amount * Decimal("100")
        if (
            not amount.is_finite()
            or amount <= 0
            or amount_minor != amount_minor.to_integral_value()
        ):
            raise ValueError("invalid payment amount")
        amount_paise = int(amount_minor)
    except (ArithmeticError, TypeError, ValueError):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "CASHFREE_PAYMENT_AMOUNT_INVALID",
                "message": "The payment webhook amount is invalid. Paid access was not changed.",
            },
        )

    expected = str(expected_currency or "INR").strip().upper()
    if currency_raw and str(currency_raw).strip().upper() != expected:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "CASHFREE_PAYMENT_CURRENCY_MISMATCH",
                "message": "The confirmed payment currency does not match the subscription currency. Paid access was not changed.",
            },
        )

    if amount_paise != int(expected_amount_paise):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "CASHFREE_PAYMENT_AMOUNT_MISMATCH",
                "message": "The confirmed payment does not match the subscription amount. Paid access was not changed.",
            },
        )
    return payment_id, amount_paise


def _cashfree_plan_id(plan_code: str, billing_interval: str, amount_paise: int) -> str:
    """Return a stable, price-versioned Cashfree plan identifier."""
    interval = "monthly" if billing_interval == "MONTHLY" else "yearly"
    return f"rm_{plan_code.strip().lower()}_{interval}_{int(amount_paise)}"


async def _ensure_cashfree_plan(
    client: httpx.AsyncClient,
    *,
    base: str,
    app_id: str,
    secret: str,
    plan_code: str,
    plan_name: str,
    billing_interval: str,
    amount_paise: int,
) -> str:
    """Create or safely reuse the provider plan required by CHANGE_PLAN.

    Create first with a deterministic idempotency key. This avoids making a
    Fetch Plan permission/lookup response a prerequisite for first-time plan
    creation. If Cashfree reports that the plan may already exist, fetch it
    and verify its amount, cadence and currency before reusing it.
    """
    amount = round(int(amount_paise) / 100, 2)
    plan_id = _cashfree_plan_id(plan_code, billing_interval, amount_paise)
    interval_type = "MONTH" if billing_interval == "MONTHLY" else "YEAR"
    request_id = str(uuid.uuid4())
    payload = {
        "plan_id": plan_id,
        "plan_name": f"Retail Mind {plan_name} {billing_interval.title()}",
        "plan_type": "PERIODIC",
        "plan_currency": "INR",
        "plan_recurring_amount": amount,
        "plan_max_amount": amount,
        "plan_max_cycles": 0,
        "plan_intervals": 1,
        "plan_interval_type": interval_type,
        "plan_note": f"Retail Mind {plan_name} subscription",
    }
    create_headers = _cashfree_headers(
        app_id,
        secret,
        f"rm-plan-{plan_id}",
    )
    create_headers["x-request-id"] = request_id

    try:
        created = await client.post(
            f"{base}/plans",
            headers=create_headers,
            json=payload,
        )
    except httpx.HTTPError as exc:
        logger.exception(
            "Cashfree plan create request failed: plan_id=%s request_id=%s",
            plan_id,
            request_id,
        )
        raise HTTPException(status_code=502, detail={
            "code": "CASHFREE_PLAN_CREATE_UNCONFIRMED",
            "request_id": request_id,
            "message": "Cashfree did not confirm the target recurring plan. Refresh subscription status before retrying.",
        }) from exc

    if created.status_code in (200, 201):
        try:
            response_data = created.json()
        except (ValueError, json.JSONDecodeError):
            response_data = {}
        returned_plan_id = str(response_data.get("plan_id") or plan_id)
        if returned_plan_id != plan_id:
            logger.error(
                "Cashfree returned unexpected plan ID: requested=%s returned=%s request_id=%s",
                plan_id,
                returned_plan_id,
                request_id,
            )
            raise HTTPException(status_code=502, detail={
                "code": "CASHFREE_PLAN_ID_MISMATCH",
                "request_id": request_id,
                "message": "Cashfree returned a different recurring plan ID. No plan change was applied.",
            })
        return plan_id

    # A duplicate plan ID or an idempotent replay can mean the plan already
    # exists. Fetch it only in that case, and verify its financial definition.
    try:
        verified = await client.get(
            f"{base}/plans/{plan_id}",
            headers={
                **_cashfree_headers(app_id, secret),
                "x-request-id": request_id,
            },
        )
    except httpx.HTTPError as exc:
        logger.exception(
            "Cashfree plan verification request failed: plan_id=%s create_status=%s request_id=%s",
            plan_id,
            created.status_code,
            request_id,
        )
        raise HTTPException(status_code=502, detail={
            "code": "CASHFREE_PLAN_VERIFY_UNCONFIRMED",
            "provider_status": created.status_code,
            "request_id": request_id,
            "message": "Cashfree could not confirm whether the recurring plan already exists. Refresh status before retrying.",
        }) from exc

    if verified.status_code == 200:
        try:
            existing = verified.json()
        except (ValueError, json.JSONDecodeError):
            existing = {}

        def _same_amount(value, expected):
            try:
                return Decimal(str(value)).quantize(Decimal("0.01")) == Decimal(
                    str(expected)
                ).quantize(Decimal("0.01"))
            except Exception:
                return False

        existing_plan_id = str(existing.get("plan_id") or "")
        try:
            existing_intervals = int(existing.get("plan_intervals") or 0)
        except (TypeError, ValueError, OverflowError):
            existing_intervals = -1
        existing_status = str(existing.get("plan_status") or "ACTIVE").upper()
        same_definition = (
            existing_plan_id == plan_id
            and existing_status == "ACTIVE"
            and str(existing.get("plan_type") or "").upper() == "PERIODIC"
            and str(existing.get("plan_currency") or "INR").upper() == "INR"
            and str(existing.get("plan_interval_type") or "").upper() == interval_type
            and existing_intervals == 1
            and _same_amount(existing.get("plan_recurring_amount"), amount)
            and _same_amount(existing.get("plan_max_amount"), amount)
        )
        if same_definition:
            return plan_id

        logger.error(
            "Cashfree plan definition mismatch: plan_id=%s request_id=%s provider_status=%s",
            plan_id,
            request_id,
            verified.status_code,
        )
        raise HTTPException(status_code=409, detail={
            "code": "CASHFREE_PLAN_DEFINITION_MISMATCH",
            "request_id": request_id,
            "message": "A recurring plan with this ID already exists but its amount or billing interval differs. Contact support; no plan change was applied.",
        })

    try:
        create_error = created.json()
    except (ValueError, json.JSONDecodeError):
        create_error = {}
    try:
        verify_error = verified.json()
    except (ValueError, json.JSONDecodeError):
        verify_error = {}

    provider_code = str(
        create_error.get("code")
        or create_error.get("type")
        or verify_error.get("code")
        or verify_error.get("type")
        or ""
    )[:80]
    logger.error(
        "Cashfree plan preparation failed: plan_id=%s create_status=%s verify_status=%s "
        "provider_code=%s request_id=%s create_body=%s verify_body=%s",
        plan_id,
        created.status_code,
        verified.status_code,
        provider_code,
        request_id,
        created.text[:500],
        verified.text[:500],
    )
    raise HTTPException(status_code=502, detail={
        "code": "CASHFREE_PLAN_PREPARATION_FAILED",
        "provider_status": created.status_code,
        "verification_status": verified.status_code,
        "provider_code": provider_code or None,
        "request_id": request_id,
        "message": (
            "Cashfree could not create or verify the target recurring plan. "
            "Check the Cashfree API credentials, environment and Subscriptions API access, "
            "then retry. No plan change was applied."
        ),
    })


def _plan_payload(row):
    return {
        "plan_code": row["plan_code"],
        "name": row["name"],
        "monthly_amount_paise": int(row["monthly_amount_paise"]),
        "yearly_amount_paise": int(row["yearly_amount_paise"]),
        "currency": "INR",
        "daily_ai_query_limit": int(row["daily_ai_query_limit"]),
        "features": [str(key).replace("_", " ").title() for key, enabled in (row["features"] or {}).items() if enabled],
        "recommended": row["plan_code"] == "PRO",
    }

@router.get("/api/billing/plans")
def get_billing_plans(db: Session = Depends(get_db), owner: dict = Depends(owner_only)):
    rows = db.execute(text("SELECT * FROM rm_subscription_plans WHERE is_active=TRUE ORDER BY CASE plan_code WHEN 'FREE' THEN 0 WHEN 'BASIC' THEN 1 WHEN 'PRO' THEN 2 ELSE 3 END")).mappings().all()
    return {"plans": [_plan_payload(row) for row in rows]}

@router.get("/api/billing/usage")
def get_ai_usage(db: Session = Depends(get_db), owner: dict = Depends(owner_only)):
    shop_id = _shop_id(owner)
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    entitlement = get_shop_entitlements(db, shop_id)
    plan_code = entitlement["plan_code"]
    plan_name = entitlement["plan_name"]
    limit = int(entitlement["daily_ai_query_limit"])
    usage = db.execute(text("SELECT used_count FROM rm_ai_daily_usage WHERE shop_id=:shop AND usage_date=:day"), {"shop": shop_id, "day": today}).first()
    used = int(usage[0]) if usage else 0
    return {
        "plan_code": plan_code,
        "plan_name": plan_name,
        "subscription_status": entitlement["status"],
        "status": entitlement["status"],
        "read_only": bool(entitlement.get("read_only", False)),
        "trial_started_at": entitlement.get("trial_started_at"),
        "trial_ends_at": entitlement.get("trial_ends_at"),
        "trial_day": entitlement.get("trial_day"),
        "trial_days_remaining": entitlement.get("trial_days_remaining"),
        "trial_reminder_due": bool(entitlement.get("trial_reminder_due", False)),
        "default_grant": bool(entitlement.get("default_grant", False)),
        "usage": {
            "daily_limit": limit, "used": used,
            "remaining": max(0, limit-used),
            "resets_at": datetime.combine(today + timedelta(days=1), datetime.min.time()).replace(tzinfo=ZoneInfo("Asia/Kolkata")).isoformat(),
        },
    }

@router.get("/api/billing/entitlements")
def get_entitlements(db: Session = Depends(get_db), owner: dict = Depends(owner_only)):
    entitlement = get_shop_entitlements(db, _shop_id(owner))
    return {
        "plan_code": entitlement["plan_code"],
        "plan_name": entitlement["plan_name"],
        "features": entitlement["features"],
        "daily_ai_query_limit": entitlement["daily_ai_query_limit"],
        "status": entitlement["status"],
        "read_only": bool(entitlement.get("read_only", False)),
        "trial_started_at": entitlement.get("trial_started_at"),
        "trial_ends_at": entitlement.get("trial_ends_at"),
        "trial_day": entitlement.get("trial_day"),
        "trial_days_remaining": entitlement.get("trial_days_remaining"),
        "trial_reminder_due": bool(entitlement.get("trial_reminder_due", False)),
        "default_grant": bool(entitlement.get("default_grant", False)),
    }

@router.get("/api/billing/subscriptions/current")
def get_current_subscription(db: Session = Depends(get_db), owner: dict = Depends(owner_only)):
    shop_id = _shop_id(owner)
    entitlement = get_shop_entitlements(db, shop_id)
    default_entitlement = get_business_default_entitlement(db, shop_id)
    if default_entitlement:
        return {
            "plan_code": "BUSINESS",
            "plan_name": default_entitlement["plan_name"],
            "status": "ACTIVE",
            "billing_interval": "DEFAULT",
            "amount_paise": 0,
            "daily_ai_query_limit": default_entitlement["daily_ai_query_limit"],
            "default_grant": True,
            "current_period_start": None,
            "current_period_end": None,
            "cancel_at_period_end": False,
            "subscription_session_id": None,
        }
    row = db.execute(text("""
        SELECT s.*, p.name AS plan_name, p.daily_ai_query_limit
        FROM rm_shop_subscriptions s JOIN rm_subscription_plans p ON p.plan_code=s.plan_code
        WHERE s.shop_id=:shop ORDER BY s.created_at DESC LIMIT 1
    """), {"shop": shop_id}).mappings().first()
    trial_fields = {
        "account_state": entitlement["status"],
        "read_only": bool(entitlement.get("read_only", False)),
        "trial_started_at": entitlement.get("trial_started_at"),
        "trial_ends_at": entitlement.get("trial_ends_at"),
        "trial_day": entitlement.get("trial_day"),
        "trial_days_remaining": entitlement.get("trial_days_remaining"),
        "trial_reminder_due": bool(entitlement.get("trial_reminder_due", False)),
    }
    if not row:
        return {
            "plan_code": entitlement["plan_code"],
            "plan_name": entitlement["plan_name"],
            "status": entitlement["status"],
            "account_state": entitlement["status"],
            "daily_ai_query_limit": entitlement["daily_ai_query_limit"],
            "cancel_at_period_end": False,
            "subscription_session_id": None,
            **trial_fields,
        }
    result = {
        k: (v.isoformat() if isinstance(v, datetime) else v)
        for k, v in dict(row).items()
        if k != "subscription_session_id"
    }
    result["subscription_session_id"] = None
    result.update(trial_fields)
    return result

@router.post("/api/billing/subscriptions")
async def create_subscription(body: CreateSubscriptionBody, db: Session = Depends(get_db), owner: dict = Depends(owner_only)):
    shop_id = _shop_id(owner)
    code = body.plan_code.strip().upper()
    if code not in {"BASIC", "PRO", "BUSINESS"}:
        raise HTTPException(status_code=400, detail="Choose a paid Retail Mind plan.")

    # Resolve an explicitly granted Business entitlement BEFORE looking up
    # the paid catalog row. A default grant must never fall through to Cashfree
    # simply because the paid Business plan is disabled or has no checkout price.
    default_entitlement = get_business_default_entitlement(db, shop_id)
    if default_entitlement:
        if code == "BUSINESS":
            return {
                "success": True,
                "plan_changed": False,
                "requires_checkout": False,
                "plan_code": "BUSINESS",
                "status": "ACTIVE",
                "default_grant": True,
                "message": "Business access is already enabled for this owner. No payment or recurring mandate is required.",
            }
        raise HTTPException(status_code=409, detail={
            "code": "BUSINESS_DEFAULT_GRANT_ACTIVE",
            "current_plan": "BUSINESS",
            "message": "Business access is already enabled for this owner. No lower-tier checkout is required.",
        })
    current_entitlement = get_shop_entitlements(db, shop_id)
    if current_entitlement["status"] == "FREE_TRIAL":
        raise HTTPException(status_code=409, detail={
            "code": "TRIAL_ACTIVE",
            "status": "FREE_TRIAL",
            "trial_ends_at": current_entitlement.get("trial_ends_at"),
            "message": "Your seven-day free trial is active. No checkout or recurring mandate can be started until it ends.",
        })
    if body.terms_accepted is not True:
        raise HTTPException(status_code=400, detail={
            "code": "SUBSCRIPTION_TERMS_REQUIRED",
            "message": "Review the plan price, recurring renewal terms and cancellation process, then explicitly accept before starting checkout.",
        })

    plan = db.execute(text("SELECT * FROM rm_subscription_plans WHERE plan_code=:code AND is_active=TRUE"), {"code": code}).mappings().first()
    if not plan:
        raise HTTPException(status_code=404, detail="Plan not found.")
    amount = int(plan["monthly_amount_paise"] if body.billing_interval == "MONTHLY" else plan["yearly_amount_paise"])
    if amount <= 0:
        raise HTTPException(status_code=400, detail="This plan cannot be billed.")
    # Serialize checkout creation per shop to prevent duplicate Cashfree mandates.
    db.execute(text("SELECT pg_advisory_xact_lock(:shop_lock)"), {"shop_lock": shop_id})

    active = db.execute(text("""
        SELECT id, status, plan_code, billing_interval, amount_paise,
               cashfree_subscription_id, cancel_at_period_end, current_period_end
        FROM rm_shop_subscriptions
        WHERE shop_id=:shop
          AND status IN ('ACTIVE','GRACE_PERIOD')
          AND (
              current_period_end IS NULL
              OR current_period_end >= NOW()
              OR (status='GRACE_PERIOD' AND grace_period_end >= NOW())
          )
        ORDER BY created_at DESC, id DESC
        LIMIT 1
    """), {"shop": shop_id}).mappings().first()
    # Cashfree's CANCEL action can leave the local paid-through entitlement
    # active while the provider mandate itself is already terminal. Never call
    # ACTIVATE on a cancelled mandate. Fetch the provider state and, only for a
    # confirmed terminal mandate, fall through to a fresh authorization checkout.
    replacing_cancelled_subscription = None
    if active and bool(active["cancel_at_period_end"]):
        old_subscription_id = int(active["id"])
        old_cashfree_id = str(active["cashfree_subscription_id"] or "").strip()
        old_period_end = active["current_period_end"]
        if not old_period_end:
            raise HTTPException(status_code=409, detail={
                "code": "SUBSCRIPTION_PERIOD_END_UNKNOWN",
                "subscription_id": old_subscription_id,
                "current_plan": str(active["plan_code"] or "").upper(),
                "message": "The current paid-through date is unavailable. Contact support to reconcile this subscription before starting another mandate.",
            })
        if not old_cashfree_id:
            raise HTTPException(status_code=409, detail={
                "code": "SUBSCRIPTION_MANDATE_MISSING",
                "subscription_id": old_subscription_id,
                "message": "The previous Cashfree mandate cannot be verified. No replacement mandate was created.",
            })

        app_id, secret, base = _cashfree_config()
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                provider_status, _provider_subscription = await _fetch_cashfree_subscription_status(
                    client,
                    base=base,
                    app_id=app_id,
                    secret=secret,
                    cashfree_subscription_id=old_cashfree_id,
                )
        except HTTPException:
            raise
        except httpx.HTTPError as exc:
            logger.exception(
                "Cashfree mandate status could not be fetched: shop_id=%s subscription_id=%s",
                shop_id,
                old_subscription_id,
            )
            raise HTTPException(status_code=502, detail={
                "code": "CASHFREE_SUBSCRIPTION_STATUS_UNCONFIRMED",
                "message": "Retail Mind could not verify the old Cashfree mandate. No replacement mandate was created. Refresh status or contact support.",
            }) from exc

        terminal_statuses = {"CANCELLED", "CANCELED", "COMPLETED", "EXPIRED"}
        if provider_status in terminal_statuses:
            replacing_cancelled_subscription = {
                "id": old_subscription_id,
                "plan_code": str(active["plan_code"] or "").upper(),
                "current_period_end": old_period_end,
                "cashfree_status": provider_status,
            }
            logger.info(
                "CANCELLED_MANDATE_REPLACEMENT_CHECKOUT shop_id=%s old_subscription_id=%s provider_status=%s",
                shop_id,
                old_subscription_id,
                provider_status,
            )
            # Keep the old ACTIVE row and its paid-through entitlement intact.
            # The new PENDING_AUTH row becomes authoritative only after Cashfree
            # confirms the replacement authorization/payment.
            active = None
        else:
            # An ACTIVE/PAUSED/unknown mandate may still be capable of debiting.
            # Fail closed instead of creating a second recurring mandate.
            raise HTTPException(status_code=409, detail={
                "code": "CASHFREE_MANDATE_NOT_TERMINAL",
                "subscription_id": old_subscription_id,
                "provider_status": provider_status,
                "message": (
                    "Cashfree still reports the previous mandate as active or resumable. "
                    "To prevent duplicate recurring debits, Retail Mind has not created another mandate. "
                    "Refresh status or contact support."
                ),
            })

    if active:
        subscription_id = int(active["id"])
        current_status = str(active["status"] or "").upper()
        cashfree_subscription_id = str(active["cashfree_subscription_id"] or "").strip()
        current_plan = str(active["plan_code"] or "").upper()
        current_interval = str(active["billing_interval"] or "MONTHLY").upper()

        if current_status != "ACTIVE":
            raise HTTPException(status_code=409, detail={
                "code": "SUBSCRIPTION_NOT_CHANGEABLE",
                "subscription_id": subscription_id,
                "current_status": current_status,
                "message": "This subscription is in a payment grace period. Resolve the pending payment before changing plans.",
            })
        if not cashfree_subscription_id:
            raise HTTPException(status_code=409, detail={
                "code": "SUBSCRIPTION_MANDATE_MISSING",
                "subscription_id": subscription_id,
                "message": "The active subscription has no linked Cashfree mandate. Contact support so it can be reconciled safely.",
            })
        if current_plan == code and current_interval == body.billing_interval:
            raise HTTPException(status_code=409, detail={
                "code": "PLAN_ALREADY_ACTIVE",
                "subscription_id": subscription_id,
                "current_plan": current_plan,
                "message": "This plan is already active on your shop.",
            })

        app_id, secret, base = _cashfree_config()
        try:
            async with httpx.AsyncClient(timeout=25) as client:
                target_plan_id = await _ensure_cashfree_plan(
                    client,
                    base=base,
                    app_id=app_id,
                    secret=secret,
                    plan_code=code,
                    plan_name=str(plan["name"]),
                    billing_interval=body.billing_interval,
                    amount_paise=amount,
                )
                change_response = await client.post(
                    f"{base}/subscriptions/{cashfree_subscription_id}/manage",
                    headers=_cashfree_headers(
                        app_id,
                        secret,
                        f"rm-change-plan-{subscription_id}-{target_plan_id}",
                    ),
                    json={
                        "subscription_id": cashfree_subscription_id,
                        "action": "CHANGE_PLAN",
                        "action_details": {"plan_id": target_plan_id},
                    },
                )

            if change_response.status_code not in (200, 201):
                logger.error(
                    "Cashfree plan change failed: subscription_id=%s target_plan=%s status=%s body=%s",
                    subscription_id, target_plan_id, change_response.status_code,
                    change_response.text[:700],
                )
                raise HTTPException(status_code=502, detail={
                    "code": "CASHFREE_PLAN_CHANGE_FAILED",
                    "message": "Cashfree could not change the existing mandate. Your current subscription has been left unchanged. Please retry or contact support.",
                })

            db.execute(text("""
                UPDATE rm_shop_subscriptions
                SET plan_code=:plan,
                    billing_interval=:interval,
                    amount_paise=:amount,
                    terms_accepted_at=NOW(),
                    terms_version=:terms_version,
                    updated_at=NOW()
                WHERE id=:id AND shop_id=:shop AND status='ACTIVE'
                  AND cancel_at_period_end=FALSE
            """), {
                "plan": code,
                "interval": body.billing_interval,
                "amount": amount,
                "terms_version": SUBSCRIPTION_TERMS_VERSION,
                "id": subscription_id,
                "shop": shop_id,
            })
            db.commit()
        except HTTPException:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            logger.exception(
                "Cashfree plan upgrade failed: shop_id=%s subscription_id=%s",
                shop_id,
                subscription_id,
            )
            raise HTTPException(status_code=502, detail={
                "code": "CASHFREE_PLAN_CHANGE_UNCONFIRMED",
                "message": "Cashfree could not confirm the plan change. Your current subscription was not changed. Refresh status before retrying.",
            }) from exc
        return {
            "success": True,
            "plan_changed": True,
            "requires_checkout": False,
            "subscription_id": cashfree_subscription_id,
            "subscription_record_id": subscription_id,
            "plan_code": code,
            "billing_interval": body.billing_interval,
            "amount_paise": amount,
            "status": "ACTIVE",
            "message": "Your existing recurring subscription has been changed. No second mandate was created.",
        }

    pending_rows = db.execute(text("""
        SELECT id, status, cashfree_subscription_id, created_at
        FROM rm_shop_subscriptions
        WHERE shop_id=:shop AND status IN ('CREATING','PENDING_AUTH')
        ORDER BY created_at DESC, id DESC
    """), {"shop": shop_id}).mappings().all()

    # Resolve abandoned checkouts conservatively. Never expire a recent CREATING row,
    # and never mark a remote Cashfree mandate cancelled until Cashfree confirms it.
    pending_app_id = pending_secret = pending_base = None
    for pending in pending_rows:
        if pending["status"] == "CREATING":
            stale = db.execute(text("""
                UPDATE rm_shop_subscriptions
                SET status='CREATE_FAILED', updated_at=NOW()
                WHERE id=:id AND status='CREATING'
                  AND created_at < NOW() - INTERVAL '10 minutes'
            """), {"id": pending["id"]})
            # Keep the transaction-scoped advisory lock until the new CREATING row is inserted.
            if getattr(stale, "rowcount", 0) == 0:
                raise HTTPException(status_code=409, detail={
                    "code": "CHECKOUT_CREATION_IN_PROGRESS",
                    "subscription_id": int(pending["id"]),
                    "message": "A subscription checkout is currently being created. Please wait a minute and retry.",
                })
            continue

        cashfree_id = pending["cashfree_subscription_id"]
        if not cashfree_id:
            db.execute(text("""
                UPDATE rm_shop_subscriptions
                SET status='CANCELLED', cancelled_at=NOW(), updated_at=NOW()
                WHERE id=:id AND status='PENDING_AUTH'
            """), {"id": pending["id"]})
            # Do not commit here: the advisory lock must cover all pending cleanup.
            continue

        if pending_app_id is None:
            pending_app_id, pending_secret, pending_base = _cashfree_config()
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                cancel_response = await client.post(
                    f"{pending_base}/subscriptions/{cashfree_id}/manage",
                    headers=_cashfree_headers(
                        pending_app_id, pending_secret,
                        f"rm-retry-cancel-{pending['id']}",
                    ),
                    json={"subscription_id": cashfree_id, "action": "CANCEL"},
                )
            if cancel_response.status_code not in (200, 201):
                logger.warning(
                    "Could not cancel previous pending Cashfree subscription %s: %s %s",
                    cashfree_id, cancel_response.status_code, cancel_response.text[:500],
                )
                raise HTTPException(status_code=409, detail={
                    "code": "PENDING_CASHFREE_CHECKOUT",
                    "subscription_id": int(pending["id"]),
                    "message": "A previous checkout is still pending with Cashfree. Open or cancel that checkout before starting another plan.",
                })
            db.execute(text("""
                UPDATE rm_shop_subscriptions
                SET status='CANCELLED', cancelled_at=NOW(), updated_at=NOW()
                WHERE id=:id AND status='PENDING_AUTH'
            """), {"id": pending["id"]})
            # Do not commit here: keep the per-shop advisory lock until the new checkout row exists.
        except HTTPException:
            raise
        except Exception:
            db.rollback()
            logger.exception("Failed to cancel abandoned pending subscription %s", pending["id"])
            raise HTTPException(status_code=503, detail="Could not safely close the previous pending checkout. Please retry shortly.")

    user = db.query(User).filter(User.id == shop_id, User.user_type == "OWNER", User.is_active == True).first()
    profile = db.query(ShopProfile).filter(ShopProfile.shop_id == shop_id).first()
    if not user:
        raise HTTPException(status_code=403, detail="Only an active shop owner can subscribe.")
    phone = (getattr(profile, "phone", None) or getattr(profile, "contact_person_phone", None) or "").strip()
    digits = re.sub(r"\D", "", phone)
    if len(digits) < 10 or len(digits) > 15:
        raise HTTPException(status_code=422, detail="Add a valid shop contact phone number in Shop Profile before subscribing.")
    app_id, secret, base = _cashfree_config()
    local_id = str(uuid.uuid4())
    local_sub_id = f"rm_{shop_id}_{local_id.replace('-', '')[:20]}"
    db.execute(text("""
        INSERT INTO rm_shop_subscriptions
          (shop_id,plan_code,billing_interval,amount_paise,status,cashfree_subscription_id,terms_accepted_at,terms_version,created_at,updated_at)
        VALUES (:shop,:plan,:interval,:amount,'CREATING',:cfid,NOW(),:terms_version,NOW(),NOW())
    """), {"shop":shop_id,"plan":code,"interval":body.billing_interval,"amount":amount,"cfid":local_sub_id,"terms_version":SUBSCRIPTION_TERMS_VERSION})
    db.commit()
    amount_rupees = amount / 100
    plan_interval = "MONTH" if body.billing_interval == "MONTHLY" else "YEAR"
    auth_amount = float(os.getenv("CASHFREE_AUTHORIZATION_AMOUNT", "1"))
    payload = {
        "subscription_id": local_sub_id,
        "customer_details": {"customer_name": user.user_name[:100], "customer_email": user.email, "customer_phone": digits[-10:]},
        "plan_details": {
            "plan_name": f"Retail Mind {plan['name']} {body.billing_interval.title()}",
            "plan_type": "PERIODIC",
            "plan_currency": "INR",
            "plan_amount": amount_rupees,
            "plan_max_amount": amount_rupees,
            "plan_max_cycles": 0,
            "plan_interval_type": plan_interval,
            "plan_intervals": 1,
            "plan_note": f"Retail Mind {plan['name']} subscription",
        },
        "authorization_details": {"authorization_amount": auth_amount, "authorization_amount_refund": True},
        "subscription_tags": {"shop_id": str(shop_id), "plan_code": code, "billing_interval": body.billing_interval},
    }
    return_url = (os.getenv("CASHFREE_SUBSCRIPTION_RETURN_URL") or "").strip()
    if return_url:
        payload["subscription_meta"] = {"return_url": return_url}
    try:
        async with httpx.AsyncClient(timeout=25) as client:
            response = await client.post(f"{base}/subscriptions", headers=_cashfree_headers(app_id, secret, f"rm-create-{local_id}"), json=payload)
        if response.status_code not in (200, 201):
            logger.error("Cashfree create subscription failed: status=%s body=%s", response.status_code, response.text[:1000])
            db.execute(text("UPDATE rm_shop_subscriptions SET status='CREATE_FAILED',updated_at=NOW() WHERE cashfree_subscription_id=:id"), {"id":local_sub_id})
            db.commit()
            raise HTTPException(status_code=502, detail="Cashfree could not create the subscription. Check backend Cashfree configuration and account permissions.")
        data = response.json()
        session_id = data.get("subscription_session_id")
        cf_id = data.get("subscription_id") or local_sub_id
        if not session_id:
            # Cashfree returned no session. Keep the CREATING row for reconciliation:
            # the provider may already have opened a mandate despite the missing token.
            logger.error(
                "Cashfree created subscription without checkout session: shop_id=%s subscription_id=%s",
                shop_id, cf_id,
            )
            raise HTTPException(
                status_code=502,
                detail={
                    "code": "CASHFREE_SESSION_MISSING",
                    "message": "Cashfree did not return a checkout session. This attempt is held for reconciliation to prevent duplicate mandates. Please contact support.",
                },
            )
        db.execute(text("UPDATE rm_shop_subscriptions SET status='PENDING_AUTH',subscription_session_id=:session,cashfree_subscription_id=:cfid,updated_at=NOW() WHERE cashfree_subscription_id=:old"), {"session":session_id,"cfid":cf_id,"old":local_sub_id})
        db.commit()
        checkout_result = {
            "subscription_id": cf_id,
            "subscription_session_id": session_id,
            "environment": os.getenv("CASHFREE_ENV", "sandbox").lower(),
            "status": "PENDING_AUTH",
        }
        if replacing_cancelled_subscription:
            checkout_result.update({
                "replacement_for_cancelled_subscription": True,
                "previous_subscription_record_id": replacing_cancelled_subscription["id"],
                "previous_plan_access_until": (
                    replacing_cancelled_subscription["current_period_end"].isoformat()
                    if isinstance(replacing_cancelled_subscription["current_period_end"], datetime)
                    else str(replacing_cancelled_subscription["current_period_end"])
                ),
            })
        return checkout_result
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        # Do not mark an ambiguous network timeout as CREATE_FAILED: Cashfree may
        # have accepted the request even if Retail Mind never received its reply.
        # The CREATING row deliberately blocks a second mandate until reconciled.
        logger.exception(
            "Cashfree subscription creation outcome is unknown; reconciliation required: shop_id=%s subscription_id=%s",
            shop_id, local_sub_id,
        )
        raise HTTPException(
            status_code=502,
            detail={
                "code": "CASHFREE_CHECKOUT_OUTCOME_UNKNOWN",
                "message": "We could not confirm whether Cashfree created this checkout. To avoid duplicate recurring payments, this attempt is held for reconciliation. Please contact support before retrying.",
            },
        )

class ReconcileSubscriptionBody(BaseModel):
    subscription_id: Optional[str] = Field(default=None, max_length=250)


@router.post("/api/billing/subscriptions/reconcile")
async def reconcile_pending_subscription(
    body: ReconcileSubscriptionBody,
    db: Session = Depends(get_db),
    owner: dict = Depends(owner_only),
):
    """Reconcile the owner's pending checkout against Cashfree's authoritative status."""
    shop_id = _shop_id(owner)
    requested_id = str(body.subscription_id or "").strip()
    if requested_id:
        row = db.execute(text("""
            SELECT *
            FROM rm_shop_subscriptions
            WHERE shop_id=:shop AND cashfree_subscription_id=:cashfree_id
            ORDER BY created_at DESC, id DESC
            LIMIT 1
        """), {"shop": shop_id, "cashfree_id": requested_id}).mappings().first()
    else:
        row = db.execute(text("""
            SELECT *
            FROM rm_shop_subscriptions
            WHERE shop_id=:shop AND status='PENDING_AUTH'
            ORDER BY created_at DESC, id DESC
            LIMIT 1
        """), {"shop": shop_id}).mappings().first()

    if not row:
        return {
            "success": True,
            "reconciled": False,
            "status": "NO_PENDING_CHECKOUT",
            "message": "There is no pending Cashfree checkout to reconcile.",
        }

    local_status = str(row["status"] or "").upper()
    cashfree_id = str(row["cashfree_subscription_id"] or "").strip()
    if local_status == "ACTIVE":
        return {
            "success": True,
            "reconciled": False,
            "status": "ACTIVE",
            "plan_code": row["plan_code"],
        }
    if local_status != "PENDING_AUTH" or not cashfree_id:
        return {
            "success": True,
            "reconciled": False,
            "status": local_status or "UNKNOWN",
            "message": "The checkout is not ready for Cashfree status reconciliation.",
        }

    app_id, secret, base = _cashfree_config()
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            provider_status, provider_payload = await _fetch_cashfree_subscription_status(
                client,
                base=base,
                app_id=app_id,
                secret=secret,
                cashfree_subscription_id=cashfree_id,
            )
    except HTTPException:
        raise
    except httpx.HTTPError as exc:
        logger.exception(
            "Cashfree pending subscription reconciliation failed: shop_id=%s subscription_record_id=%s",
            shop_id,
            row["id"],
        )
        raise HTTPException(
            status_code=502,
            detail={
                "code": "CASHFREE_SUBSCRIPTION_STATUS_UNCONFIRMED",
                "message": "Retail Mind could not verify the Cashfree authorization yet. Your plan was not changed. Please retry status refresh.",
            },
        ) from exc

    auth_status = _cashfree_authorization_status(provider_payload)
    now = utc_now_naive()
    if _cashfree_auth_succeeded(auth_status, provider_status):
        _record_subscription_authorization(
            db,
            row,
            auth_status or "AUTHORIZED",
        )
        db.commit()
        logger.info(
            "CASHFREE_SUBSCRIPTION_MANDATE_AUTHORIZED_WAITING_FOR_PAYMENT shop_id=%s subscription_record_id=%s provider_status=%s auth_status=%s source=reconciliation",
            shop_id,
            row["id"],
            provider_status,
            auth_status or "UNKNOWN",
        )
        return {
            "success": True,
            "reconciled": True,
            "status": "PENDING_AUTH",
            "plan_code": row["plan_code"],
            "mandate_status": auth_status or "AUTHORIZED",
            "message": "Cashfree confirmed the mandate authorization. Paid features will activate only after the first subscription payment is confirmed.",
        }

    terminal_provider_statuses = {"CANCELLED", "CANCELED", "COMPLETED", "EXPIRED"}
    if provider_status in terminal_provider_statuses:
        db.execute(text("""
            UPDATE rm_shop_subscriptions
            SET status='CANCELLED',
                mandate_status=:mandate_status,
                cancelled_at=COALESCE(cancelled_at,:now),
                updated_at=NOW()
            WHERE id=:id AND shop_id=:shop AND status='PENDING_AUTH'
        """), {
            "mandate_status": auth_status or provider_status,
            "now": now,
            "id": row["id"],
            "shop": shop_id,
        })
        db.commit()
        return {
            "success": True,
            "reconciled": True,
            "status": "CANCELLED",
            "plan_code": row["plan_code"],
            "mandate_status": auth_status or provider_status,
            "message": "Cashfree reports that this checkout is no longer active. You can select a plan to start a new checkout.",
        }

    if _cashfree_auth_failed(auth_status):
        db.execute(text("""
            UPDATE rm_shop_subscriptions
            SET status='PAYMENT_FAILED', mandate_status=:mandate_status,
                grace_period_end=NULL, updated_at=NOW()
            WHERE id=:id AND shop_id=:shop AND status='PENDING_AUTH'
        """), {
            "mandate_status": auth_status,
            "id": row["id"],
            "shop": shop_id,
        })
        db.commit()
        return {
            "success": True,
            "reconciled": True,
            "status": "PAYMENT_FAILED",
            "plan_code": row["plan_code"],
            "mandate_status": auth_status,
            "message": "Cashfree did not authorize this mandate. You can retry checkout.",
        }

    if auth_status:
        db.execute(text("""
            UPDATE rm_shop_subscriptions
            SET mandate_status=:mandate_status, updated_at=NOW()
            WHERE id=:id AND shop_id=:shop AND status='PENDING_AUTH'
        """), {
            "mandate_status": auth_status,
            "id": row["id"],
            "shop": shop_id,
        })
        db.commit()
    return {
        "success": True,
        "reconciled": False,
        "status": "PENDING_AUTH",
        "provider_status": provider_status,
        "mandate_status": auth_status or "PENDING",
        "plan_code": row["plan_code"],
        "message": "Cashfree has not confirmed authorization yet. Complete the mandate approval or refresh again shortly.",
    }


@router.post("/api/billing/subscriptions/{subscription_id}/cancel")
async def cancel_subscription(subscription_id: int, db: Session = Depends(get_db), owner: dict = Depends(owner_only)):
    shop_id = _shop_id(owner)
    row = db.execute(text("SELECT * FROM rm_shop_subscriptions WHERE id=:id AND shop_id=:shop"), {"id":subscription_id,"shop":shop_id}).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Subscription not found.")
    if not row["cashfree_subscription_id"]:
        raise HTTPException(status_code=409, detail="This subscription has no Cashfree mandate to cancel.")
    app_id, secret, base = _cashfree_config()
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(f"{base}/subscriptions/{row['cashfree_subscription_id']}/manage", headers=_cashfree_headers(app_id,secret,f"rm-cancel-{row['id']}"), json={"subscription_id":row["cashfree_subscription_id"],"action":"CANCEL"})
        if response.status_code not in (200,201):
            raise HTTPException(status_code=502, detail="Cashfree could not cancel the mandate. Please retry or contact support.")
        db.execute(text("UPDATE rm_shop_subscriptions SET cancel_at_period_end=TRUE,updated_at=NOW() WHERE id=:id"), {"id":subscription_id})
        db.commit()
        return {"success": True, "message": "Cancellation requested. Access remains until the paid period ends."}
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.exception("Cashfree cancellation failed")
        raise HTTPException(status_code=502, detail="Unable to cancel the Cashfree subscription.")

def _cashfree_webhook_signing_secret() -> str:
    """Return a dedicated webhook override or Cashfree's API secret.

    Cashfree's documented signature-verification flow uses the merchant secret
    key. A separate webhook secret may be configured as an override, but the
    standard CASHFREE_SECRET_KEY remains a valid fallback.
    """
    return (
        os.getenv("CASHFREE_WEBHOOK_SECRET")
        or os.getenv("CASHFREE_SECRET_KEY")
        or ""
    ).strip()


def _cashfree_subscription_webhook_event_key(payload: dict, event_type: str, raw: bytes) -> str:
    """Build a durable event key from signed provider payload data.

    Never trust a caller-supplied idempotency header as the event identity: a
    client could change that header on every replay. Prefer Cashfree's event
    identifier, then the payment-attempt identifier, and finally the exact
    signed raw-body digest for subscription events without a provider event ID.
    """
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    details = (
        data.get("subscription_details")
        or data.get("subscription")
        or payload.get("subscription_details")
        or {}
    )
    payment = (
        data.get("payment_details")
        or data.get("payment")
        or payload.get("payment_details")
        or {}
    )
    if not isinstance(details, dict):
        details = {}
    if not isinstance(payment, dict):
        payment = {}

    provider_event_id = (
        payload.get("event_id")
        or payload.get("cf_event_id")
        or payload.get("eventId")
        or data.get("event_id")
        or data.get("cf_event_id")
    )
    payment_attempt_id = (
        payment.get("cf_payment_id")
        or payment.get("payment_id")
        or data.get("cf_payment_id")
        or data.get("payment_id")
    )

    if provider_event_id:
        identity = "event:" + str(provider_event_id).strip()
    elif payment_attempt_id:
        # Keep distinct event types for the same payment attempt distinct.
        identity = "payment:" + str(payment_attempt_id).strip()
    else:
        identity = "body:" + hashlib.sha256(raw).hexdigest()

    material = f"cashfree-subscription:v1:{event_type}:{identity}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()


@router.post("/api/billing/cashfree/webhook")
async def cashfree_subscription_webhook(request: Request, db: Session = Depends(get_db)):
    raw = await request.body()
    signature = request.headers.get("x-webhook-signature", "")
    timestamp = request.headers.get("x-webhook-timestamp", "")
    # Prefer a separately provisioned webhook secret; Cashfree's standard
    # verification flow also supports the merchant API secret as fallback.
    secret = _cashfree_webhook_signing_secret()
    if not secret or not signature or not timestamp:
        raise HTTPException(status_code=401, detail="Invalid webhook signature.")
    expected = base64.b64encode(
        hmac.new(secret.encode(), (timestamp + raw.decode("utf-8")).encode(), hashlib.sha256).digest()
    ).decode()
    try:
        supplied_signature = signature.encode("ascii")
    except UnicodeEncodeError:
        raise HTTPException(status_code=401, detail="Invalid webhook signature.")
    if not hmac.compare_digest(expected.encode("ascii"), supplied_signature):
        raise HTTPException(status_code=401, detail="Invalid webhook signature.")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid webhook payload.")

    event_type = str(payload.get("type") or payload.get("event_type") or "UNKNOWN").strip().upper()
    event_key = _cashfree_subscription_webhook_event_key(payload, event_type, raw)
    inserted = db.execute(text("""
        INSERT INTO rm_subscription_webhook_events(event_key,event_type,payload)
        VALUES(:key,:type,CAST(:payload AS jsonb)) ON CONFLICT(event_key) DO NOTHING RETURNING id
    """), {"key": event_key, "type": event_type, "payload": json.dumps(payload)}).first()
    if not inserted:
        db.commit()
        return {"success": True, "duplicate": True}

    data = payload.get("data") or {}
    details = (
        data.get("subscription_details")
        or data.get("subscription")
        or payload.get("subscription_details")
        or {}
    )
    payment = data.get("payment_details") or data.get("payment") or {}
    cf_id = (
        details.get("subscription_id")
        or data.get("subscription_id")
        or details.get("cf_subscription_id")
        or data.get("cf_subscription_id")
    )
    if cf_id:
        row = db.execute(text("""
            SELECT * FROM rm_shop_subscriptions
            WHERE cashfree_subscription_id=:id
            FOR UPDATE
        """), {"id": str(cf_id)}).mappings().first()
    else:
        row = None

    if not row:
        logger.warning(
            "CASHFREE_SUBSCRIPTION_WEBHOOK_UNMATCHED event_type=%s event_key=%s subscription_id=%s",
            event_type,
            event_key,
            str(cf_id or "")[:120],
        )
    else:
        now = utc_now_naive()
        auth_status = _cashfree_authorization_status({
            "data": data,
            "subscription_details": details,
        })
        provider_subscription_status = str(
            details.get("subscription_status")
            or data.get("subscription_status")
            or ""
        ).strip().upper()

        if event_type == "SUBSCRIPTION_AUTH_STATUS":
            normalized_auth = auth_status or "PENDING"
            if _cashfree_auth_succeeded(normalized_auth, provider_subscription_status):
                _record_subscription_authorization(
                    db,
                    row,
                    normalized_auth if normalized_auth != "ACTIVE" else "AUTHORIZED",
                )
                logger.info(
                    "CASHFREE_SUBSCRIPTION_MANDATE_AUTHORIZED_WAITING_FOR_PAYMENT shop_id=%s subscription_record_id=%s event_type=%s auth_status=%s",
                    row["shop_id"],
                    row["id"],
                    event_type,
                    normalized_auth,
                )
            elif _cashfree_auth_failed(normalized_auth):
                db.execute(text("""
                    UPDATE rm_shop_subscriptions
                    SET status='PAYMENT_FAILED', mandate_status=:mandate_status,
                        grace_period_end=NULL, updated_at=NOW()
                    WHERE id=:id AND status IN ('CREATING','PENDING_AUTH')
                """), {"mandate_status": normalized_auth, "id": row["id"]})
            else:
                db.execute(text("""
                    UPDATE rm_shop_subscriptions
                    SET mandate_status=:status, updated_at=NOW()
                    WHERE id=:id
                """), {"status": normalized_auth, "id": row["id"]})

        elif event_type == "SUBSCRIPTION_PAYMENT_SUCCESS":
            # Cashfree also emits this event for the refundable mandate AUTH
            # payment. It proves mandate authorization, not that the customer
            # paid the subscription plan amount.
            cashfree_payment_type = _cashfree_payment_type(payment, data)
            if cashfree_payment_type == "AUTH":
                if _cashfree_auth_failed(auth_status):
                    db.execute(text("""
                        UPDATE rm_shop_subscriptions
                        SET status='PAYMENT_FAILED', mandate_status=:mandate_status,
                            grace_period_end=NULL, updated_at=NOW()
                        WHERE id=:id AND status IN ('CREATING','PENDING_AUTH')
                    """), {
                        "mandate_status": auth_status,
                        "id": row["id"],
                    })
                else:
                    _record_subscription_authorization(
                        db,
                        row,
                        auth_status or "AUTHORIZED",
                    )
                logger.info(
                    "CASHFREE_SUBSCRIPTION_AUTH_PAYMENT_RECORDED_MANDATE_ONLY shop_id=%s subscription_record_id=%s",
                    row["shop_id"],
                    row["id"],
                )

            elif cashfree_payment_type == "CHARGE":
                try:
                    payment_id, amount_paise = _cashfree_payment_success_details(
                        payment,
                        data,
                        int(row["amount_paise"]),
                        expected_currency=str(row.get("currency") or "INR"),
                    )
                except HTTPException as exc:
                    # Roll back the webhook event insert as well, so invalid or
                    # incomplete charge evidence is not marked processed.
                    db.rollback()
                    logger.error(
                        "CASHFREE_SUBSCRIPTION_PAYMENT_EVIDENCE_REJECTED subscription_record_id=%s reason=%s",
                        row["id"],
                        (exc.detail.get("code") if isinstance(exc.detail, dict) else "invalid"),
                    )
                    raise

                prior_success = db.execute(text("""
                    SELECT 1
                    FROM rm_subscription_payments
                    WHERE subscription_id=:sub AND status='SUCCESS'
                    LIMIT 1
                """), {"sub": row["id"]}).first()
                payment_type = "RENEWAL" if prior_success else "INITIAL"
                inserted_payment = db.execute(text("""
                    INSERT INTO rm_subscription_payments(
                        subscription_id,shop_id,cashfree_payment_id,amount_paise,
                        status,payment_type,paid_at
                    )
                    VALUES(:sub,:shop,:pid,:amount,'SUCCESS',:payment_type,:paid)
                    ON CONFLICT(cashfree_payment_id) DO NOTHING
                    RETURNING id
                """), {
                    "sub": row["id"],
                    "shop": row["shop_id"],
                    "pid": payment_id,
                    "amount": amount_paise,
                    "payment_type": payment_type,
                    "paid": now,
                }).first()
                if inserted_payment:
                    period_start = (
                        row["current_period_end"]
                        if payment_type == "RENEWAL"
                        and row["current_period_end"]
                        and row["current_period_end"] > now
                        else now
                    )
                    period_end = _subscription_period_end(
                        period_start,
                        row["billing_interval"],
                    )
                    db.execute(text("""
                        UPDATE rm_shop_subscriptions
                        SET status='ACTIVE',
                            current_period_start=:start,
                            current_period_end=:end,
                            grace_period_end=NULL,
                            mandate_status=CASE
                                WHEN mandate_status IS NULL OR mandate_status='PENDING'
                                THEN 'AUTHORIZED' ELSE mandate_status END,
                            updated_at=NOW()
                        WHERE id=:id
                    """), {
                        "start": period_start,
                        "end": period_end,
                        "id": row["id"],
                    })

            else:
                db.rollback()
                logger.error(
                    "CASHFREE_SUBSCRIPTION_PAYMENT_TYPE_UNSUPPORTED subscription_record_id=%s payment_type=%s",
                    row["id"],
                    cashfree_payment_type or "MISSING",
                )
                raise HTTPException(
                    status_code=400,
                    detail={
                        "code": "CASHFREE_PAYMENT_TYPE_UNSUPPORTED",
                        "message": "Cashfree returned an unsupported subscription payment type. Paid access was not changed.",
                    },
                )

        elif event_type == "SUBSCRIPTION_PAYMENT_FAILED":
            if row["current_period_end"] is not None and row["current_period_end"] >= now:
                db.execute(text("""
                    UPDATE rm_shop_subscriptions
                    SET status='GRACE_PERIOD', grace_period_end=:end, updated_at=NOW()
                    WHERE id=:id
                """), {"end": now + timedelta(days=3), "id": row["id"]})
            else:
                db.execute(text("""
                    UPDATE rm_shop_subscriptions
                    SET status='PAYMENT_FAILED', grace_period_end=NULL, updated_at=NOW()
                    WHERE id=:id
                """), {"id": row["id"]})

        elif event_type in {"SUBSCRIPTION_PAYMENT_CANCELLED", "SUBSCRIPTION_STATUS_CHANGED"}:
            if _cashfree_auth_failed(auth_status):
                db.execute(text("""
                    UPDATE rm_shop_subscriptions
                    SET status='PAYMENT_FAILED', mandate_status=:mandate_status,
                        grace_period_end=NULL, updated_at=NOW()
                    WHERE id=:id AND status IN ('CREATING','PENDING_AUTH')
                """), {"mandate_status": auth_status, "id": row["id"]})
            elif provider_subscription_status in {"CANCELLED", "CANCELED", "COMPLETED", "EXPIRED"}:
                if row["current_period_end"] and row["current_period_end"] >= now:
                    db.execute(text("""
                        UPDATE rm_shop_subscriptions
                        SET cancel_at_period_end=TRUE, updated_at=NOW()
                        WHERE id=:id
                    """), {"id": row["id"]})
                else:
                    db.execute(text("""
                        UPDATE rm_shop_subscriptions
                        SET status='CANCELLED', cancelled_at=:now, updated_at=NOW()
                        WHERE id=:id
                    """), {"now": now, "id": row["id"]})
            elif _cashfree_auth_succeeded(auth_status, provider_subscription_status):
                # A mandate-status change is not a plan payment. Record the
                # provider's authorization state but keep an unpaid plan
                # pending until a matching PAYMENT_SUCCESS webhook arrives.
                _record_subscription_authorization(
                    db,
                    row,
                    auth_status or "AUTHORIZED",
                )

    db.execute(text("""
        UPDATE rm_subscription_webhook_events
        SET processed_at=NOW()
        WHERE event_key=:key
    """), {"key": event_key})
    db.commit()
    return {"success": True}


@router.post("/api/billing/cashfree/return")
async def cashfree_subscription_return(request: Request):
    """Accept Cashfree's browser POST and redirect to the configured Flutter web app.

    This return route is not proof of payment and never changes subscription
    state. The owner app must still reconcile with Cashfree through the
    authenticated backend endpoint; the signed webhook controls activation.
    """
    form = await request.form()
    # Cashfree's documented web return form uses subscriptionId.
    # Accept the snake_case aliases for compatible provider-side variations.
    subscription_id = str(
        form.get("subscriptionId")
        or form.get("subscription_id")
        or form.get("cf_subscription_id")
        or form.get("cashfree_subscription_id")
        or ""
    ).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,250}", subscription_id):
        raise HTTPException(status_code=400, detail="Cashfree return did not contain a valid subscription ID.")

    destination = (os.getenv("CASHFREE_SUBSCRIPTION_FRONTEND_RETURN_URL") or "").strip()
    try:
        parsed = urlsplit(destination)
    except ValueError:
        parsed = None
    if (
        parsed is None
        or parsed.scheme != "https"
        or not parsed.netloc
        or parsed.username
        or parsed.password
    ):
        raise HTTPException(
            status_code=503,
            detail="The Cashfree frontend return URL is not configured as a valid HTTPS URL.",
        )

    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query["cashfree_subscription_id"] = subscription_id
    target = urlunsplit((
        parsed.scheme,
        parsed.netloc,
        parsed.path or "/",
        urlencode(query),
        parsed.fragment,
    ))
    return RedirectResponse(target, status_code=303)
