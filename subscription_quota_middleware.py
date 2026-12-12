"""Atomic per-shop daily AI quota gate for metered AI routes."""
import asyncio
import logging
import hashlib
import os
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
    "/api/inventory/upload/preview",
    "/growth/marketing/generate",
}
AI_GET_PATHS = {
    "/api/inventory/product-image-suggestions",
    "/purchase-orders/reorder-recommendations",
}

# These handlers use the self-hosted IndicTrans2 service or cached templates,
# never Groq/Sarvam. Authentication and burst protection still apply.
QUOTA_EXEMPT_PATHS = {
    "/askquery/translate-batch",
    "/askquery/translate-answer",
}

# Some paid speech providers can successfully process audio before the handler
# returns 422 for a rejected/empty transcript. Such requests must still count.
_PAID_PROVIDER_422_PATHS = {
    "/askquery/transcribe",
    "/askquery/voice",
    "/api/agent/voice",
    "/api/agent/speech",
    "/api/inventory/voice-billing/parse-audio",
}

_VALIDATION_FAILURE_STATUSES = {401, 403, 404, 405, 409, 413, 415}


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
    "/api/inventory/upload/preview": 6,
    "/growth/marketing/generate": 6,
    "/growth/marketing/automation": 3,
    "/api/inventory/product-image-suggestions": 10,
    "/purchase-orders/reorder-recommendations": 6,
    "/mcp": 10,
}


def _normalize_ai_path(path: str) -> str:
    """Normalize optional trailing slashes before quota and burst lookups."""
    return str(path or "/").rstrip("/") or "/"


def _allow_ai_burst_shared(shop_id: int, path: str, limit: int):
    """Cross-process burst check via Redis (fixed window).

    Returns True/False when Redis answered, or None when Redis is not configured
    or unavailable so the caller can fall back to the per-process guard. A fixed
    window can admit up to 2x ``limit`` around a bucket boundary; the database
    daily quota remains the hard cap.
    """
    try:
        from security import _get_security_redis_client
        client = _get_security_redis_client()
    except Exception:
        return None
    if client is None:
        return None
    window = max(1, int(_AI_BURST_WINDOW_SECONDS))
    bucket = int(time.time() // window)
    path_digest = hashlib.sha256(path.encode("utf-8")).hexdigest()[:16]
    key = f"retail_mind:ai_burst:{bucket}:{int(shop_id)}:{path_digest}"
    try:
        pipe = client.pipeline()
        pipe.incr(key)
        pipe.expire(key, window * 2)
        count = int(pipe.execute()[0])
    except Exception:
        return None
    return count <= limit


def _allow_ai_burst(shop_id: int, path: str) -> bool:
    limit = _AI_BURST_LIMITS.get(path)
    if not limit:
        return True
    shared = _allow_ai_burst_shared(shop_id, path, limit)
    if shared is not None:
        return shared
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


def _positive_int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


def _positive_float_env(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
        return value if value > 0 else default
    except (TypeError, ValueError):
        return default


_GUNICORN_TIMEOUT_SECONDS = max(30, _positive_int_env("GUNICORN_TIMEOUT_SECONDS", 120))
_REQUESTED_AI_TIMEOUT_SECONDS = _positive_float_env("AI_REQUEST_HARD_TIMEOUT_SECONDS", 110.0)
# Keep the app-level cap below Gunicorn's worker kill timeout, including when
# deployment overrides GUNICORN_TIMEOUT_SECONDS.
_AI_REQUEST_HARD_TIMEOUT_SECONDS = min(
    _REQUESTED_AI_TIMEOUT_SECONDS,
    float(max(5, _GUNICORN_TIMEOUT_SECONDS - 5)),
)
_STALE_RESERVATION_SECONDS = max(
    600,
    _positive_int_env("AI_STALE_RESERVATION_SECONDS", 600),
    int(_AI_REQUEST_HARD_TIMEOUT_SECONDS * 2) + 5,
)


def _try_reserve(db, shop_id: int, usage_date, limit: int):
    """Atomically insert/increment only while daily capacity remains."""
    return db.execute(text("""
        INSERT INTO rm_ai_daily_usage AS u (shop_id,usage_date,used_count,reserved_count)
        VALUES (:shop,:day,0,1)
        ON CONFLICT (shop_id,usage_date) DO UPDATE
        SET reserved_count=u.reserved_count+1, updated_at=NOW()
        WHERE u.used_count+u.reserved_count < :limit
        RETURNING used_count,reserved_count
    """), {"shop": shop_id, "day": usage_date, "limit": limit}).first()


def _should_consume_quota(
    path: str, status_code: int, *, provider_started: bool = False
) -> bool:
    """Consume accepted operations and provider calls known to have started."""
    status = int(status_code)
    if 200 <= status < 400:
        return True
    if status == 400:
        # /askquery may return 400 after paid SQL generation/validation. Count
        # it only when the route has already marked a Groq provider call.
        return provider_started
    if status == 422:
        return path in _PAID_PROVIDER_422_PATHS and provider_started
    if status in _VALIDATION_FAILURE_STATUSES:
        return False
    # An application-level 429/5xx before the provider starts is not billable.
    return provider_started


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

        # Reject burst traffic before entitlement lookups or daily quota SQL.
        # A rejected retry must not reach the database-backed reservation path.
        if not _allow_ai_burst(shop_id, path):
            return None, None, JSONResponse(
                {"detail": "Too many AI requests in a short period. Please wait and try again.", "code": "AI_BURST_LIMIT"},
                status_code=429,
                headers={"Retry-After": "60"},
            )

        if path in QUOTA_EXEMPT_PATHS:
            return shop_id, None, None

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

        # Reserve capacity with one atomic UPSERT. If capacity is blocked by a
        # crashed worker's stale reservations, recover the row only after the
        # enforced request timeout plus safety margin has elapsed.
        reservation = None
        if limit > 0:
            reservation = _try_reserve(db, shop_id, usage_date, limit)
            if not reservation:
                released = db.execute(text("""
                    UPDATE rm_ai_daily_usage
                    SET used_count=used_count+reserved_count,
                        reserved_count=0, updated_at=NOW()
                    WHERE shop_id=:shop AND usage_date=:day AND reserved_count>0
                      AND updated_at < NOW() - make_interval(secs => :stale)
                    RETURNING shop_id
                """), {
                    "shop": shop_id,
                    "day": usage_date,
                    "stale": _STALE_RESERVATION_SECONDS,
                }).first()
                if released:
                    logger.warning("Recovered stale AI quota reservations as consumed shop=%s", shop_id)
                    reservation = _try_reserve(db, shop_id, usage_date, limit)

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
        # The burst guard has already admitted this request before any daily
        # quota reads/writes. Commit the reserved slot only after capacity exists.
        db.commit()
        return shop_id, usage_date, None
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _reserve_background_ai_quota_slot(shop_id: int, path: str):
    """Reserve daily AI capacity for a trusted, server-side background job.

    Background workers do not have a caller bearer token, but must use the same
    per-shop subscription entitlement, burst guard, and atomic daily reservation
    as HTTP AI requests. Unknown paths and database errors fail closed.
    """
    try:
        resolved_shop_id = int(shop_id)
    except (TypeError, ValueError):
        return None, None, {"code": "AI_QUOTA_INVALID_SHOP"}

    if resolved_shop_id <= 0 or path != "/growth/marketing/automation":
        return None, None, {"code": "AI_QUOTA_INVALID_SCOPE"}

    db = sessionLocal()
    try:
        # Burst rejection must happen before entitlement lookups or quota SQL.
        if not _allow_ai_burst(resolved_shop_id, path):
            return None, None, {"code": "AI_BURST_LIMIT"}

        usage_date = datetime.now(BUSINESS_TZ).date()
        business_default = get_business_default_entitlement(db, resolved_shop_id)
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
            """), {"shop": resolved_shop_id}).first()
            limit = int(plan[0]) if plan else 0

        reservation = None
        if limit > 0:
            reservation = _try_reserve(db, resolved_shop_id, usage_date, limit)
            if not reservation:
                released = db.execute(text("""
                    UPDATE rm_ai_daily_usage
                    SET used_count=used_count+reserved_count,
                        reserved_count=0, updated_at=NOW()
                    WHERE shop_id=:shop AND usage_date=:day AND reserved_count>0
                      AND updated_at < NOW() - make_interval(secs => :stale)
                    RETURNING shop_id
                """), {
                    "shop": resolved_shop_id,
                    "day": usage_date,
                    "stale": _STALE_RESERVATION_SECONDS,
                }).first()
                if released:
                    logger.warning(
                        "Recovered stale background AI quota reservations as consumed shop=%s",
                        resolved_shop_id,
                    )
                    reservation = _try_reserve(db, resolved_shop_id, usage_date, limit)

        if not reservation:
            db.commit()
            logger.info(
                "BACKGROUND_AI_QUOTA_DENIED shop_id=%s path=%s daily_limit=%s",
                resolved_shop_id,
                path,
                limit,
            )
            return None, None, {
                "code": "AI_QUERY_LIMIT_REACHED",
                "daily_limit": limit,
            }

        db.commit()
        return resolved_shop_id, usage_date, None
    except Exception:
        db.rollback()
        logger.exception(
            "Background AI quota reservation failed closed shop_id=%s path=%s",
            resolved_shop_id,
            path,
        )
        return None, None, {"code": "AI_QUOTA_UNAVAILABLE"}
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
        is_mcp_post = request.method == "POST" and request_path == "/mcp"
        is_metered_post = request.method == "POST" and request_path in AI_PATHS
        is_metered_get = request.method == "GET" and request_path in AI_GET_PATHS
        if not (is_metered_post or is_metered_get or is_mcp_post):
            return await call_next(request)

        try:
            shop_id, usage_date, denied_response = await run_in_threadpool(
                _reserve_ai_quota_slot,
                request.headers.get("authorization", ""),
                request_path,
            )
        except Exception:
            logger.exception("AI quota middleware failed")
            return JSONResponse(
                {"detail": "Unable to validate AI usage right now. Please retry."},
                status_code=503,
            )

        if denied_response is not None:
            return denied_response
        if usage_date is None:  # authenticated, burst-limited translation helper
            return await call_next(request)
        if is_mcp_post:
            # MCP tools can invoke paid query/translation providers from inside
            # the ASGI mount. Treat the request as provider-backed for ambiguous
            # failures; successful responses are charged regardless.
            request.state.ai_provider_started = True

        async def finalize(consume: bool) -> None:
            await asyncio.shield(
                run_in_threadpool(
                    _finalize_ai_quota_slot,
                    shop_id,
                    usage_date,
                    consume=consume,
                )
            )

        try:
            response = await asyncio.wait_for(
                call_next(request),
                timeout=_AI_REQUEST_HARD_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            # A timeout is billable only when execution reached a paid provider.
            try:
                await finalize(consume=bool(getattr(request.state, "ai_provider_started", False)))
            except BaseException:
                logger.exception("Timed-out AI quota finalization failed")
            return JSONResponse(
                {
                    "detail": "The AI request took too long. Please try again.",
                    "code": "AI_REQUEST_TIMEOUT",
                },
                status_code=504,
            )
        except BaseException:
            # Count interrupted work only when a paid provider call had started.
            try:
                await finalize(consume=bool(getattr(request.state, "ai_provider_started", False)))
            except BaseException:
                logger.exception("Interrupted AI quota finalization failed")
            raise

        try:
            await finalize(
                consume=_should_consume_quota(
                    request_path,
                    response.status_code,
                    provider_started=bool(getattr(request.state, "ai_provider_started", False)),
                )
            )
        except Exception:
            logger.exception("AI quota finalization failed")
        return response
