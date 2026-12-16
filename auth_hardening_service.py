"""
Authentication Hardening Service
Implements token rotation, secure session management, and enhanced authentication security.
"""

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from sqlalchemy.orm import Session
from sqlalchemy import and_, or_
from pydantic import BaseModel, Field, validator
from typing import Optional, List
from datetime import datetime, timedelta
from datetime_utils import is_before_utc, utc_now_naive
from passlib.context import CryptContext
import jwt
import secrets
import logging

from db import get_db
from models import User, RefreshToken, SessionToken, ShopProfile
from security import (
    verify_password, hash_password, get_current_user,
    ROLE_OWNER, VALID_ROLES, check_login_lockout,
    record_login_failure, record_login_success, token_fingerprint,
)
from rate_limiter import rate_limit_endpoint, get_client_ip, ip_rate_limiter

router = APIRouter(prefix="/api/auth-hardened", tags=["authentication hardened"])
logger = logging.getLogger(__name__)

# Security configuration — use same SECRET_KEY as main security.py to avoid token invalidation on restart
import os as _os
SECRET_KEY = _os.getenv("SECRET_KEY")

# 🔒 CRITICAL SECURITY: Validate SECRET_KEY before starting
if not SECRET_KEY:
    logger.error("CRITICAL: SECRET_KEY environment variable not set!")
    logger.error("Auth hardening service cannot start without secure key configuration.")
    logger.error("Set SECRET_KEY environment variable with at least 32 random characters.")
    raise RuntimeError("SECRET_KEY environment variable is required for security")

# Validate SECRET_KEY length
if len(SECRET_KEY) < 32:
    logger.error(f"CRITICAL: SECRET_KEY is too short ({len(SECRET_KEY)} chars, must be at least 32 characters)")
    raise RuntimeError("SECRET_KEY must be at least 32 characters for security")

logger.info("✅ SECRET_KEY validated successfully for auth hardening service")

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 30
REFRESH_TOKEN_EXPIRE_DAYS = 7

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth-hardened/swagger-login")


# ==================== PYDANTIC MODELS ====================

class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int
    refresh_expires_in: int


class TokenRefreshRequest(BaseModel):
    refresh_token: str


class UserRegistration(BaseModel):
    email: str
    password: str
    user_name: str
    
    @validator('password')
    def validate_password_strength(cls, v):
        if len(v) < 8:
            raise ValueError('Password must be at least 8 characters')
        if not any(c.isupper() for c in v):
            raise ValueError('Password must contain at least one uppercase letter')
        if not any(c.islower() for c in v):
            raise ValueError('Password must contain at least one lowercase letter')
        if not any(c.isdigit() for c in v):
            raise ValueError('Password must contain at least one digit')
        return v


class LoginResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    user_id: int
    email: str
    user_name: str


class LogoutResponse(BaseModel):
    message: str
    logged_out_devices: int


# ==================== AUTHENTICATION ENDPOINTS ====================

@router.post("/register", response_model=LoginResponse)
@rate_limit_endpoint(max_requests=3, window_seconds=60)
def register_user(
    user_data: UserRegistration,
    request: Request,
    db: Session = Depends(get_db)
):
    """
    Enhanced user registration with password strength validation.
    """
    try:
        # Check if email already exists
        from sqlalchemy import func
        normalized_email = user_data.email.strip().lower()
        existing_user = db.query(User).filter(
            func.lower(User.email) == normalized_email
        ).first()
        if existing_user:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Email already registered"
            )
        
        # Hash password with bcrypt
        hashed_password = hash_password(user_data.password)
        
        # Create new user
        new_user = User(
            user_name=user_data.user_name,
            email=normalized_email,
            password=hashed_password,
            user_type=ROLE_OWNER,
            is_active=True,
        )

        # A new owner must have a shop profile before receiving an authenticated
        # session. Create both records in the same transaction.
        db.add(new_user)
        db.flush()
        db.add(
            ShopProfile(
                shop_id=new_user.id,
                shop_name=f"{user_data.user_name}'s Shop"[:200],
                email=normalized_email,
            )
        )

        # Persist token and session records in the same transaction as the
        # account/profile, so registration cannot leave a half-created account.
        access_token, refresh_token = _create_tokens(
            new_user.id, new_user.email, new_user.user_type
        )
        _store_refresh_token(db, new_user.id, refresh_token)
        db.flush()
        _create_session_token(db, new_user.id, access_token, refresh_token)

        db.commit()
        db.refresh(new_user)
        
        logger.info("New user registered: user_id=%s", new_user.id)
        
        return LoginResponse(
            access_token=access_token,
            refresh_token=refresh_token,
            user_id=new_user.id,
            email=new_user.email,
            user_name=new_user.user_name
        )
        
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Registration failed: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Registration failed"
        )


class HardenedLoginRequest(BaseModel):
    email: str
    password: str

@router.post("/login", response_model=LoginResponse)
@rate_limit_endpoint(max_requests=5, window_seconds=60)
def login_user(
    login_data: HardenedLoginRequest,
    request: Request,
    db: Session = Depends(get_db)
):
    """
    Enhanced login with email/password (not username).
    Implements rate limiting and account lockout after failed attempts.
    """
    try:
        ip = get_client_ip(request)
        if ip_rate_limiter.is_blocked(ip):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many failed login attempts. Please try again later.",
            )
        check_login_lockout(ip)

        # Find user by email without case-sensitive account lookup.
        from sqlalchemy import func
        normalized_email = login_data.email.strip().lower()
        user = db.query(User).filter(func.lower(User.email) == normalized_email).first()

        if not user or not verify_password(login_data.password, user.password):
            ip_rate_limiter.record_failure(ip)
            record_login_failure(ip)
            logger.warning("Failed hardened login attempt")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Incorrect email or password",
                headers={"WWW-Authenticate": "Bearer"},
            )

        if not user.is_active:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Account is deactivated. Please contact support.",
            )

        role = str(getattr(user, "user_type", "") or "").strip().upper()
        if role not in VALID_ROLES:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Account role is invalid. Please contact support.",
            )

        ip_rate_limiter.record_success(ip)
        record_login_success(ip)

        # Generate role-bearing tokens accepted by the shared RBAC dependencies.
        access_token, refresh_token = _create_tokens(user.id, user.email, role)
        
        # Store refresh token (rotation)
        _store_refresh_token(db, user.id, refresh_token)
        
        # Create the access-session link and persist both token records before
        # returning. The shared auth dependency rejects tracked JWTs without an
        # active SessionToken row.
        _create_session_token(db, user.id, access_token, refresh_token)
        db.commit()

        logger.info("User logged in: user_id=%s", user.id)
        
        return LoginResponse(
            access_token=access_token,
            refresh_token=refresh_token,
            user_id=user.id,
            email=user.email,
            user_name=user.user_name
        )
        
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error("Login failed: %s", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Login failed"
        )


@router.post("/refresh", response_model=TokenResponse)
def refresh_token(
    token_request: TokenRefreshRequest,
    db: Session = Depends(get_db)
):
    """
    Token refresh with rotation.
    Invalidates old refresh token and issues new pair.
    """
    try:
        # Validate refresh token
        refresh_token_record = db.query(RefreshToken).filter(
            RefreshToken.token_hash == token_fingerprint(token_request.refresh_token),
            RefreshToken.is_valid == True
        ).with_for_update().first()
        
        if not refresh_token_record:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid refresh token"
            )
        
        # Check if token is expired
        if is_before_utc(refresh_token_record.expires_at):
            refresh_token_record.is_valid = False
            db.commit()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Refresh token expired"
            )
        
        # Get user
        user = db.query(User).filter(
            User.id == refresh_token_record.user_id
        ).with_for_update().first()
        if not user or not user.is_active:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="User not found or inactive"
            )

        role = str(getattr(user, "user_type", "") or "").strip().upper()
        if role not in VALID_ROLES:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Account role is invalid."
            )

        # Invalidate old refresh token (rotation).
        refresh_token_record.is_valid = False

        # Generate new tokens with the current database role.
        new_access_token, new_refresh_token = _create_tokens(user.id, user.email, role)
        
        # Store new refresh token
        _store_refresh_token(db, user.id, new_refresh_token)
        
        # Rotate only the session linked to the refresh token being consumed.
        # Never replace an arbitrary active session for this user: that could
        # overwrite a different device's access token.
        _update_session_token(
            db,
            user.id,
            new_access_token,
            new_refresh_token,
            previous_refresh_token_id=refresh_token_record.id,
        )
        
        db.commit()
        
        return TokenResponse(
            access_token=new_access_token,
            refresh_token=new_refresh_token,
            expires_in=ACCESS_TOKEN_EXPIRE_MINUTES * 60,
            refresh_expires_in=REFRESH_TOKEN_EXPIRE_DAYS * 24 * 60 * 60
        )
        
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Token refresh failed: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Token refresh failed"
        )


@router.post("/logout", response_model=LogoutResponse)
def logout_user(
    token: str = Depends(oauth2_scheme),
    db: Session = Depends(get_db)
):
    """
    Logout current device by invalidating session token.
    """
    try:
        # Invalidate session token
        session = db.query(SessionToken).filter(
            SessionToken.access_token_hash == token_fingerprint(token),
            SessionToken.is_active == True
        ).first()
        
        if session:
            session.is_active = False
            if session.refresh_token_id:
                db.query(RefreshToken).filter(
                    RefreshToken.id == session.refresh_token_id,
                    RefreshToken.is_valid == True,
                ).update({"is_valid": False}, synchronize_session=False)
            db.commit()

        return LogoutResponse(
            message="Logged out successfully",
            logged_out_devices=1 if session else 0
        )

    except Exception as e:
        db.rollback()
        logger.error("Logout failed: %s", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Logout failed"
        )


@router.post("/logout-all", response_model=LogoutResponse)
def logout_all_devices(
    user_id: int = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Logout all devices by invalidating all session and refresh tokens.
    """
    try:
        # Invalidate all session tokens
        sessions = db.query(SessionToken).filter(
            SessionToken.user_id == user_id,
            SessionToken.is_active == True
        ).all()
        
        logged_out_count = len(sessions)
        for session in sessions:
            session.is_active = False
        
        # Invalidate all refresh tokens
        refresh_tokens = db.query(RefreshToken).filter(
            RefreshToken.user_id == user_id,
            RefreshToken.is_valid == True
        ).all()
        
        for rt in refresh_tokens:
            rt.is_valid = False
        
        db.commit()
        
        logger.info(f"User {user_id} logged out from all devices: {logged_out_count} sessions")
        
        return LogoutResponse(
            message="Logged out from all devices successfully",
            logged_out_devices=logged_out_count
        )
        
    except Exception as e:
        db.rollback()
        logger.error(f"Logout all failed: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Logout all failed"
        )


@router.get("/active-sessions/{user_id}")
def get_active_sessions(
    user_id: int,
    current_user: int = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Return session metadata only to the authenticated owner who owns it."""
    if user_id != current_user:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot view sessions for another user.",
        )

    try:
        sessions = db.query(SessionToken).filter(
            SessionToken.user_id == user_id,
            SessionToken.is_active == True
        ).all()
        
        return {
            "user_id": user_id,
            "active_sessions": len(sessions),
            "sessions": [
                {
                    "device_id": s.device_id,
                    "last_activity": s.last_activity.isoformat() if s.last_activity else None,
                    "created_at": s.last_activity.isoformat() if s.last_activity else None
                }
                for s in sessions
            ]
        }
        
    except Exception as e:
        logger.error(f"Get active sessions failed: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to get active sessions"
        )


# ==================== HELPER FUNCTIONS ====================

def _create_tokens(user_id: int, email: str, role: str) -> tuple[str, str]:
    """Create role-bearing access and refresh tokens for shared RBAC validation."""
    normalized_role = str(role or "").strip().upper()
    if normalized_role not in VALID_ROLES:
        raise ValueError("Cannot issue a token for an invalid account role.")

    # Access token
    access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token_payload = {
        "sub": str(user_id),
        "email": email,
        "role": normalized_role,
        "user_type": normalized_role,
        "type": "access",
        "jti": secrets.token_urlsafe(32),
        "iat": utc_now_naive(),
        "exp": utc_now_naive() + access_token_expires
    }
    access_token = jwt.encode(access_token_payload, SECRET_KEY, algorithm=ALGORITHM)
    
    # Refresh token
    refresh_token_expires = timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS)
    refresh_token_payload = {
        "sub": str(user_id),
        "email": email,
        "role": normalized_role,
        "user_type": normalized_role,
        "type": "refresh",
        "exp": utc_now_naive() + refresh_token_expires,
        "jti": secrets.token_urlsafe(32)  # Unique identifier for rotation
    }
    refresh_token = jwt.encode(refresh_token_payload, SECRET_KEY, algorithm=ALGORITHM)
    
    return access_token, refresh_token


def _store_refresh_token(db: Session, user_id: int, token: str):
    """Store refresh token in database"""
    expires_at = utc_now_naive() + timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS)
    
    refresh_token_record = RefreshToken(
        user_id=user_id,
        token_hash=token_fingerprint(token),
        expires_at=expires_at,
        is_valid=True
    )
    
    db.add(refresh_token_record)
    # SessionLocal uses autoflush=False; flush so the session-link lookup below
    # can see this token within the current transaction.
    db.flush()


def _create_session_token(db: Session, user_id: int, access_token: str, refresh_token: str):
    """Create session token linking access and refresh tokens"""
    # Get refresh token record
    refresh_record = db.query(RefreshToken).filter(
        RefreshToken.token_hash == token_fingerprint(refresh_token)
    ).first()
    
    session_token = SessionToken(
        user_id=user_id,
        access_token_hash=token_fingerprint(access_token),
        refresh_token_id=refresh_record.id if refresh_record else None,
        device_id=secrets.token_hex(8),
        is_active=True
    )
    
    db.add(session_token)


def _update_session_token(
    db: Session,
    user_id: int,
    new_access_token: str,
    new_refresh_token: str,
    previous_refresh_token_id: int,
):
    """Rotate the exact device session associated with the consumed refresh token."""
    refresh_record = db.query(RefreshToken).filter(
        RefreshToken.token_hash == token_fingerprint(new_refresh_token),
        RefreshToken.user_id == user_id,
    ).first()
    if refresh_record is None:
        raise ValueError("New refresh token was not persisted.")

    session = db.query(SessionToken).filter(
        SessionToken.user_id == user_id,
        SessionToken.refresh_token_id == previous_refresh_token_id,
        SessionToken.is_active == True,
    ).with_for_update().first()

    if session:
        session.access_token_hash = token_fingerprint(new_access_token)
        session.refresh_token_id = refresh_record.id
        session.last_activity = utc_now_naive()
    else:
        # Compatibility for refresh records from older clients that were never
        # linked to a session row. Create a new session instead of hijacking a
        # different active device session.
        _create_session_token(db, user_id, new_access_token, new_refresh_token)


# Experimental password-reset endpoints are deliberately retained only as
# explicit HTTP 410 responses by password_reset_security.py. Do not restore
# token/OTP proof registration here without a server-controlled email proof
# boundary and regression tests.
try:
    from password_reset_security import attach_password_reset_security_routes
    attach_password_reset_security_routes(router)
except Exception:
    logger.exception("Failed to attach secure password-reset routes")
    raise
