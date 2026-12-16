"""
🔒 SECURITY MODULE — AI Shop Pro Enterprise Backend
Covers:
  - Role-Based Access Control (RBAC): OWNER, CUSTOMER, WORKER
  - Secure JWT decoding and validation
  - Free-text normalization; SQL uses bound parameters and output sinks encode content
  - Rate limiter (in-memory, per IP)
  - Brute-force login protection
  - Sensitive data field masking utilities
"""

import os
import re
import time
import hashlib
import secrets
from typing import Optional
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from fastapi import Depends, HTTPException, status, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy import text, func
from sqlalchemy.orm import Session
from db import get_db
import jwt
from jwt import InvalidTokenError as JWTError
from passlib.context import CryptContext
import logging
import redis as redis_module

# =====================
# CONSTANTS
# =====================
SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY:
    raise RuntimeError("SECRET_KEY environment variable is not set. Refusing to start.")
ALGORITHM = os.getenv("ALGORITHM", "HS256")
# Access tokens are intentionally short-lived. Mobile clients silently exchange
# the separately issued 7-day refresh token for a fresh access token as needed.
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", 30))
REFRESH_TOKEN_EXPIRE_DAYS = int(os.getenv("REFRESH_TOKEN_EXPIRE_DAYS", 7))

# Roles
ROLE_OWNER = "OWNER"
ROLE_CUSTOMER = "CUSTOMER"
ROLE_WORKER = "WORKER"
VALID_ROLES = {ROLE_OWNER, ROLE_CUSTOMER, ROLE_WORKER}


def token_fingerprint(token: str) -> str:
    """Return a one-way SHA-256 fingerprint for a high-entropy JWT/opaque token.

    Session credentials are generated with cryptographically secure randomness;
    storing their digest permits exact lookup without retaining bearer credentials.
    """
    if not isinstance(token, str) or not token:
        raise ValueError("A non-empty token is required.")
    return hashlib.sha256(token.encode("utf-8")).hexdigest()

# =====================
# PASSWORD HASHING
# =====================
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

def hash_password(password: str) -> str:
    """Hash password with bcrypt (follows best practices)"""
    return pwd_context.hash(password)

def verify_password(password: str, hashed_password: str) -> bool:
    """Verify a password against its bcrypt hash"""
    return pwd_context.verify(password, hashed_password)

# =====================
# TOKEN CREATION
# =====================
def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    """Create a signed JWT access token with role embedded"""
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    # A per-token identifier prevents identical JWTs when the same user gets
    # two tokens in the same second; SessionToken.access_token_hash is unique.
    to_encode.setdefault("type", "access")
    to_encode.setdefault("jti", secrets.token_urlsafe(32))
    to_encode.update({"exp": expire, "iat": datetime.now(timezone.utc)})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)

# Wrapper for backward compatibility with authentication.py
def create_access_token_simple(data: dict) -> str:
    """Simple wrapper for create_access_token without expires_delta parameter"""
    return create_access_token(data)

def create_refresh_token(user_id: int, role: str) -> str:
    """Create a unique, single-use refresh JWT for a shop OWNER or WORKER."""
    normalized_role = str(role or "").strip().upper()
    if normalized_role not in {ROLE_OWNER, ROLE_WORKER}:
        raise ValueError("Refresh tokens are only supported for shop OWNER/WORKER accounts.")
    data = {
        "sub": str(user_id),
        "role": normalized_role,
        "type": "refresh",
        "jti": secrets.token_urlsafe(32),
    }
    now = datetime.now(timezone.utc)
    expire = now + timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS)
    data.update({"iat": now, "exp": expire})
    return jwt.encode(data, SECRET_KEY, algorithm=ALGORITHM)

# =====================
# JWT BEARER EXTRACTOR
# =====================
security_scheme = HTTPBearer()

def decode_token(token: str) -> dict:
    """Decode and validate a JWT token, raise 401 on failure"""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        return payload
    except JWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token. Please login again.",
            headers={"WWW-Authenticate": "Bearer"},
        )

def _validated_access_user_id(payload: dict) -> int:
    """Validate the subject and require an access-token purpose.

    Missing type is accepted only for short-lived pre-hardening access tokens.
    Explicit refresh, realtime, and unknown-purpose JWTs are never API credentials.
    """
    token_type = payload.get("type")
    if token_type not in (None, "access"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token type. An access token is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    raw_user_id = payload.get("sub")
    try:
        user_id = int(raw_user_id)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token subject.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if user_id <= 0:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token subject.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user_id


def _require_active_access_session(
    db: Optional[Session],
    access_token: str,
    payload: dict,
    user_id: int,
    role: str,
) -> Optional[int]:
    """Validate the account role and, for jti tokens, the active session row."""
    if role not in {ROLE_OWNER, ROLE_WORKER}:
        return None
    if db is None or not hasattr(db, "query"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Access session cannot be validated.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    from models import SessionToken, User
    try:
        account = (
            db.query(User.id)
            .filter(
                User.id == user_id,
                User.is_active.is_(True),
                func.upper(func.trim(User.user_type)) == role,
            )
            .first()
        )
    except Exception:
        logger.exception("Unable to validate shop-account role")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to validate this account right now. Please retry.",
        )
    if account is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Account is inactive or its role no longer matches this token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Pre-session tokens had no jti and remain valid only until their original
    # short expiry. They still must match the active database role above.
    if not payload.get("jti"):
        return None

    try:
        active_session = (
            db.query(SessionToken.id)
            .filter(
                SessionToken.user_id == user_id,
                SessionToken.access_token_hash == token_fingerprint(access_token),
                SessionToken.is_active.is_(True),
            )
            .first()
        )
    except Exception:
        logger.exception("Unable to validate tracked access session")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to validate this session right now. Please retry.",
        )
    if active_session is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Access session has been revoked or is no longer active.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return int(active_session[0])

def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security_scheme),
    db: Session = Depends(get_db),
) -> int:
    """Return a shop principal ID; storefront customers must use customer-scoped dependencies."""
    payload = decode_token(credentials.credentials)
    user_id = _validated_access_user_id(payload)
    raw_role = payload.get("role")
    role = raw_role.strip().upper() if isinstance(raw_role, str) else ""
    # Owners/workers use user_details IDs. Storefront customers use online_customers,
    # whose independent integer IDs can collide with shop-owner IDs.
    if role != ROLE_OWNER:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This endpoint requires a shop account.",
        )
    _require_active_access_session(
        db, credentials.credentials, payload, user_id, role
    )
    return user_id


def resolve_worker_shop_id(db: Session, worker_user_id: int) -> int:
    """Resolve a WORKER user_details ID to its one active OWNER shop."""
    try:
        principal_id = int(worker_user_id)
    except (TypeError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid worker account.")
    if principal_id <= 0:
        raise HTTPException(status_code=401, detail="Invalid worker account.")

    rows = db.execute(
        text("""
            SELECT DISTINCT membership.shop_id
            FROM worker AS membership
            JOIN user_details AS worker_user
              ON worker_user.id = membership.user_id
            JOIN user_details AS shop_owner
              ON shop_owner.id = membership.shop_id
            WHERE membership.user_id = :worker_user_id
              AND membership.is_active IS TRUE
              AND UPPER(TRIM(COALESCE(worker_user.user_type, ''))) = 'WORKER'
              AND worker_user.is_active IS TRUE
              AND UPPER(TRIM(COALESCE(shop_owner.user_type, ''))) = 'OWNER'
              AND shop_owner.is_active IS TRUE
        """),
        {"worker_user_id": principal_id},
    ).mappings().all()

    shop_ids = set()
    for row in rows:
        try:
            candidate = int(row["shop_id"])
        except (KeyError, TypeError, ValueError):
            continue
        if candidate > 0:
            shop_ids.add(candidate)

    if len(shop_ids) != 1:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "WORKER_SHOP_NOT_LINKED",
                "message": (
                    "This worker account is not linked to exactly one active shop. "
                    "Ask the shop owner to verify the worker account."
                ),
            },
        )
    return next(iter(shop_ids))


def get_current_user_dict(
    credentials: HTTPAuthorizationCredentials = Depends(security_scheme),
    db: Session = Depends(get_db),
) -> dict:
    """Validate access-token subject and role; never infer owner privileges."""
    payload = decode_token(credentials.credentials)
    user_id = _validated_access_user_id(payload)
    raw_role = payload.get("role")
    role = raw_role.strip().upper() if isinstance(raw_role, str) else ""
    if role not in VALID_ROLES:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing token role.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    session_id = _require_active_access_session(
        db, credentials.credentials, payload, user_id, role
    )

    # Customer identities live in a separate table. Account activity and
    # auth_version are checked on every protected request to revoke old tokens.
    customer_auth_version = None
    if role == ROLE_CUSTOMER:
        if db is None or not hasattr(db, "query"):
            raise HTTPException(status_code=401, detail="Customer session cannot be validated.")
        from models import OnlineCustomerAuth
        customer = db.query(OnlineCustomerAuth).filter(
            OnlineCustomerAuth.id == user_id,
        ).first()
        if not customer or not customer.is_active:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Customer account is no longer active.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        try:
            token_version = int(payload.get("auth_version", 1))
            customer_auth_version = int(customer.auth_version or 1)
        except (TypeError, ValueError):
            raise HTTPException(status_code=401, detail="Invalid customer session version.")
        if token_version != customer_auth_version:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Customer session has been revoked. Please sign in again.",
                headers={"WWW-Authenticate": "Bearer"},
            )

    # Route handlers use shop_id for tenant scoping. A WORKER's authenticated
    # principal remains user_id, but their business data belongs to the linked
    # shop owner. Resolve the link here so worker_or_owner routes share one
    # authoritative tenant context.
    shop_id = user_id if role == ROLE_OWNER else None
    if role == ROLE_WORKER:
        shop_id = resolve_worker_shop_id(db, user_id)

    return {
        "user_id": user_id,
        "shop_id": shop_id,
        "role": role,
        "payload": payload,
        "session_id": session_id,
        "auth_version": customer_auth_version,
    }

# =====================
# RBAC GUARDS
# =====================
def require_role(*allowed_roles: str):
    """Factory: creates a dependency that blocks any role NOT in allowed_roles"""
    def _check(current_user: dict = Depends(get_current_user_dict)) -> dict:
        if current_user["role"] not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied. Required roles: {allowed_roles}. Your role: {current_user['role']}"
            )
        return current_user
    return _check

# Convenience guards
def owner_only(current_user: dict = Depends(require_role(ROLE_OWNER))):
    return current_user

def customer_only(current_user: dict = Depends(require_role(ROLE_CUSTOMER))):
    return current_user

def worker_or_owner(current_user: dict = Depends(require_role(ROLE_OWNER, ROLE_WORKER))):
    return current_user

def platform_admin_only(
    current_user: dict = Depends(get_current_user_dict),
    db: Session = Depends(get_db),
) -> dict:
    """Require an explicitly provisioned platform-admin membership.

    A token role, owner account, or public registration is never sufficient.
    The allowlist lives in a separate database table that app registration and
    normal account-management routes do not write.
    """
    if (
        not isinstance(current_user, dict)
        or current_user.get("role") != ROLE_OWNER
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Platform administrator access is required.",
        )

    try:
        user_id = int(current_user.get("user_id"))
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid platform administrator identity.",
        )

    from models import PlatformAdmin
    membership = db.query(PlatformAdmin).filter(
        PlatformAdmin.user_id == user_id,
        PlatformAdmin.is_active.is_(True),
    ).first()
    if membership is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Platform administrator access is required.",
        )
    return current_user


def resolve_shop_id(current_user) -> int:
    """Extract the tenant shop ID from an authenticated RBAC context."""
    if isinstance(current_user, dict):
        uid = current_user.get("shop_id")
        if uid is None:
            uid = current_user.get("user_id") or current_user.get("sub")
        if uid is None:
            raise HTTPException(status_code=401, detail="Invalid user context")
        return int(uid)
    return int(current_user)

# =====================
# RATE LIMITER (Redis-backed with local fallback)
# =====================
logger = logging.getLogger(__name__)

# These maps remain a safe local fallback for development/test environments or
# during a Redis outage. In production, set REDIS_URL so workers share limits.
_rate_limit_store: dict = defaultdict(list)  # {ip: [timestamp, ...]}
_login_fail_store: dict = defaultdict(int)   # {ip: fail_count}
_login_lockout: dict = defaultdict(float)    # {ip: unlock_timestamp}
_security_redis_client = None

RATE_LIMIT_CALLS = int(os.getenv("RATE_LIMIT_CALLS", 100))
RATE_LIMIT_WINDOW_SECS = int(os.getenv("RATE_LIMIT_WINDOW_SECS", 60))
LOGIN_MAX_FAILS = int(os.getenv("LOGIN_MAX_FAILS", 5))
LOGIN_LOCKOUT_SECS = int(os.getenv("LOGIN_LOCKOUT_SECS", 300))


def _get_security_redis_client():
    """Create a lazy Redis client when REDIS_URL is configured."""
    global _security_redis_client
    if _security_redis_client is not None:
        return _security_redis_client
    url = os.getenv("REDIS_URL", "").strip()
    if not url:
        return None
    try:
        _security_redis_client = redis_module.Redis.from_url(
            url,
            decode_responses=True,
            socket_connect_timeout=0.2,
            socket_timeout=0.2,
        )
    except Exception as exc:
        # A malformed/missing Redis endpoint should not make authentication
        # routes unavailable; callers will use the bounded in-memory fallback.
        logger.warning("Unable to configure shared security limiter (%s)", type(exc).__name__)
        return None
    return _security_redis_client


def _security_ip_key(ip: str) -> str:
    # Avoid writing raw IP addresses into Redis key names.
    return hashlib.sha256((ip or "unknown").encode("utf-8")).hexdigest()[:32]


def _shared_rate_limits_required() -> bool:
    return os.getenv("REQUIRE_DISTRIBUTED_RATE_LIMITING", "").strip().lower() in {
        "1", "true", "yes", "on"
    }


def _shared_rate_limiter_unavailable() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Shared rate limiting is temporarily unavailable. Please retry.",
    )


def check_rate_limit(request: Request):
    """Block over-limit IPs; production may require the shared Redis counter."""
    from rate_limiter import get_client_ip

    ip = get_client_ip(request)
    now = time.time()
    window = max(1, RATE_LIMIT_WINDOW_SECS)
    redis_client = _get_security_redis_client()

    if redis_client is None and _shared_rate_limits_required():
        raise _shared_rate_limiter_unavailable()

    if redis_client is not None:
        bucket = int(now // window)
        key = f"retail_mind:security:rate:{bucket}:{_security_ip_key(ip)}"
        try:
            current_count = int(redis_client.incr(key))
            redis_client.expire(key, window * 2)
            if current_count > RATE_LIMIT_CALLS:
                raise HTTPException(
                    status_code=429,
                    detail=f"Too many requests. Limit: {RATE_LIMIT_CALLS} per {window}s. Slow down!",
                )
            return
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning(
                "Shared request rate limiter unavailable (%s)",
                type(exc).__name__,
            )
            if _shared_rate_limits_required():
                raise _shared_rate_limiter_unavailable()

    window_start = now - window
    _rate_limit_store[ip] = [
        timestamp for timestamp in _rate_limit_store[ip]
        if timestamp > window_start
    ]
    if len(_rate_limit_store[ip]) >= RATE_LIMIT_CALLS:
        raise HTTPException(
            status_code=429,
            detail=f"Too many requests. Limit: {RATE_LIMIT_CALLS} per {window}s. Slow down!",
        )
    _rate_limit_store[ip].append(now)


def check_login_lockout(ip: str):
    """Raise 429 for a lockout; fail closed when shared Redis is mandatory."""
    redis_client = _get_security_redis_client()
    if redis_client is None and _shared_rate_limits_required():
        raise _shared_rate_limiter_unavailable()

    if redis_client is not None:
        lockout_key = f"retail_mind:security:login-lockout:{_security_ip_key(ip)}"
        try:
            if redis_client.get(lockout_key):
                ttl = int(redis_client.ttl(lockout_key) or 0)
                secs_remaining = ttl if ttl > 0 else LOGIN_LOCKOUT_SECS
                raise HTTPException(
                    status_code=429,
                    detail=f"Too many failed login attempts. Try again in {secs_remaining} seconds.",
                )
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning(
                "Shared login lockout unavailable (%s)",
                type(exc).__name__,
            )
            if _shared_rate_limits_required():
                raise _shared_rate_limiter_unavailable()

    if _login_lockout[ip] > time.time():
        secs_remaining = max(1, int(_login_lockout[ip] - time.time()))
        raise HTTPException(
            status_code=429,
            detail=f"Too many failed login attempts. Try again in {secs_remaining} seconds.",
        )


def record_login_failure(ip: str):
    """Record failed logins in Redis; local state is non-production fallback only."""
    redis_client = _get_security_redis_client()
    if redis_client is None and _shared_rate_limits_required():
        raise _shared_rate_limiter_unavailable()

    if redis_client is not None:
        failures_key = f"retail_mind:security:login-failures:{_security_ip_key(ip)}"
        lockout_key = f"retail_mind:security:login-lockout:{_security_ip_key(ip)}"
        try:
            failures = int(redis_client.incr(failures_key))
            redis_client.expire(failures_key, max(1, LOGIN_LOCKOUT_SECS))
            if failures >= LOGIN_MAX_FAILS:
                redis_client.set(lockout_key, "1", ex=max(1, LOGIN_LOCKOUT_SECS))
                redis_client.delete(failures_key)
            return
        except Exception as exc:
            logger.warning(
                "Shared login failure counter unavailable (%s)",
                type(exc).__name__,
            )
            if _shared_rate_limits_required():
                raise _shared_rate_limiter_unavailable()

    _login_fail_store[ip] += 1
    if _login_fail_store[ip] >= LOGIN_MAX_FAILS:
        _login_lockout[ip] = time.time() + LOGIN_LOCKOUT_SECS
        _login_fail_store[ip] = 0


def record_login_success(ip: str):
    """Clear lockout state; fail closed when Redis is the required authority."""
    redis_client = _get_security_redis_client()
    if redis_client is None and _shared_rate_limits_required():
        raise _shared_rate_limiter_unavailable()

    if redis_client is not None:
        try:
            redis_client.delete(
                f"retail_mind:security:login-failures:{_security_ip_key(ip)}",
                f"retail_mind:security:login-lockout:{_security_ip_key(ip)}",
            )
        except Exception as exc:
            logger.warning(
                "Shared login success reset unavailable (%s)",
                type(exc).__name__,
            )
            if _shared_rate_limits_required():
                raise _shared_rate_limiter_unavailable()

    _login_fail_store[ip] = 0
    _login_lockout[ip] = 0

# =====================
# INPUT NORMALIZATION
# =====================
def sanitize_input(value: str, field_name: str = "input") -> str:
    """Normalize free text without treating SQL/XSS keywords as executable code.

    SQL safety must come from bound parameters/ORM expressions. HTML and
    JavaScript output must be encoded at the rendering sink for its context;
    stripping arbitrary words or punctuation here corrupts legitimate shop data.
    The field_name argument remains for backward compatibility with callers.
    """
    if not isinstance(value, str):
        return value
    return value.strip()

# =====================
# DATA MASKING UTILITIES
# =====================
def mask_phone(phone: str) -> str:
    """Mask phone number for logs: 9876543210 → 98****3210"""
    if not phone or len(phone) < 6:
        return "****"
    return phone[:2] + "*" * (len(phone) - 4) + phone[-4:]

def mask_upi(upi_id: str) -> str:
    """Mask UPI ID for logs: user@bank → us**@bank"""
    if not upi_id or "@" not in upi_id:
        return "****"
    parts = upi_id.split("@")
    return parts[0][:2] + "**@" + parts[1]

def mask_email(email: str) -> str:
    """Mask email for logs: user@example.com → us**@example.com"""
    if not email or "@" not in email:
        return "****"
    parts = email.split("@")
    return parts[0][:2] + "**@" + parts[1]
