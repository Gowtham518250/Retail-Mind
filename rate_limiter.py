import logging
import os
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta
import ipaddress
import json
import hashlib
import hmac
from functools import wraps
from typing import Any, Awaitable, Callable

from fastapi import Request, HTTPException
from fastapi.responses import JSONResponse
import redis

logger = logging.getLogger("retail_mind.rate_limiter")

class SharedRateLimiterUnavailable(RuntimeError):
    """Raised when production requires Redis but a shared counter is unavailable."""


def _distributed_rate_limits_required() -> bool:
    return os.getenv("REQUIRE_DISTRIBUTED_RATE_LIMITING", "").strip().lower() in {
        "1", "true", "yes", "on"
    }


def _rate_limit_unavailable_response() -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={
            "error": "rate_limit_backend_unavailable",
            "message": "Shared rate limiting is temporarily unavailable. Please retry.",
        },
    )


REDIS_URL = os.getenv("REDIS_URL")
REDIS_RETRY_INTERVAL_SECONDS = 30
try:
    REDIS_RETRY_INTERVAL_SECONDS = max(
        5, int(os.getenv("REDIS_RETRY_INTERVAL_SECONDS", "30"))
    )
except (TypeError, ValueError):
    logger.warning("Invalid REDIS_RETRY_INTERVAL_SECONDS; using 30 seconds")

USE_REDIS = False
redis_client = None
_next_redis_retry_at = 0.0
_redis_retry_lock = threading.Lock()

# Redis Lua makes the first request start the fixed window. A later request
# increments the counter without moving the expiry, so active traffic cannot
# keep a rate-limit key alive indefinitely.
_REDIS_FIXED_WINDOW_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))
end
return count
"""


def _new_redis_client():
    """Build a Redis client with bounded connection and read timeouts."""
    return redis.from_url(
        REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=2,
    )


def _redis_failure_reason(error: Exception) -> str:
    """Classify Redis connectivity failures without logging connection secrets."""
    if isinstance(error, redis.exceptions.AuthenticationError):
        return "authentication_failed"
    if isinstance(error, redis.exceptions.TimeoutError):
        return "timeout"

    message = str(error).lower()
    # redis-py may abbreviate getaddrinfo failures as "Error -2 connecting ...".
    if (
        "error -2 connecting" in message
        or "error -3 connecting" in message
        or "name or service not known" in message
        or "temporary failure in name resolution" in message
        or "no address associated with hostname" in message
        or "nodename nor servname" in message
        or "getaddrinfo failed" in message
    ):
        return "dns_failure"
    if "connection refused" in message:
        return "connection_refused"
    if any(term in message for term in ("certificate verify failed", "ssl:", "tls")):
        return "tls_failure"
    if "timed out" in message or "timeout" in message:
        return "timeout"
    if "wrongpass" in message or "no password is set" in message:
        return "authentication_failed"
    return "connection_error"


def _mark_redis_unavailable(error, operation: str) -> None:
    """Use local limits temporarily and retry Redis after a bounded delay."""
    global USE_REDIS, _next_redis_retry_at
    USE_REDIS = False
    _next_redis_retry_at = time.monotonic() + REDIS_RETRY_INTERVAL_SECONDS
    # Never log REDIS_URL or raw exception messages: they may contain
    # credentials. Emit only an allowlisted high-level failure category.
    logger.warning(
        "Redis %s unavailable; using in-memory rate limiting "
        "(error_type=%s, reason=%s)",
        operation,
        type(error).__name__,
        _redis_failure_reason(error),
    )


def _redis_available() -> bool:
    """Return whether Redis is ready, retrying after transient startup failures."""
    global USE_REDIS, redis_client, _next_redis_retry_at
    if not REDIS_URL or not REDIS_URL.strip():
        return False
    if USE_REDIS:
        return True
    if time.monotonic() < _next_redis_retry_at:
        return False

    # Avoid a connection storm when multiple requests arrive after an outage.
    if not _redis_retry_lock.acquire(blocking=False):
        return False
    try:
        if USE_REDIS:
            return True
        now = time.monotonic()
        if now < _next_redis_retry_at:
            return False
        _next_redis_retry_at = now + REDIS_RETRY_INTERVAL_SECONDS
        try:
            if redis_client is None:
                redis_client = _new_redis_client()
            redis_client.ping()
            USE_REDIS = True
            logger.info("Redis connected; distributed rate limiting is enabled")
            return True
        except Exception as error:
            _mark_redis_unavailable(error, "reconnect")
            return False
    finally:
        _redis_retry_lock.release()


# Account-scoped counters are keyed with HMAC so raw emails, phone numbers,
# and IP addresses are never written into Redis key names.
_keyed_local_counters: dict[str, list[float]] = defaultdict(list)
_keyed_local_lock = threading.Lock()


def _keyed_counter_key(scope: str, subject: str, kind: str) -> str:
    """Build a stable opaque counter key from a server-secret HMAC."""
    normalized_scope = "".join(
        char for char in str(scope or "").strip().lower()
        if char.isalnum() or char in {"-", "_", ":"}
    )[:80]
    normalized_subject = str(subject or "").strip().lower()
    if not normalized_scope or not normalized_subject:
        raise HTTPException(status_code=400, detail="A rate-limit scope and subject are required.")

    secret = (
        os.getenv("RATE_LIMIT_HASH_SECRET")
        or os.getenv("OTP_HASH_SECRET")
        or os.getenv("SECRET_KEY")
        or ""
    ).strip()
    if len(secret.encode("utf-8")) < 32:
        raise HTTPException(
            status_code=503,
            detail="Rate-limit security configuration is unavailable. Please retry.",
        )

    message = f"retail-mind:rate-limit:v1:{kind}:{normalized_scope}:{normalized_subject}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return f"retail_mind:security:keyed:{kind}:{normalized_scope}:{digest}"


def _local_keyed_increment(key: str, window_seconds: int) -> tuple[int, int]:
    """Non-production fallback. Redis remains mandatory when configured by EB."""
    now = time.monotonic()
    with _keyed_local_lock:
        events = _keyed_local_counters[key]
        events[:] = [timestamp for timestamp in events if now - timestamp < window_seconds]
        events.append(now)

        # Bound memory usage in development and tests.
        if len(_keyed_local_counters) > 10000:
            for stale_key in list(_keyed_local_counters.keys()):
                values = _keyed_local_counters[stale_key]
                values[:] = [
                    timestamp for timestamp in values
                    if now - timestamp < window_seconds
                ]
                if not values:
                    _keyed_local_counters.pop(stale_key, None)

        retry_after = max(1, int(window_seconds - (now - events[0])))
        return len(events), retry_after


def _local_keyed_read(key: str, window_seconds: int) -> tuple[int, int]:
    now = time.monotonic()
    with _keyed_local_lock:
        events = _keyed_local_counters.get(key, [])
        events[:] = [timestamp for timestamp in events if now - timestamp < window_seconds]
        if not events:
            _keyed_local_counters.pop(key, None)
            return 0, window_seconds
        retry_after = max(1, int(window_seconds - (now - events[0])))
        return len(events), retry_after


def _increment_keyed_counter(key: str, window_seconds: int) -> tuple[int, int]:
    if _redis_available():
        try:
            count = int(
                redis_client.eval(
                    _REDIS_FIXED_WINDOW_SCRIPT, 1, key, max(1, int(window_seconds))
                )
            )
            ttl = int(redis_client.ttl(key) or 0)
            return count, ttl if ttl > 0 else max(1, int(window_seconds))
        except Exception as error:
            _mark_redis_unavailable(error, "keyed OTP counter")
            if _distributed_rate_limits_required():
                raise HTTPException(
                    status_code=503,
                    detail="Shared rate limiting is temporarily unavailable. Please retry.",
                ) from error
    elif _distributed_rate_limits_required():
        raise HTTPException(
            status_code=503,
            detail="Shared rate limiting is temporarily unavailable. Please retry.",
        )
    return _local_keyed_increment(key, max(1, int(window_seconds)))


def _read_keyed_counter(key: str, window_seconds: int) -> tuple[int, int]:
    if _redis_available():
        try:
            count = int(redis_client.get(key) or 0)
            ttl = int(redis_client.ttl(key) or 0)
            return count, ttl if ttl > 0 else max(1, int(window_seconds))
        except Exception as error:
            _mark_redis_unavailable(error, "keyed OTP counter lookup")
            if _distributed_rate_limits_required():
                raise HTTPException(
                    status_code=503,
                    detail="Shared rate limiting is temporarily unavailable. Please retry.",
                ) from error
    elif _distributed_rate_limits_required():
        raise HTTPException(
            status_code=503,
            detail="Shared rate limiting is temporarily unavailable. Please retry.",
        )
    return _local_keyed_read(key, max(1, int(window_seconds)))


def _delete_keyed_counter(key: str) -> None:
    if _redis_available():
        try:
            redis_client.delete(key)
            return
        except Exception as error:
            _mark_redis_unavailable(error, "keyed OTP counter reset")
            if _distributed_rate_limits_required():
                raise HTTPException(
                    status_code=503,
                    detail="Shared rate limiting is temporarily unavailable. Please retry.",
                ) from error
    elif _distributed_rate_limits_required():
        raise HTTPException(
            status_code=503,
            detail="Shared rate limiting is temporarily unavailable. Please retry.",
        )
    with _keyed_local_lock:
        _keyed_local_counters.pop(key, None)


def enforce_keyed_rate_limit(
    scope: str,
    subject: str,
    *,
    max_requests: int,
    window_seconds: int,
    detail: str = "Too many requests. Please try again later.",
) -> None:
    """Atomically enforce a distributed limit for a hashed account or IP key."""
    limit = max(1, int(max_requests))
    window = max(1, int(window_seconds))
    key = _keyed_counter_key(scope, subject, "requests")
    count, retry_after = _increment_keyed_counter(key, window)
    if count > limit:
        raise HTTPException(
            status_code=429,
            detail=detail,
            headers={"Retry-After": str(retry_after)},
        )


def check_keyed_failure_limit(
    scope: str,
    subject: str,
    *,
    max_failures: int = 5,
    window_seconds: int = 900,
    detail: str = "Too many incorrect verification attempts. Please try again later.",
) -> None:
    """Block further OTP checks after repeated failures across replacement challenges."""
    key = _keyed_counter_key(scope, subject, "failures")
    count, retry_after = _read_keyed_counter(key, max(1, int(window_seconds)))
    if count >= max(1, int(max_failures)):
        raise HTTPException(
            status_code=429,
            detail=detail,
            headers={"Retry-After": str(retry_after)},
        )


def record_keyed_failure(
    scope: str,
    subject: str,
    *,
    window_seconds: int = 900,
) -> int:
    """Record one failed OTP attempt across all challenges for the same subject."""
    key = _keyed_counter_key(scope, subject, "failures")
    count, _ = _increment_keyed_counter(key, max(1, int(window_seconds)))
    return count


def clear_keyed_failures(scope: str, subject: str) -> None:
    """Clear accumulated OTP failures after successful verification."""
    _delete_keyed_counter(_keyed_counter_key(scope, subject, "failures"))



def configured_rate_limit(name: str, default: int, *, maximum: int = 100000) -> int:
    """Read a bounded positive integer limit from environment configuration."""
    try:
        configured = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        logger.warning("Invalid %s; using the safe default", name)
        configured = int(default)
    return max(1, min(int(maximum), configured))


def enforce_password_reset_delivery_budget() -> None:
    """Bound platform-wide password-reset email volume across owner and customer flows."""
    enforce_keyed_rate_limit(
        "password-reset-global-delivery-hour",
        "platform",
        max_requests=configured_rate_limit("PASSWORD_RESET_GLOBAL_EMAILS_PER_HOUR", 100),
        window_seconds=3600,
        detail="Password-reset delivery is temporarily limited. Please try again later.",
    )
    enforce_keyed_rate_limit(
        "password-reset-global-delivery-day",
        "platform",
        max_requests=configured_rate_limit("PASSWORD_RESET_GLOBAL_EMAILS_PER_DAY", 500),
        window_seconds=86400,
        detail="Password-reset delivery is temporarily limited. Please try again later.",
    )


# Probe once at startup. If DNS/Redis is temporarily unavailable, the first
# retry will happen after REDIS_RETRY_INTERVAL_SECONDS instead of disabling
# distributed rate limiting until the next process restart.
if REDIS_URL:
    try:
        redis_client = _new_redis_client()
        redis_client.ping()
        USE_REDIS = True
        logger.info("Redis connected; distributed rate limiting is enabled")
    except Exception as error:
        _mark_redis_unavailable(error, "startup")

class RateLimiter:
    """
    Distributed rate limiter for API endpoints using Redis when available
    Falls back to in-memory if Redis is not available
    Limits requests based on client IP and endpoint
    """
    
    def __init__(self):
        # Store request timestamps: {ip: {endpoint: [timestamp1, timestamp2, ...]}}
        self.requests = defaultdict(lambda: defaultdict(list))
        # Limits are defaults only. Endpoint decorators pass their explicit
        # per-route request/window limits to is_allowed().
        self.limits = {
            'login': 5,
            'register': 3,
            'forgot_password': 3,
            'default': 30,
        }
        self.window = 60
        self.endpoint_windows = defaultdict(lambda: self.window)
        self.redis_prefix = "rate_limit"
    
    def _get_redis_key(self, ip: str, endpoint: str) -> str:
        """Generate Redis key for rate limiting"""
        return f"{self.redis_prefix}:{ip}:{endpoint}"
    
    def is_allowed(
        self,
        ip: str,
        endpoint: str,
        max_requests: int | None = None,
        window_seconds: int | None = None,
    ) -> tuple[bool, int]:
        """
        Check a request against the route's actual limit and window.
        Returns (allowed, remaining_requests). Explicit decorator settings take
        precedence over endpoint defaults.
        """
        # 🛡️ FIX: this method both reads USE_REDIS (below) and assigns to
        # it in the except block further down. Without declaring it global,
        # Python scopes USE_REDIS as local to this entire function (that's
        # how Python resolves scope -- based on whether a name is assigned
        # anywhere in the function body, not on runtime execution order),
        # so the read below always raised UnboundLocalError regardless of
        # the actual module-level value. This was crashing every single
        # rate-limited request in production, including login.
        global USE_REDIS
        now = time.time()
        route_limit = max_requests if max_requests is not None else self.limits.get(endpoint, self.limits['default'])
        route_window = max(1, int(window_seconds if window_seconds is not None else self.window))
        self.endpoint_windows[endpoint] = max(self.endpoint_windows[endpoint], route_window)
        
        # Prefer shared Redis counters. Production can require Redis so a
        # worker-local fallback never silently multiplies configured limits.
        if _redis_available():
            try:
                key = self._get_redis_key(ip, endpoint)
                current_count = int(
                    redis_client.eval(
                        _REDIS_FIXED_WINDOW_SCRIPT, 1, key, route_window
                    )
                )
                if current_count <= route_limit:
                    return True, route_limit - current_count
                return False, 0
            except Exception as error:
                _mark_redis_unavailable(error, "request counter")
                if _distributed_rate_limits_required():
                    raise SharedRateLimiterUnavailable from error
        elif _distributed_rate_limits_required():
            raise SharedRateLimiterUnavailable

        # In-memory fallback is limited to explicitly non-production environments.
        timestamps = self.requests[ip][endpoint]
        
        # Remove timestamps outside this route's configured window.
        timestamps[:] = [t for t in timestamps if now - t < route_window]
        
        # Check if under the route's configured limit.
        if len(timestamps) < route_limit:
            timestamps.append(now)
            remaining = route_limit - len(timestamps)
            return True, remaining
        
        # Rate limit exceeded
        return False, 0
    
    def get_remaining_requests(self, ip: str, endpoint: str) -> int:
        """Get remaining requests for this IP and endpoint"""
        max_requests = self.limits.get(endpoint, self.limits['default'])
        
        # Read the shared counter whenever Redis is healthy. A connection
        # failure disables it temporarily and schedules a later retry.
        if _redis_available():
            try:
                key = self._get_redis_key(ip, endpoint)
                current_count = redis_client.get(key)
                if current_count:
                    return max(0, max_requests - int(current_count))
                return max_requests
            except Exception as error:
                _mark_redis_unavailable(error, "remaining-count lookup")
                if _distributed_rate_limits_required():
                    raise SharedRateLimiterUnavailable from error
        elif _distributed_rate_limits_required():
            raise SharedRateLimiterUnavailable

        # In-memory fallback is limited to explicitly non-production environments.
        now = time.time()
        timestamps = self.requests[ip][endpoint]
        
        # Count requests within window
        valid_timestamps = [t for t in timestamps if now - t < self.window]
        return max(0, max_requests - len(valid_timestamps))
    
    def cleanup_old_requests(self):
        """Clean up old request timestamps to prevent memory bloat"""
        # Redis handles TTL automatically, no cleanup needed
        if _redis_available():
            return
            
        # In-memory cleanup
        now = time.time()
        for ip in list(self.requests.keys()):
            for endpoint in list(self.requests[ip].keys()):
                timestamps = self.requests[ip][endpoint]
                window = self.endpoint_windows[endpoint]
                timestamps[:] = [t for t in timestamps if now - t < window]
                if not timestamps:
                    del self.requests[ip][endpoint]
            if not self.requests[ip]:
                del self.requests[ip]

# Global rate limiter instance
rate_limiter = RateLimiter()

def rate_limit_endpoint(
    max_requests: int | None = None,
    window_seconds: int | None = None,
):
    """
    Decorator for rate limiting API endpoints
    Works with both sync and async functions
    Usage:
        @rate_limit_endpoint(max_requests=5, window_seconds=60)
        async def login_endpoint(request: Request):
            ...
    """
    def decorator(func):
        def _extract_request(args, kwargs) -> Request:
            # FastAPI passes endpoint parameters by keyword. A request-body
            # model is often also named "request", so do not trust the key
            # name; locate the actual Starlette Request object by type.
            for value in kwargs.values():
                if isinstance(value, Request):
                    return value
            for value in args:
                if isinstance(value, Request):
                    return value
            raise TypeError(
                "rate_limit_endpoint could not find a Starlette Request "
                "object among the wrapped endpoint arguments"
            )

        @wraps(func)
        async def async_wrapper(*args, **kwargs):
            request = _extract_request(args, kwargs)
            ip = get_client_ip(request)
            endpoint = request.url.path.split('/')[-1] or "default"
            
            # Use the configured per-route limit/window; resolve defaults only
            # when the decorator did not provide an explicit value.
            resolved_limit = (
                max_requests
                if max_requests is not None
                else rate_limiter.limits.get(endpoint, rate_limiter.limits["default"])
            )
            resolved_window = window_seconds if window_seconds is not None else rate_limiter.window
            try:
                allowed, remaining = rate_limiter.is_allowed(
                    ip, endpoint, resolved_limit, resolved_window
                )
            except SharedRateLimiterUnavailable:
                return _rate_limit_unavailable_response()

            headers = {
                "X-RateLimit-Limit": str(resolved_limit),
                "X-RateLimit-Remaining": str(remaining),
                "X-RateLimit-Reset": str(int(time.time()) + resolved_window),
                "Retry-After": str(resolved_window),
            }
            
            if not allowed:
                return JSONResponse(
                    status_code=429,
                    content={"error": "Too many requests", "message": f"Rate limit exceeded. Try again in {resolved_window} seconds."},
                    headers=headers
                )
            
            # Clean up old requests periodically
            if int(time.time()) % 300 == 0:  # Every 5 minutes
                rate_limiter.cleanup_old_requests()
            
            # Call the wrapped function with the exact args/kwargs FastAPI
            # gave us -- no repositioning.
            response = await func(*args, **kwargs)
            
            # Add rate limit headers to response
            if hasattr(response, 'headers'):
                response.headers.update(headers)
            
            return response
        
        @wraps(func)
        def sync_wrapper(*args, **kwargs):
            request = _extract_request(args, kwargs)
            ip = get_client_ip(request)
            endpoint = request.url.path.split('/')[-1] or "default"
            
            # Use the configured per-route limit/window; resolve defaults only
            # when the decorator did not provide an explicit value.
            resolved_limit = (
                max_requests
                if max_requests is not None
                else rate_limiter.limits.get(endpoint, rate_limiter.limits["default"])
            )
            resolved_window = window_seconds if window_seconds is not None else rate_limiter.window
            try:
                allowed, remaining = rate_limiter.is_allowed(
                    ip, endpoint, resolved_limit, resolved_window
                )
            except SharedRateLimiterUnavailable:
                return _rate_limit_unavailable_response()

            headers = {
                "X-RateLimit-Limit": str(resolved_limit),
                "X-RateLimit-Remaining": str(remaining),
                "X-RateLimit-Reset": str(int(time.time()) + resolved_window),
                "Retry-After": str(resolved_window),
            }
            
            if not allowed:
                return JSONResponse(
                    status_code=429,
                    content={"error": "Too many requests", "message": f"Rate limit exceeded. Try again in {resolved_window} seconds."},
                    headers=headers
                )
            
            # Clean up old requests periodically
            if int(time.time()) % 300 == 0:  # Every 5 minutes
                rate_limiter.cleanup_old_requests()
            
            # Call the sync function with headers
            response = func(*args, **kwargs)
            
            # Add rate limit headers to response
            if hasattr(response, 'headers'):
                response.headers.update(headers)
            
            return response
        
        # Return appropriate wrapper based on function type
        import asyncio
        if asyncio.iscoroutinefunction(func):
            return async_wrapper
        else:
            return sync_wrapper
    
    return decorator

def _sanitize_ip_candidate(raw: str | None) -> str | None:
    """Validate and normalize an IPv4/IPv6 candidate from proxy headers."""
    if not raw:
        return None
    candidate = raw.strip().strip('"').strip("'")
    if not candidate or len(candidate) > 64:
        return None
    # Handle bracketed IPv6 or ip:port forms from some proxies.
    if candidate.startswith("[") and "]" in candidate:
        candidate = candidate[1:candidate.index("]")]
    elif candidate.count(":") == 1 and "." in candidate:
        candidate = candidate.split(":", 1)[0]
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return None


def _trusted_proxy_hops() -> int:
    """Read the trusted proxy suffix length; default safely to direct peer."""
    try:
        return max(0, min(5, int(os.getenv("TRUSTED_PROXY_HOPS", "0"))))
    except (TypeError, ValueError):
        logger.warning("Invalid TRUSTED_PROXY_HOPS; ignoring forwarded IP headers")
        return 0


def _trust_cf_connecting_ip_enabled() -> bool:
    """Trust Cloudflare's single-value client-IP header only when explicitly enabled."""
    return os.getenv("TRUST_CF_CONNECTING_IP", "").strip().lower() in {
        "1", "true", "yes", "on"
    }


def extract_client_ip_from_headers(
    forwarded_for: str | None,
    real_ip: str | None,
    direct_host: str | None,
    trusted_hops: int | None = None,
    cf_connecting_ip: str | None = None,
    trust_cf_connecting_ip: bool | None = None,
) -> str:
    """Resolve a client IP only from an explicitly trusted ingress header.

    Cloudflare deployments can opt into the single-value CF-Connecting-IP
    header after ensuring requests reach the app through the trusted edge.
    For AWS ALB, TRUSTED_PROXY_HOPS=1 selects the rightmost XFF value: ALB
    appends the connecting client address to that header. With no explicit
    trust configuration, always use the socket peer.
    """
    parsed_direct = _sanitize_ip_candidate(direct_host)
    fallback = parsed_direct or (direct_host.strip()[:64] if direct_host else "unknown")

    trust_cf = (
        _trust_cf_connecting_ip_enabled()
        if trust_cf_connecting_ip is None
        else bool(trust_cf_connecting_ip)
    )
    if trust_cf:
        candidate = _sanitize_ip_candidate(cf_connecting_ip)
        if candidate:
            return candidate

    hops = _trusted_proxy_hops() if trusted_hops is None else max(0, min(5, int(trusted_hops)))
    if hops <= 0:
        return fallback

    parts = [part.strip() for part in (forwarded_for or "").split(",") if part.strip()]
    if len(parts) >= hops:
        candidate = _sanitize_ip_candidate(parts[-hops])
        if candidate:
            return candidate

    # X-Real-IP is not trusted by itself: it is also client-controlled unless
    # the deployment explicitly opts into the trusted Cloudflare header above.
    return fallback


def get_client_ip(request: Request) -> str:
    """Extract real client IP from explicitly trusted ingress headers or socket."""
    headers = getattr(request, "headers", None) or {}
    direct_host = request.client.host if request.client else None
    return extract_client_ip_from_headers(
        headers.get("X-Forwarded-For"),
        headers.get("X-Real-IP"),
        direct_host,
        cf_connecting_ip=headers.get("CF-Connecting-IP"),
    )


class GlobalRateLimitMiddleware:
    """Pure-ASGI global rate limiter backed by Redis (with local fallback).

    Protects un-decorated endpoints (auth/OTP, AI/voice, general API) without
    buffering streaming responses or incurring BaseHTTPMiddleware overhead.
    """

    _SKIP_PREFIXES = (
        "/health",
        "/healthz",
        "/ready",
        "/docs",
        "/openapi.json",
        "/redoc",
        "/static/",
    )

    def __init__(
        self,
        app: Callable[[dict[str, Any], Any, Any], Awaitable[None]],
        window_seconds: int = 60,
    ) -> None:
        self.app = app
        self.window_seconds = max(1, int(window_seconds))

    @staticmethod
    def _classify_route(path: str) -> tuple[str, int] | None:
        if path == "/" or any(path.startswith(p) for p in GlobalRateLimitMiddleware._SKIP_PREFIXES):
            return None
        lowered = path.lower()
        if (
            lowered.startswith("/api/auth/")
            or lowered.startswith("/auth/")
            or "/otp" in lowered
            or lowered.endswith("/login")
            or lowered.endswith("/register")
        ):
            return ("global_auth", 30)
        if (
            lowered.startswith("/api/agent")
            or lowered.startswith("/api/ai")
            or lowered.startswith("/api/voice")
            or lowered.startswith("/api/customer-ai")
            or lowered.startswith("/api/query")
            or lowered.startswith("/api/translate")
        ):
            return ("global_ai", 40)
        if lowered.startswith("/api/") or lowered.startswith("/ws"):
            return ("global_api", 180)
        return ("global_general", 180)

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[[], Awaitable[dict[str, Any]]],
        send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET")
        if method == "OPTIONS":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "/")
        route_spec = self._classify_route(path)
        if route_spec is None:
            await self.app(scope, receive, send)
            return

        bucket, limit = route_spec
        raw_headers = dict(scope.get("headers") or [])
        xff = raw_headers.get(b"x-forwarded-for", b"").decode("latin-1", errors="ignore")
        xri = raw_headers.get(b"x-real-ip", b"").decode("latin-1", errors="ignore")
        cf_connecting_ip = raw_headers.get(b"cf-connecting-ip", b"").decode("latin-1", errors="ignore")
        client = scope.get("client")
        direct_host = client[0] if client and len(client) >= 1 else None
        ip = extract_client_ip_from_headers(
            xff, xri, direct_host, cf_connecting_ip=cf_connecting_ip
        )

        try:
            allowed, remaining = rate_limiter.is_allowed(
                ip, bucket, max_requests=limit, window_seconds=self.window_seconds
            )
        except SharedRateLimiterUnavailable:
            body = json.dumps({
                "error": "rate_limit_backend_unavailable",
                "message": "Shared rate limiting is temporarily unavailable. Please retry.",
            }).encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 503,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"retry-after", b"5"),
                ],
            })
            await send({
                "type": "http.response.body",
                "body": body,
                "more_body": False,
            })
            return
        reset_at = str(int(time.time()) + self.window_seconds)
        rl_headers = [
            (b"x-ratelimit-limit", str(limit).encode("ascii")),
            (b"x-ratelimit-remaining", str(remaining).encode("ascii")),
            (b"x-ratelimit-reset", reset_at.encode("ascii")),
        ]

        if not allowed:
            body = json.dumps(
                {
                    "error": "Too many requests",
                    "message": f"Rate limit exceeded. Try again in {self.window_seconds} seconds.",
                }
            ).encode("utf-8")
            rl_headers.extend([
                (b"retry-after", str(self.window_seconds).encode("ascii")),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ])
            await send({
                "type": "http.response.start",
                "status": 429,
                "headers": rl_headers,
            })
            await send({
                "type": "http.response.body",
                "body": body,
                "more_body": False,
            })
            return

        async def send_with_rl_headers(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers", []))
                existing = {k.lower() for k, _ in headers}
                for hk, hv in rl_headers:
                    if hk not in existing:
                        headers.append((hk, hv))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_rl_headers)

class IPRateLimiter:
    """
    IP-based rate limiter for brute force protection
    Temporarily blocks IPs that exceed limits
    """
    
    def __init__(self):
        self.blocked_ips = {}  # {ip: blocked_until_timestamp}
        self.failed_attempts = defaultdict(int)  # {ip: failed_attempts}
        self.max_attempts = 5  # Max failed attempts before blocking
        self.block_duration = 300  # Block for 5 minutes
    
    def is_blocked(self, ip: str) -> bool:
        """Check if IP is currently blocked"""
        if ip in self.blocked_ips:
            if time.time() < self.blocked_ips[ip]:
                return True
            else:
                # Block duration expired
                del self.blocked_ips[ip]
                self.failed_attempts[ip] = 0
                return False
        return False
    
    def record_failure(self, ip: str):
        """Record a failed attempt and block if necessary"""
        self.failed_attempts[ip] += 1
        
        if self.failed_attempts[ip] >= self.max_attempts:
            # Block the IP
            self.blocked_ips[ip] = time.time() + self.block_duration
            return True
        return False
    
    def record_success(self, ip: str):
        """Record a successful attempt and reset counter"""
        if ip in self.failed_attempts:
            self.failed_attempts[ip] = 0

# Global IP rate limiter
ip_rate_limiter = IPRateLimiter()