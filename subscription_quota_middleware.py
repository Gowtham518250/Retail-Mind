"""Atomic per-shop daily AI quota gate for /askquery and /askquery/voice."""
import logging
import time
from collections import defaultdict, deque
from threading import Lock
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from sqlalchemy import text

from db import sessionLocal
from security import get_current_user_dict
from subscription_entitlements import get_business_default_entitlement
from fastapi.security import HTTPAuthorizationCredentials

logger = logging.getLogger(__name__)
BUSINESS_TZ = ZoneInfo("Asia/Kolkata")
AI_PATHS = {
    "/askquery", "/askquery/voice", "/askquery/transcribe",
    "/askquery/translate-batch", "/askquery/translate-answer",
    "/askquery/product-discovery",
    "/api/agent/chat", "/api/agent/voice", "/api/agent/speech",
    "/api/inventory/voice-billing/parse",
    "/api/inventory/voice-billing/parse-audio",
}

# Per-process burst guard complements the database-backed daily per-shop quota.
# The daily quota remains the cross-worker hard cap; this short-window guard
# prevents accidental rapid retries from multiplying paid provider requests.
_AI_BURST_LOCK = Lock()
_AI_BURST_EVENTS = defaultdict(deque)
_AI_BURST_WINDOW_SECONDS = 60.0
_AI_BURST_LIMITS = {
    "/api/inventory/voice-billing/parse": 4,
    "/api/inventory/voice-billing/parse-audio": 4,
    "/api/agent/voice": 6,
    "/api/agent/speech": 10,
    "/api/agent/chat": 12,
    "/askquery": 15,
    "/askquery/voice": 8,
    "/askquery/transcribe": 8,
    "/askquery/translate-batch": 15,
    "/askquery/translate-answer": 15,
    "/askquery/product-discovery": 6,
    "/mcp": 10,
}


def _normalize_ai_path(path: str) -> str:
    """Normalize optional trailing slashes before quota and burst lookups."""
    return str(path or "/").rstrip("/") or "/"


def _allow_ai_burst(shop_id: int, path: str) -> bool:
    limit = _AI_BURST_LIMITS.get(path)
    if not limit:
        return True
    now = time.monotonic()
    key = (int(shop_id), path)
    with _AI_BURST_LOCK:
        events = _AI_BURST_EVENTS[key]
        while events and now - events[0] >= _AI_BURST_WINDOW_SECONDS:
            events.popleft()
        if len(events) >= limit:
            return False
        events.append(now)
        if len(_AI_BURST_EVENTS) > 5000:
            for stale_key, stale_events in list(_AI_BURST_EVENTS.items()):
                while stale_events and now - stale_events[0] >= _AI_BURST_WINDOW_SECONDS:
                    stale_events.popleft()
                if not stale_events:
                    _AI_BURST_EVENTS.pop(stale_key, None)
        return True


def _reserve_ai_quota_slot(auth: str, path: str):
    """Validate a tracked access session and reserve one AI quota slot."""
    if not auth.lower().startswith("bearer "):
        return None, None, JSONResponse({"detail": "Authentication required."}, status_code=401)

    db = sessionLocal()
    try:
        try:
            user = get_current_user_dict(
                HTTPAuthorizationCredentials(
                    scheme="Bearer",
                    credentials=auth.split(" ", 1)[1].strip(),
                ),
                db=db,
            )
        except Exception:
            return None, None, JSONResponse({"detail": "Invalid access token."}, status_code=401)
        if user.get("role") != "OWNER":
            return None, None, JSONResponse({"detail": "AI shop queries are available to shop owners only."}, status_code=403)

        shop_id = int(user["user_id"])
        usage_date = datetime.now(BUSINESS_TZ).date()
        business_default = get_business_default_entitlement(db, shop_id)
        if business_default:
            limit = int(business_default["daily_ai_query_limit"])
        else:
            plan = db.execute(text("""
                SELECT p.daily_ai_query_limit
                FROM rm_shop_subscriptions s
                JOIN rm_subscription_plans p ON p.plan_code=s.plan_code
                WHERE s.shop_id=:shop
                  AND ((s.status='ACTIVE' AND (s.current_period_end IS NULL OR s.current_period_end >= NOW()))
                    OR (s.status='GRACE_PERIOD' AND s.current_period_end IS NOT NULL AND s.grace_period_end >= NOW()))
                ORDER BY s.created_at DESC LIMIT 1
            """), {"shop": shop_id}).first()
            limit = int(plan[0]) if plan else 0

        # Reserve daily capacity first. A request that has already exhausted its
        # daily allowance must receive AI_QUERY_LIMIT_REACHED without burning a
        # short-window burst event.
        db.execute(text("""
            INSERT INTO rm_ai_daily_usage(shop_id,usage_date,used_count,reserved_count)
            VALUES(:shop,:day,0,0) ON CONFLICT(shop_id,usage_date) DO NOTHING
        """), {"shop": shop_id, "day": usage_date})
        reservation = db.execute(text("""
            UPDATE rm_ai_daily_usage
            SET reserved_count=reserved_count+1, updated_at=NOW()
            WHERE shop_id=:shop AND usage_date=:day
              AND used_count+reserved_count < :limit
            RETURNING used_count,reserved_count
        """), {"shop": shop_id, "day": usage_date, "limit": limit}).first()
        if not reservation:
            usage = db.execute(text("""
                SELECT used_count FROM rm_ai_daily_usage
                WHERE shop_id=:shop AND usage_date=:day
            """), {"shop": shop_id, "day": usage_date}).first()
            used = int(usage[0]) if usage else 0
            db.commit()
            return None, None, JSONResponse({
                "detail": "Your daily AI query allowance has been used. Upgrade your plan or try again after midnight IST.",
                "code": "AI_QUERY_LIMIT_REACHED",
                "daily_limit": limit,
                "used": used,
                "remaining": max(0, limit - used),
                "timezone": "Asia/Kolkata",
            }, status_code=429)
        # The reservation is still inside this transaction. If the burst gate
        # rejects it, rollback removes the reservation and the initial usage row.
        if not _allow_ai_burst(shop_id, path):
            db.rollback()
            return None, None, JSONResponse(
                {"detail": "Too many AI requests in a short period. Please wait and try again.", "code": "AI_BURST_LIMIT"},
                status_code=429,
                headers={"Retry-After": "60"},
            )

        db.commit()
        return shop_id, usage_date, None
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _finalize_ai_quota_slot(shop_id: int, usage_date, *, consume: bool) -> None:
    """Convert or release the reserved AI quota slot in a short DB transaction."""
    db = sessionLocal()
    try:
        if consume:
            db.execute(text("""
                UPDATE rm_ai_daily_usage
                SET reserved_count=GREATEST(0,reserved_count-1),
                    used_count=used_count+1,updated_at=NOW()
                WHERE shop_id=:shop AND usage_date=:day
            """), {"shop": shop_id, "day": usage_date})
        else:
            db.execute(text("""
                UPDATE rm_ai_daily_usage SET reserved_count=GREATEST(0,reserved_count-1),updated_at=NOW()
                WHERE shop_id=:shop AND usage_date=:day
            """), {"shop": shop_id, "day": usage_date})
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


class SubscriptionAIQuotaMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        request_path = _normalize_ai_path(request.url.path)
        is_mcp_post = request_path == "/mcp"
        if request.method != "POST" or (request_path not in AI_PATHS and not is_mcp_post):
            return await call_next(request)

        try:
            shop_id, usage_date, denied_response = await run_in_threadpool(
                _reserve_ai_quota_slot,
                request.headers.get("authorization", ""),
                request_path,
            )
        except Exception:
            logger.exception("AI quota middleware failed")
            return JSONResponse({"detail": "Unable to validate AI usage right now. Please retry."}, status_code=503)

        if denied_response is not None:
            return denied_response

        try:
            response = await call_next(request)
        except Exception:
            try:
                await run_in_threadpool(_finalize_ai_quota_slot, shop_id, usage_date, consume=False)
            except Exception:
                logger.exception("AI quota reservation release failed")
            raise

        try:
            await run_in_threadpool(
                _finalize_ai_quota_slot,
                shop_id,
                usage_date,
                consume=(200 <= response.status_code < 300),
            )
        except Exception:
            logger.exception("AI quota finalization failed")
        return response
