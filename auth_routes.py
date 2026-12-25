import logging
import math
from datetime import datetime
from datetime_utils import utc_now_naive
from fastapi import APIRouter, Depends, HTTPException, status, BackgroundTasks, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
import requests

from db import get_db
from models import User, ShopProfile, Worker, EmailOtpChallenge, RefreshToken, SessionToken
from security import hash_password, verify_password, create_access_token, create_refresh_token, ROLE_OWNER, VALID_ROLES, get_current_user, check_login_lockout, record_login_failure, record_login_success
from subscription_entitlements import start_shop_trial
from jwt_session_service import persist_jwt_session, rotate_jwt_refresh_token
from email_notifications import EmailNotificationService
from rate_limiter import (
    rate_limit_endpoint, get_client_ip, ip_rate_limiter,
    enforce_keyed_rate_limit, check_keyed_failure_limit,
    record_keyed_failure, clear_keyed_failures,
    enforce_password_reset_delivery_budget,
)
import random
import time
from typing import Optional
import hashlib
import secrets
from datetime import timedelta
from models import PasswordReset
from jwt import InvalidTokenError as JWTError  # Preserve refresh-token validation handling
from otp_security import otp_fingerprint
from worker_pins import ensure_unique_worker_pin

router = APIRouter()
logger = logging.getLogger(__name__)

class UserCreate(BaseModel):
    username: str
    password: str
    email: str
    user_type: Optional[str] = "OWNER"
    role: Optional[str] = "OWNER"
    is_active: Optional[bool] = True
    shop_name: Optional[str] = None

class UserLogin(BaseModel):
    # Accept both the current email field and the legacy username field.
    # A username value that is email-shaped is still treated as an email.
    email: Optional[str] = None
    username: Optional[str] = None
    password: str

class GoogleLoginRequest(BaseModel):
    # The current web client sends a Google OAuth access token as google_token.
    # Optional browser profile fields are accepted for compatibility only.
    google_token: str
    email: Optional[str] = None
    name: Optional[str] = None
    photo_url: Optional[str] = None

class RefreshTokenRequest(BaseModel):
    refresh_token: str

@router.post("/register")
def register(user: UserCreate, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    # Email is required and must be unique (we treat email as the primary login identifier)
    if not user.email or user.email.strip() == "":
        raise HTTPException(status_code=400, detail="Email is required")

    from sqlalchemy import func
    from sqlalchemy.exc import SQLAlchemyError

    # Public self-registration is owner-only. Customer accounts use
    # /store/customer/register and worker accounts are provisioned by an owner.
    # Accepting CUSTOMER or WORKER here would let an anonymous caller mint a
    # signed token with elevated application permissions.
    requested_role = str(user.user_type or ROLE_OWNER).strip().upper()
    requested_legacy_role = str(user.role or ROLE_OWNER).strip().upper()
    if requested_role != ROLE_OWNER or requested_legacy_role != ROLE_OWNER:
        raise HTTPException(
            status_code=403,
            detail="Public registration is owner-only. Customer and worker accounts must use their dedicated flows.",
        )

    # Check email uniqueness (case-insensitive) — return 409 Conflict
    if db.query(User).filter(func.lower(User.email) == user.email.strip().lower()).first():
        raise HTTPException(status_code=409, detail="This email is already registered. Please login instead.")

    # Usernames and shop names are display labels, not account identifiers.
    # Only email is globally unique; tenant identity is the generated user id.

    # Hash password securely
    hashed_password = hash_password(user.password)

    # Create new user AND shop profile atomically to avoid partial registration
    try:
        # Use a nested transaction (SAVEPOINT) so this handler can be called
        # even when the session already has an active transaction.
        with db.begin_nested():
            new_user = User(
                user_name=user.username,
                email=user.email.strip().lower(),  # Store email in lowercase for consistency
                password=hashed_password,
                user_type=requested_role,
                # Public users cannot create a disabled or privileged account.
                is_active=True
            )
            db.add(new_user)
            db.flush()  # ensure new_user.id is populated

            # Auto-create Shop Profile only if they are an OWNER
            if new_user.user_type == ROLE_OWNER:
                shop_name_value = user.shop_name.strip() if user.shop_name and user.shop_name.strip() else f"{user.username}'s Shop"
                shop_profile = ShopProfile(shop_id=new_user.id, shop_name=shop_name_value)
                db.add(shop_profile)
                start_shop_trial(db, new_user.id)

        # Refresh to load generated fields and persist the user/shop to the database
        db.refresh(new_user)
        # Commit the transaction so a separate login request can see the newly created user
        try:
            db.commit()
        except Exception:
            # In case commit fails, rollback to leave DB in a consistent state
            db.rollback()
            raise
    except Exception as e:
        # Log full stack trace for debugging and rollback
        logger.exception("Registration failed: unexpected error")
        try:
            db.rollback()
        except Exception:
            logger.warning("Rollback failed during registration error handling")
        # Return a generic message to the client while preserving details in server logs
        raise HTTPException(status_code=500, detail="Registration failed: internal server error (see server logs)")

    # Send Welcome Email with Credentials in the background
    try:
        subject, body = EmailNotificationService.welcome_credentials_template(user.username, "[HIDDEN FOR SECURITY]", "Shop Owner")
        background_tasks.add_task(
            EmailNotificationService.send_email,
            recipient_email=user.email,
            subject=subject,
            body=body
        )
    except Exception as e:
        logger.error(f"Failed to queue welcome email: {e}")

    # Generate access token for immediate login after registration
    access_token = create_access_token(
        data={"sub": str(new_user.id), "role": new_user.user_type, "user_type": new_user.user_type}
    )
    # Match the login response contract so newly registered users can refresh
    # their session without being forced to log in again after access-token expiry.
    refresh_token = create_refresh_token(new_user.id, new_user.user_type)
    persist_jwt_session(db, new_user.id, access_token, refresh_token, device_id="registration")
    try:
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Failed to persist authenticated session")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to establish a secure session. Please try again.",
        )

    registered_profile = (
        db.query(ShopProfile)
        .filter(ShopProfile.shop_id == new_user.id)
        .first()
    )

    return {
        "msg": "User registered successfully",
        "user_id": new_user.id,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "role": new_user.user_type,
        "user_type": new_user.user_type,
        "username": new_user.user_name,
        "shop_profile": {
            "id": registered_profile.id,
            "shop_id": registered_profile.shop_id,
            "shop_name": registered_profile.shop_name,
            "logo_url": registered_profile.logo_url,
        } if registered_profile else None,
    }

class SendOTPRequest(BaseModel):
    email: str
    purpose: Optional[str] = "Verification"

class VerifyOTPRequest(BaseModel):
    email: str
    otp: str


class StoreResetOTPRequest(BaseModel):
    email: str
    otp: str


class VerifyResetOTPRequest(BaseModel):
    email: str
    otp: str
    password: str = Field(..., min_length=8, max_length=128)

    @field_validator("password")
    @classmethod
    def password_not_blank(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("Password must be at least 8 non-whitespace characters.")
        return v


class OwnerOTPRequest(BaseModel):
    email: Optional[str] = None
    purpose: Optional[str] = "Owner Verification"

class ResetWorkerPinRequest(BaseModel):
    email: Optional[str] = None
    otp: str
    worker_id: int
    new_pin: str


class VerifyWorkerPinRequest(BaseModel):
    pin: str = Field(..., min_length=4, max_length=4)


class StoreResetOTPRequestLegacy(BaseModel):
    email: str
    otp: str


class RequestPasswordReset(BaseModel):
    email: str


PASSWORD_RESET_OTP_PURPOSE = "PASSWORD_RESET_OTP"
OWNER_VERIFICATION_OTP_PURPOSE = "OWNER_VERIFICATION_OTP"


def _hash_otp(otp: str, purpose: str = "generic") -> str:
    """Return a peppered, purpose-bound digest; never persist a six-digit OTP."""
    return otp_fingerprint(otp, purpose=purpose)


def _new_otp() -> str:
    return f"{secrets.randbelow(900000) + 100000:06d}"


def _expire_pending_otps(db: Session, user_id: int, purpose: str) -> None:
    """Invalidate earlier OTPs but retain recent issuance records for throttling."""
    now = utc_now_naive()
    db.query(PasswordReset).filter(
        PasswordReset.user_id == user_id,
        PasswordReset.description == purpose,
        PasswordReset.created_at < now - timedelta(days=30),
    ).delete(synchronize_session=False)
    db.query(PasswordReset).filter(
        PasswordReset.user_id == user_id,
        PasswordReset.description == purpose,
        PasswordReset.expires_at > now,
    ).update(
        {"expires_at": now},
        synchronize_session=False,
    )


def _delete_pending_otps(db: Session, user_id: int, purpose: str) -> int:
    """Delete all reset records for one user and purpose after a successful reset."""
    return db.query(PasswordReset).filter(
        PasswordReset.user_id == user_id,
        PasswordReset.description == purpose,
    ).delete(synchronize_session=False)


def _store_db_otp(db: Session, user_id: int, otp: str, purpose: str, minutes: int = 5) -> None:
    _expire_pending_otps(db, user_id, purpose)
    db.add(
        PasswordReset(
            user_id=user_id,
            token_hash=_hash_otp(otp, purpose=purpose),
            expires_at=utc_now_naive() + timedelta(minutes=minutes),
            description=purpose,
        )
    )


def _find_db_otp(db: Session, user_id: int, otp: str, purpose: str):
    """Verify the newest active user-scoped OTP and persist invalid attempts."""
    record = db.query(PasswordReset).filter(
        PasswordReset.user_id == user_id,
        PasswordReset.description == purpose,
        PasswordReset.expires_at > utc_now_naive(),
    ).order_by(PasswordReset.id.desc()).with_for_update().first()
    if not record:
        return None

    if record.attempts >= 5:
        db.delete(record)
        db.commit()
        return None

    supplied_hash = _hash_otp(otp, purpose=purpose)
    if not secrets.compare_digest(record.token_hash, supplied_hash):
        record.attempts += 1
        if record.attempts >= 5:
            db.delete(record)
        try:
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("Failed to persist owner OTP attempt")
            raise HTTPException(status_code=500, detail="Unable to verify owner OTP")
        return None

    return record


otp_cache = {}


@router.post("/send-otp")
@rate_limit_endpoint(max_requests=3, window_seconds=60)
def send_otp(
    otp_request: SendOTPRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    normalized_email = otp_request.email.strip().lower()
    if not normalized_email or len(normalized_email) > 255:
        raise HTTPException(status_code=400, detail="Valid email is required")

    purpose = (otp_request.purpose or "Verification").strip() or "Verification"
    purpose = purpose[:64]
    now = utc_now_naive()

    # Enforce per-email send limits as well as per-IP decorator limits. This
    # prevents distributed IPs from repeatedly mailing the same recipient.
    recent_count = db.query(EmailOtpChallenge).filter(
        EmailOtpChallenge.email == normalized_email,
        EmailOtpChallenge.created_at >= now - timedelta(minutes=10),
    ).count()
    if recent_count >= 3:
        raise HTTPException(
            status_code=429,
            detail="OTP request limit reached. Please try again later.",
        )

    # Verification accepts email + OTP only, so there must be exactly one
    # active challenge per email regardless of the email-template purpose.
    db.query(EmailOtpChallenge).filter(
        EmailOtpChallenge.email == normalized_email,
        EmailOtpChallenge.used_at.is_(None),
    ).update(
        {"used_at": now},
        synchronize_session=False,
    )

    otp_code = _new_otp()
    challenge = EmailOtpChallenge(
        email=normalized_email,
        purpose=purpose,
        otp_hash=_hash_otp(otp_code, purpose=purpose),
        expires_at=now + timedelta(minutes=5),
        attempts=0,
    )
    db.add(challenge)
    try:
        db.commit()
        db.refresh(challenge)
    except Exception:
        db.rollback()
        logger.exception("Failed to persist email OTP challenge")
        raise HTTPException(status_code=500, detail="Unable to create OTP challenge")

    recipient = db.query(User).filter(func.lower(func.trim(User.email)) == normalized_email).first()
    recipient_name = recipient.user_name if recipient else "there"
    subject, body, html_body = EmailNotificationService.send_otp_template(
        otp_code,
        purpose,
        name=recipient_name,
        email=normalized_email,
        expiry_minutes=5,
    )
    try:
        success = EmailNotificationService.send_email(
            recipient_email=normalized_email,
            subject=subject,
            body=body,
            html_body=html_body,
        )
        if not success:
            db.query(EmailOtpChallenge).filter(
                EmailOtpChallenge.id == challenge.id
            ).update({"used_at": utc_now_naive()}, synchronize_session=False)
            db.commit()
            raise HTTPException(
                status_code=503,
                detail="OTP delivery is currently unavailable. Please try again later.",
            )
        # Do not emit the email address or OTP into application logs.
        logger.info("Backend email OTP sent successfully")
        return {"msg": "OTP sent successfully"}
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.exception("Email OTP delivery failed")
        try:
            db.query(EmailOtpChallenge).filter(
                EmailOtpChallenge.id == challenge.id
            ).update({"used_at": utc_now_naive()}, synchronize_session=False)
            db.commit()
        except Exception:
            db.rollback()
            logger.error("Failed to invalidate undelivered email OTP challenge")
        raise HTTPException(
            status_code=503,
            detail="OTP delivery is currently unavailable. Please try again later.",
        )


@router.post("/verify-otp")
@rate_limit_endpoint(max_requests=8, window_seconds=60)
def verify_otp(
    otp_request: VerifyOTPRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    normalized_email = otp_request.email.strip().lower()
    if not normalized_email or len(normalized_email) > 255:
        raise HTTPException(status_code=400, detail="Valid email is required")

    now = utc_now_naive()
    record = db.query(EmailOtpChallenge).filter(
        EmailOtpChallenge.email == normalized_email,
        EmailOtpChallenge.used_at.is_(None),
        EmailOtpChallenge.expires_at > now,
    ).order_by(EmailOtpChallenge.created_at.desc(), EmailOtpChallenge.id.desc()).first()

    if not record:
        raise HTTPException(status_code=400, detail="OTP not requested or expired")

    if record.attempts >= 5:
        record.used_at = now
        db.commit()
        raise HTTPException(status_code=400, detail="OTP attempt limit exceeded. Request a new OTP.")

    supplied_otp = otp_request.otp.strip()
    is_valid_format = bool(__import__("re").fullmatch(r"\d{6}", supplied_otp))
    matches = is_valid_format and secrets.compare_digest(
        record.otp_hash,
        _hash_otp(supplied_otp, purpose=record.purpose),
    )
    if not matches:
        record.attempts += 1
        if record.attempts >= 5:
            record.used_at = now
        try:
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("Failed to persist email OTP attempt")
            raise HTTPException(status_code=500, detail="Unable to verify OTP")
        raise HTTPException(status_code=400, detail="Invalid OTP")

    record.used_at = now
    try:
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Failed to consume email OTP challenge")
        raise HTTPException(status_code=500, detail="Unable to verify OTP")

    return {"msg": "OTP verified successfully"}


@router.post("/reset-worker-pin")
@rate_limit_endpoint(max_requests=5, window_seconds=60)
def reset_worker_pin(
    pin_request: ResetWorkerPinRequest,
    request: Request,
    current_user: int = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Reset a worker attendance PIN after owner-email OTP verification."""
    normalized_email = pin_request.email.strip().lower()
    new_pin = pin_request.new_pin.strip()

    if not __import__("re").fullmatch(r"[0-9]{4}", new_pin):
        raise HTTPException(status_code=400, detail="Worker PIN must be exactly 4 digits")

    user = db.query(User).filter(User.id == current_user).first()
    if not user:
        raise HTTPException(status_code=401, detail="Authenticated owner not found")

    if (user.email or "").strip().lower() != normalized_email:
        raise HTTPException(
            status_code=403,
            detail="Verification email does not match the logged-in account",
        )

    record = _find_db_otp(
        db,
        user_id=user.id,
        otp=pin_request.otp,
        purpose=OWNER_VERIFICATION_OTP_PURPOSE,
    )
    if not record:
        raise HTTPException(status_code=400, detail="Invalid or expired owner verification OTP")

    worker = db.query(Worker).filter(
        Worker.id == pin_request.worker_id,
        Worker.shopkeeper_id == current_user,
    ).with_for_update().first()
    if not worker:
        raise HTTPException(status_code=404, detail="Worker not found")

    new_pin = ensure_unique_worker_pin(
        db, shop_id=current_user, pin=new_pin, exclude_worker_id=worker.id
    )
    worker.pin = new_pin
    try:
        db.delete(record)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="This attendance PIN is already assigned to another worker in your shop.",
        ) from exc
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail="Failed to reset worker PIN") from exc

    return {
        "message": "Worker attendance PIN reset successfully",
        "worker_id": worker.id,
    }



def _active_worker_pin_matches(workers, supplied_pin: str):
    """Return active shop workers whose stored PIN matches, without exposing PINs."""
    matches = []
    for worker in workers:
        raw_status = getattr(worker, "status", None)
        worker_status = (
            str(raw_status or "active")
            .strip()
            .upper()
            .replace(" ", "_")
            .replace("-", "_")
        )
        if worker_status not in {"ACTIVE", "ON_LEAVE"}:
            continue

        stored_pin = str(getattr(worker, "pin", None) or "").strip()
        if (
            __import__("re").fullmatch(r"[0-9]{4}", stored_pin)
            and secrets.compare_digest(stored_pin, supplied_pin)
        ):
            matches.append(worker)
    return matches


@router.post("/verify-worker-pin")
@rate_limit_endpoint(max_requests=5, window_seconds=60)
def verify_worker_pin(
    pin_request: VerifyWorkerPinRequest,
    request: Request,
    current_user: int = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Verify a staff PIN against active workers belonging to the signed-in owner."""
    supplied_pin = pin_request.pin
    if not __import__("re").fullmatch(r"[0-9]{4}", supplied_pin):
        raise HTTPException(status_code=400, detail="Worker PIN must be exactly 4 digits")

    owner = db.query(User).filter(User.id == current_user).first()
    if not owner:
        raise HTTPException(status_code=401, detail="Authenticated owner not found")
    if not bool(owner.is_active):
        raise HTTPException(status_code=403, detail="Owner account is inactive")
    if str(owner.user_type or "").strip().upper() != ROLE_OWNER:
        raise HTTPException(status_code=403, detail="Only the shop owner can verify a staff PIN")

    # Tenant scope is enforced in the database query. PINs from another shop
    # can never be considered for this owner's Staff Mode login.
    workers = (
        db.query(Worker)
        .filter(Worker.shopkeeper_id == owner.id)
        .all()
    )
    matches = _active_worker_pin_matches(workers, supplied_pin)

    if not matches:
        # 403 deliberately avoids triggering the mobile client's 401 token-refresh flow.
        raise HTTPException(status_code=403, detail="Invalid Staff PIN")
    if len(matches) > 1:
        raise HTTPException(
            status_code=409,
            detail="This PIN is assigned to multiple active staff accounts. Ask the owner to assign unique PINs.",
        )

    worker = matches[0]
    return {
        "verified": True,
        "worker": {
            "id": worker.id,
            "name": worker.name or "Staff",
        },
    }


@router.post("/send-owner-otp")
@rate_limit_endpoint(max_requests=3, window_seconds=60)
def send_owner_otp(
    otp_request: OwnerOTPRequest,
    request: Request,
    current_user: int = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.id == current_user).first()
    if not user:
        raise HTTPException(status_code=401, detail="Authenticated user not found")

    normalized_email = (user.email or "").strip().lower()
    if not normalized_email:
        raise HTTPException(status_code=400, detail="Owner account has no registered email")

    now = utc_now_naive()
    recent_count = db.query(PasswordReset).filter(
        PasswordReset.user_id == user.id,
        PasswordReset.description == OWNER_VERIFICATION_OTP_PURPOSE,
        PasswordReset.created_at >= now - timedelta(minutes=10),
    ).count()
    if recent_count >= 3:
        raise HTTPException(
            status_code=429,
            detail="Owner OTP request limit reached. Please try again later.",
        )

    otp_code = _new_otp()
    _store_db_otp(
        db,
        user_id=user.id,
        otp=otp_code,
        purpose=OWNER_VERIFICATION_OTP_PURPOSE,
    )

    subject, body, html_body = EmailNotificationService.send_otp_template(
        otp_code,
        "Owner Identity Verification",
        name=user.user_name,
        email=normalized_email,
        expiry_minutes=5,
    )

    try:
        success = EmailNotificationService.send_email(
            recipient_email=normalized_email,
            subject=subject,
            body=body,
            html_body=html_body,
        )
        if not success:
            db.rollback()
            raise HTTPException(
                status_code=500,
                detail="Failed to send owner verification OTP. Check backend email configuration.",
            )
        db.commit()
        return {"msg": "Owner verification OTP sent successfully"}
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.exception("Owner OTP email failed: %s", e)
        raise HTTPException(
            status_code=500,
            detail="Failed to send owner verification OTP. Check backend email configuration.",
        )


@router.post("/verify-owner-otp")
@rate_limit_endpoint(max_requests=8, window_seconds=60)
def verify_owner_otp(
    otp_request: VerifyOTPRequest,
    request: Request,
    current_user: int = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    normalized_email = otp_request.email.strip().lower()
    user = db.query(User).filter(User.id == current_user).first()
    if not user:
        raise HTTPException(status_code=401, detail="Authenticated user not found")

    if (user.email or "").strip().lower() != normalized_email:
        raise HTTPException(status_code=403, detail="Verification email does not match the logged-in account")

    record = _find_db_otp(
        db,
        user_id=user.id,
        otp=otp_request.otp,
        purpose=OWNER_VERIFICATION_OTP_PURPOSE,
    )
    if not record:
        raise HTTPException(status_code=400, detail="Invalid or expired owner verification OTP")

    try:
        db.delete(record)
        db.commit()
    except Exception:
        db.rollback()
        raise HTTPException(status_code=500, detail="Failed to complete owner verification")

    return {"msg": "Owner verification OTP verified successfully"}


@router.post("/request-password-reset-otp")
@rate_limit_endpoint(max_requests=3, window_seconds=60)
def request_password_reset_otp(
    request: RequestPasswordReset,
    http_request: Request,
    db: Session = Depends(get_db),
):
    generic_response = {
        "msg": "If the email exists, a password-reset OTP has been sent"
    }
    email = (request.email or "").strip().lower()
    if not email or len(email) > 255:
        return generic_response

    # The existing route decorator supplies a short per-IP burst limit.
    # These shared counters add a longer IP budget and account budgets so IP
    # rotation cannot repeatedly trigger email delivery for one account.
    enforce_keyed_rate_limit(
        "owner-password-reset-ip",
        get_client_ip(http_request),
        max_requests=10,
        window_seconds=900,
        detail="Too many password-reset requests from this network. Please try again later.",
    )
    for suffix, limit, window in (
        ("minute", 1, 60),
        ("hour", 5, 3600),
        ("day", 10, 86400),
    ):
        try:
            enforce_keyed_rate_limit(
                f"owner-password-reset-{suffix}",
                email,
                max_requests=limit,
                window_seconds=window,
                detail="Password-reset request limit reached. Please try again later.",
            )
        except HTTPException as exc:
            # Preserve the same public response for known and unknown emails.
            if exc.status_code == 429:
                return generic_response
            raise

    user = db.query(User).filter(func.lower(func.trim(User.email)) == email).first()

    # Return exactly the same public response for unknown accounts, send-limit
    # hits, and delivery failures to avoid turning this endpoint into an
    # account-enumeration oracle.
    if not user:
        return generic_response

    send_window_start = utc_now_naive() - timedelta(minutes=10)
    recent_count = db.query(PasswordReset).filter(
        PasswordReset.user_id == user.id,
        PasswordReset.description == PASSWORD_RESET_OTP_PURPOSE,
        PasswordReset.created_at >= send_window_start,
    ).count()
    if recent_count >= 3:
        return generic_response

    try:
        enforce_password_reset_delivery_budget()
    except HTTPException as exc:
        if exc.status_code == 429:
            return generic_response
        raise

    otp_code = _new_otp()
    _store_db_otp(
        db,
        user_id=user.id,
        otp=otp_code,
        purpose=PASSWORD_RESET_OTP_PURPOSE,
    )

    try:
        subject, body, html_body = EmailNotificationService.send_otp_template(
            otp_code,
            "Password Reset",
            name=user.user_name,
            email=user.email,
            expiry_minutes=5,
        )
        success = EmailNotificationService.send_email(
            recipient_email=user.email,
            subject=subject,
            body=body,
            html_body=html_body,
        )
        if not success:
            db.rollback()
            logger.warning("Password-reset OTP delivery was not confirmed")
            return generic_response
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Password-reset OTP delivery or persistence failed")
        return generic_response

    return generic_response


class CheckResetOTPRequest(BaseModel):
    email: str
    otp: str


@router.post("/check-reset-otp")
@rate_limit_endpoint(max_requests=8, window_seconds=60)
def check_reset_otp(
    request: CheckResetOTPRequest,
    http_request: Request,
    db: Session = Depends(get_db),
):
    email = request.email.strip().lower()
    enforce_keyed_rate_limit(
        "owner-password-reset-verify-ip",
        get_client_ip(http_request),
        max_requests=20,
        window_seconds=900,
        detail="Too many OTP verification requests from this network. Please try again later.",
    )
    failure_scope = "owner-password-reset-otp"
    check_keyed_failure_limit(failure_scope, email, max_failures=5, window_seconds=900)

    user = db.query(User).filter(func.lower(func.trim(User.email)) == email).first()
    if not user:
        record_keyed_failure(failure_scope, email, window_seconds=900)
        raise HTTPException(status_code=400, detail="Invalid or expired reset OTP")

    record = _find_db_otp(
        db,
        user_id=user.id,
        otp=request.otp,
        purpose=PASSWORD_RESET_OTP_PURPOSE,
    )
    if not record:
        record_keyed_failure(failure_scope, email, window_seconds=900)
        raise HTTPException(status_code=400, detail="Invalid or expired reset OTP")

    clear_keyed_failures(failure_scope, email)
    return {"msg": "Reset OTP verified successfully"}


@router.post("/store-reset-otp")
def store_reset_otp_legacy(request: StoreResetOTPRequestLegacy):
    # Kept only as a compatibility response for older clients.
    # New clients must use /request-password-reset-otp so the backend generates
    # and emails the OTP. The server never accepts a client-generated OTP.
    raise HTTPException(
        status_code=410,
        detail="Client-generated reset OTPs are no longer supported. Request a new OTP.",
    )


@router.post("/verify-reset-otp")
@rate_limit_endpoint(max_requests=8, window_seconds=60)
def verify_reset_otp(
    request: VerifyResetOTPRequest,
    http_request: Request,
    db: Session = Depends(get_db),
):
    """Verify a backend-generated password-reset OTP and reset the user's password."""
    email = request.email.strip().lower()
    failure_scope = "owner-password-reset-otp"
    check_keyed_failure_limit(failure_scope, email, max_failures=5, window_seconds=900)

    user = db.query(User).filter(func.lower(func.trim(User.email)) == email).first()
    if not user:
        record_keyed_failure(failure_scope, email, window_seconds=900)
        raise HTTPException(status_code=400, detail="Invalid or expired reset OTP")

    record = _find_db_otp(
        db,
        user_id=user.id,
        otp=request.otp,
        purpose=PASSWORD_RESET_OTP_PURPOSE,
    )
    if not record:
        record_keyed_failure(failure_scope, email, window_seconds=900)
        raise HTTPException(status_code=400, detail="Invalid or expired reset OTP")

    # Clear the cross-challenge failure budget only after a valid OTP, before
    # committing the password change. The challenge itself remains single-use.
    clear_keyed_failures(failure_scope, email)
    user.password = hash_password(request.password)
    try:
        db.delete(record)
        # Also invalidate any older reset OTPs for this user.
        _delete_pending_otps(db, user.id, PASSWORD_RESET_OTP_PURPOSE)
        # A password reset ends every previously authenticated device session.
        # Revoke both modern JWT refresh tokens and legacy DB-backed sessions
        # in the same transaction as the password change.
        db.query(SessionToken).filter(
            SessionToken.user_id == user.id,
            SessionToken.is_active == True,
        ).update({"is_active": False}, synchronize_session=False)
        db.query(RefreshToken).filter(
            RefreshToken.user_id == user.id,
            RefreshToken.is_valid == True,
        ).update({"is_valid": False}, synchronize_session=False)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Password reset transaction failed")
        raise HTTPException(status_code=500, detail="Failed to reset password")

    return {"msg": "Password reset successfully"}


class ResetPasswordRequest(BaseModel):
    token: str
    password: str


@router.post("/request-password-reset", deprecated=True)
def request_password_reset(data: RequestPasswordReset):
    # This legacy flow disclosed a usable reset token to an unauthenticated
    # caller. It is deliberately disabled; never create or return reset tokens
    # from this endpoint. The supported owner flow emails a backend-generated
    # OTP through /auth/request-password-reset-otp.
    raise HTTPException(
        status_code=410,
        detail="Legacy password reset is disabled. Use the owner OTP reset flow.",
    )


@router.post("/reset-password", deprecated=True)
def reset_password(data: ResetPasswordRequest):
    # Do not accept generic PasswordReset rows here: those rows were shared
    # with OTP records, so this token-only endpoint could bypass OTP semantics.
    raise HTTPException(
        status_code=410,
        detail="Legacy token-based password reset is disabled. Use the owner OTP reset flow.",
    )

@router.post("/google")
@rate_limit_endpoint(max_requests=5, window_seconds=60)
def google_login(data: GoogleLoginRequest, request: Request, db: Session = Depends(get_db)):
    """Authenticate via Google's verified UserInfo response, not client-supplied email."""
    google_token = (data.google_token or "").strip()
    if not google_token or len(google_token) > 4096:
        raise HTTPException(status_code=400, detail="A valid Google sign-in token is required.")

    try:
        google_response = requests.get(
            "https://openidconnect.googleapis.com/v1/userinfo",
            headers={"Authorization": f"Bearer {google_token}"},
            timeout=8,
        )
    except requests.RequestException:
        logger.warning("Google identity verification service is temporarily unavailable")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google sign-in verification is temporarily unavailable. Please try again.",
        )

    if google_response.status_code in (400, 401, 403):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Google sign-in token is invalid or expired. Please try again.",
        )
    if google_response.status_code != 200:
        logger.warning("Google identity verification returned HTTP %s", google_response.status_code)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google sign-in verification is temporarily unavailable. Please try again.",
        )

    try:
        google_profile = google_response.json()
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google returned an invalid identity response.",
        )

    # UserInfo is authenticated by Google with the bearer token. Never use the
    # email/name supplied by the browser as proof of account ownership.
    google_subject = str(google_profile.get("sub") or "").strip()
    google_email = str(google_profile.get("email") or "").strip().lower()
    email_verified = str(google_profile.get("email_verified", "")).lower() == "true"
    if not google_subject or not google_email or not email_verified:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Google must provide a verified email address to sign in.",
        )

    raw_name = str(
        google_profile.get("name")
        or google_profile.get("given_name")
        or google_email.split("@", 1)[0]
    )
    display_name = "".join(ch for ch in raw_name if ch.isprintable()).strip()[:100]
    if not display_name:
        display_name = google_email.split("@", 1)[0][:100]

    db_user = db.query(User).filter(func.lower(User.email) == google_email).first()
    # Communicate to the client whether this verified email was already in the database.
    is_new_user = db_user is None
    if db_user is None:
        # First Google sign-in provisions a normal owner account and shop profile.
        # Existing database roles are always retained and never taken from input.
        try:
            db_user = User(
                user_name=display_name,
                email=google_email,
                password=hash_password(secrets.token_urlsafe(32)),
                user_type=ROLE_OWNER,
                is_active=True,
            )
            db.add(db_user)
            db.flush()
            db.add(
                ShopProfile(
                    shop_id=db_user.id,
                    shop_name=f"{display_name}'s Shop"[:200],
                    email=google_email,
                )
            )
            start_shop_trial(db, db_user.id)
            db.commit()
            db.refresh(db_user)
        except IntegrityError:
            # A concurrent request may have created the same verified email first.
            db.rollback()
            db_user = db.query(User).filter(func.lower(User.email) == google_email).first()
            if db_user is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Unable to create this account. Please try Google sign-in again.",
                )
        except Exception:
            db.rollback()
            logger.exception("Google sign-in account provisioning failed")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Unable to complete Google sign-in. Please try again.",
            )

    if not db_user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is deactivated. Please contact support.",
        )

    user_role = str(getattr(db_user, "user_type", None) or "").strip().upper()
    if user_role not in VALID_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account role is invalid. Please contact support.",
        )

    shop_profile = None
    if user_role == ROLE_OWNER:
        from shop_management import ShopService
        shop_profile = ShopService.get_shop_profile(db, db_user.id)

    access_token = create_access_token(
        data={"sub": str(db_user.id), "role": user_role, "user_type": user_role}
    )
    refresh_token = create_refresh_token(db_user.id, user_role)
    persist_jwt_session(db, db_user.id, access_token, refresh_token, device_id="google-login")
    try:
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Failed to persist authenticated session")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to establish a secure session. Please try again.",
        )

    return {
        "msg": "Google sign-in successful",
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "role": user_role,
        "user_type": user_role,
        "user_id": db_user.id,
        "email": db_user.email,
        "username": db_user.user_name,
        "is_new_user": is_new_user,
        "shop_profile": {
            "id": shop_profile.id,
            "shop_id": shop_profile.shop_id,
            "shop_name": shop_profile.shop_name,
            "shop_type": shop_profile.shop_type,
            "logo_url": shop_profile.logo_url,
            "is_online_store_enabled": bool(shop_profile.is_online_store_enabled),
        } if shop_profile else None,
    }


@router.post("/login")
@rate_limit_endpoint(max_requests=5, window_seconds=60)
def login(user: UserLogin, request: Request, db: Session = Depends(get_db)):
    try:
        identifier = (user.email or user.username or "").strip()
        if not identifier:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Email or username is required",
            )
        if user.email and user.username and user.email.strip().lower() != user.username.strip().lower():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Provide either email or username, not conflicting identifiers",
            )

        ip = get_client_ip(request)
        
        # Check if IP is blocked due to too many failed attempts
        if ip_rate_limiter.is_blocked(ip):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many failed login attempts. Please try again in 5 minutes.",
            )
        
        check_login_lockout(ip)
        
        # Email is the canonical identifier. Accept legacy username payloads
        # too, but reject ambiguous duplicate usernames instead of choosing an
        # arbitrary account.
        if "@" in identifier:
            db_user = db.query(User).filter(
                func.lower(User.email) == identifier.lower()
            ).first()
        else:
            matching_users = db.query(User).filter(
                func.lower(User.user_name) == identifier.lower()
            ).limit(2).all()
            if len(matching_users) > 1:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="This username is shared by multiple accounts. Please sign in with your email.",
                )
            db_user = matching_users[0] if matching_users else None

        if not db_user or not verify_password(user.password, db_user.password):
            # Record failed attempt
            if ip_rate_limiter.record_failure(ip):
                logger.warning(f"IP {ip} blocked due to too many failed login attempts")
            
            record_login_failure(ip)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Incorrect email/username or password",
                headers={"WWW-Authenticate": "Bearer"},
            )
            
        if not db_user.is_active:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Account is deactivated. Please contact support.",
            )
        
        # Record successful login and reset failure counter
        ip_rate_limiter.record_success(ip)
        record_login_success(ip)

        # A database role is authoritative. Never turn a missing or unknown
        # role into OWNER as a convenience fallback.
        user_role = str(getattr(db_user, "user_type", None) or "").strip().upper()
        if user_role not in VALID_ROLES:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Account role is invalid. Please contact support.",
            )

        # Create access token with validated user role
        access_token = create_access_token(
            data={"sub": str(db_user.id), "role": user_role, "user_type": user_role}
        )
        
        # Guarantee that every OWNER account has exactly one shop profile before
        # the login response is returned. This also repairs legacy accounts that
        # were created before the automatic shop-profile creation existed.
        shop_profile = None
        if str(user_role).upper() == str(ROLE_OWNER).upper():
            from shop_management import ShopService
            shop_profile = ShopService.get_shop_profile(db, db_user.id)

        # Create refresh token for secure token renewal
        from security import create_refresh_token
        refresh_token = create_refresh_token(db_user.id, user_role)
        persist_jwt_session(db, db_user.id, access_token, refresh_token, device_id="password-login")
        try:
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("Failed to persist authenticated session")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Unable to establish a secure session. Please try again.",
            )

        return {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "token_type": "bearer",
            "role": user_role,
            "user_type": user_role,
            "user_id": db_user.id,
            "username": db_user.user_name,
            "shop_profile": {
                "id": shop_profile.id,
                "shop_id": shop_profile.shop_id,
                "shop_name": shop_profile.shop_name,
                "shop_type": shop_profile.shop_type,
                "logo_url": shop_profile.logo_url,
                "is_online_store_enabled": bool(shop_profile.is_online_store_enabled),
            } if shop_profile else None,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Login failed unexpectedly: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An internal error occurred. Please try again."
        )

@router.post("/refresh")
def refresh_token(request: RefreshTokenRequest, db: Session = Depends(get_db)):
    """Rotate a persisted refresh token exactly once and issue a new session pair."""
    try:
        return rotate_jwt_refresh_token(db, request.refresh_token)
    except HTTPException:
        raise
    except Exception as exc:
        db.rollback()
        logger.error("Token refresh failed unexpectedly: %s", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")


class FCMTokenRequest(BaseModel):
    fcm_token: str

@router.post("/fcm-token")
def register_fcm_token(request: FCMTokenRequest, user_id: int = Depends(get_current_user), db: Session = Depends(get_db)):
    """Register device FCM token for push notifications"""
    db_user = db.query(User).filter(User.id == user_id).first()
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")
    
    db_user.fcm_token = request.fcm_token
    try:
        db.commit()
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Failed to register FCM token')
        raise HTTPException(status_code=500, detail="Failed to register FCM token. Please try again.")
    
    return {"msg": "FCM token registered successfully"}
@router.get("/sales")
def get_sales(user_id: int = Depends(get_current_user), db: Session = Depends(get_db)):
    """
    Get all sales/invoices for a user to restore when app data is cleared.
    This endpoint is used by the frontend to download sales history from the cloud.
    """
    try:
        from models import Invoice
        from sqlalchemy import desc
        from sqlalchemy.orm import selectinload

        # Load all invoices and their lines in two bounded queries rather than
        # issuing one SELECT for each invoice. This route is the legacy full
        # history reader used by analytics/cache reconciliation.
        invoices = (
            db.query(Invoice)
            .options(selectinload(Invoice.line_items))
            .filter(Invoice.user_id == user_id)
            .order_by(desc(Invoice.created_at))
            .all()
        )

        sales_data = []
        for invoice in invoices:
            # The relationship was loaded in one select-in query above.
            line_items = invoice.line_items or []

            if not line_items:
                # If there are no line items, just create a placeholder
                sales_record = {
                    'id': invoice.id,
                    'sale_id': invoice.invoice_number,
                    'invoice_id': invoice.id,
                    'invoice_number': invoice.invoice_number,
                    'customer_name': invoice.customer_name,
                    'product_name': 'Unknown Product',
                    'product': 'Unknown Product',
                    'price': float(invoice.total_amount),
                    'quantity': 1,
                    'total': float(invoice.total_amount),
                    'totalAmount': float(invoice.total_amount),
                    'date': invoice.invoice_date.isoformat() if invoice.invoice_date else None,
                    'business_date': invoice.invoice_date.isoformat() if invoice.invoice_date else None,
                    'created_at': invoice.created_at.isoformat() if invoice.created_at else None,
                    'updated_at': invoice.updated_at.isoformat() if invoice.updated_at else None,
                    'total_amount': float(invoice.total_amount),
                    'invoice_total': float(invoice.total_amount),
                    'paid_amount': float(invoice.paid_amount or 0),
                    'payment_method': invoice.payment_method,
                    'payment_status': invoice.payment_status,
                    'status': invoice.status,
                    'source': invoice.source,
                    'customer_phone': invoice.customer_phone,
                }
                sales_data.append(sales_record)
            else:
                for idx, item in enumerate(line_items):
                    sales_record = {
                        'id': f"{invoice.id}_{idx}", # Unique ID for the flattened item
                        'sale_id': invoice.invoice_number, # CRUCIAL: Frontend groups bills using sale_id!
                        'invoice_id': invoice.id,
                        'invoice_number': invoice.invoice_number,
                        'customer_name': invoice.customer_name,
                        'product_name': item.description or 'Unknown',
                        'product': item.description or 'Unknown',
                        'item': item.description or 'Unknown',
                        'price': float(item.unit_price),
                        'quantity': item.quantity,
                        'total': float(item.line_total),
                        'totalAmount': float(item.line_total),
                        'final_amount': float(item.line_total),
                        'date': invoice.invoice_date.isoformat() if invoice.invoice_date else None,
                        'business_date': invoice.invoice_date.isoformat() if invoice.invoice_date else None,
                        'created_at': invoice.created_at.isoformat() if invoice.created_at else None,
                        'updated_at': invoice.updated_at.isoformat() if invoice.updated_at else None,
                        'total_amount': float(invoice.total_amount),
                        'invoice_total': float(invoice.total_amount),
                        'paid_amount': float(invoice.paid_amount or 0),
                        'payment_method': invoice.payment_method,
                        'payment_status': invoice.payment_status,
                        'status': invoice.status,
                        'source': invoice.source,
                        'customer_phone': invoice.customer_phone,
                    }
                    sales_data.append(sales_record)
        
        return sales_data
    except Exception as e:
        logger.error(f"Error fetching sales: {e}")
        logging.getLogger(__name__).exception('Failed to fetch sales')
        raise HTTPException(status_code=500, detail="Failed to fetch sales. Please try again.")

from fastapi import Form
@router.post("/sales")
def create_sale_legacy(
    user_id: int = Depends(get_current_user),
    product_name: str = Form(None),
    product: str = Form(None),
    item: str = Form(None),
    itemName: str = Form(None),
    price: float = Form(0.0),
    quantity: int = Form(1),
    total: float = Form(0.0),
    date: str = Form(None),
    sale_id: str = Form(None),
    db: Session = Depends(get_db)
):
    """
    Handle legacy frontend sales sync.
    """
    import math
    amounts = (price, quantity, total)
    if (any(v is None or not math.isfinite(v) for v in amounts)
            or quantity <= 0 or price < 0 or total < 0):
        raise HTTPException(422, "Quantity must be positive; price and total cannot be negative.")
    try:
        # Legacy clients submit these values as multipart form fields. Validate
        # them before creating an invoice or changing stock: a negative quantity
        # would otherwise increase inventory when it is subtracted below.
        if quantity <= 0:
            raise HTTPException(status_code=422, detail="Quantity must be greater than zero.")
        if not math.isfinite(price) or price < 0:
            raise HTTPException(status_code=422, detail="Price must be a finite, non-negative amount.")
        if not math.isfinite(total) or total < 0:
            raise HTTPException(status_code=422, detail="Total must be a finite, non-negative amount.")

        from models import sales, Invoice, InvoiceLineItem
        from datetime import datetime, date as date_obj
        
        sale_date = datetime.now().date()
        if date:
            try:
                sale_date = datetime.strptime(date, "%Y-%m-%d").date()
            except:
                pass
        
        # Resolve the product name from any of the fields the frontend might send
        actual_product_name = product_name or product or item or itemName or "Unknown Product"
                
        # Also create an Invoice so it shows up correctly in the new system
        invoice_number = sale_id if sale_id else f"INV-{int(time.time())}"
        
        from models import ShopProfile
        shop = db.query(ShopProfile).filter(ShopProfile.shop_id == user_id).first()
        shop_id = shop.id if shop else None
        
        # Check if invoice already exists to deduplicate
        existing_invoice = db.query(Invoice).filter(
            Invoice.user_id == user_id, 
            Invoice.invoice_number == str(invoice_number)
        ).first()
        
        if existing_invoice:
            # Check if this exact line item is already in the invoice
            existing_line = db.query(InvoiceLineItem).filter(
                InvoiceLineItem.invoice_id == existing_invoice.id,
                InvoiceLineItem.description == actual_product_name,
                InvoiceLineItem.unit_price == price,
                InvoiceLineItem.quantity == quantity
            ).first()
            
            if not existing_line:
                # Add new line item to existing invoice
                new_line = InvoiceLineItem(
                    invoice_id=existing_invoice.id,
                    description=actual_product_name,
                    quantity=quantity,
                    unit_price=price,
                    line_total=total
                )
                db.add(new_line)
                
                # Update invoice total
                existing_invoice.total_amount = float(existing_invoice.total_amount) + total
                existing_invoice.paid_amount = float(existing_invoice.paid_amount) + total
                
                # Deduct inventory based on product name
                from models import Product, StockMovement
                from sqlalchemy import func
                product_match = db.query(Product).with_for_update().filter(
                    Product.user_id == user_id,
                    func.lower(Product.product_name) == actual_product_name.lower()
                ).first()
                
                if product_match:
                    if (product_match.current_stock or 0) < quantity:
                        db.rollback()
                        raise HTTPException(400, f"Insufficient stock for {actual_product_name}")
                    product_match.current_stock -= quantity
                    movement = StockMovement(
                        product_id=product_match.id,
                        movement_type="OUT",
                        quantity=quantity,
                        reason="Sale via Sync (Merged)",
                        reference_id=str(invoice_number)
                    )
                    db.add(movement)
                
                db.commit()
            
            return {"msg": "Sale synced (merged into existing invoice)", "invoice_id": existing_invoice.id}
        
        # Otherwise, create a new invoice
        new_invoice = Invoice(
            user_id=user_id,
            invoice_number=str(invoice_number),
            total_amount=total,
            paid_amount=total,
            payment_status="PAID",
            payment_method="CASH",
            invoice_date=sale_date
        )
        db.add(new_invoice)
        db.flush()
        
        new_line = InvoiceLineItem(
            invoice_id=new_invoice.id,
            description=actual_product_name,
            quantity=quantity,
            unit_price=price,
            line_total=total
        )
        db.add(new_line)
        
        # Deduct inventory based on product name
        from models import Product, StockMovement
        from sqlalchemy import func
        product_match = db.query(Product).with_for_update().filter(
            Product.user_id == user_id,
            func.lower(Product.product_name) == actual_product_name.lower()
        ).first()
        
        if product_match:
            if (product_match.current_stock or 0) < quantity:
                db.rollback()
                raise HTTPException(400, f"Insufficient stock for {actual_product_name}")
            product_match.current_stock -= quantity
            movement = StockMovement(
                product_id=product_match.id,
                movement_type="OUT",
                quantity=quantity,
                reason="Sale via Sync",
                reference_id=str(invoice_number)
            )
            db.add(movement)
        
        db.commit()
        
        return {"msg": "Sale saved successfully", "invoice_id": new_invoice.id}
    except HTTPException:
        # Preserve expected client/business errors (for example insufficient
        # stock) instead of misreporting them as internal server failures.
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Error creating sale: {e}")
        logging.getLogger(__name__).exception('Failed to create sale')
        raise HTTPException(status_code=500, detail="Failed to create sale. Please try again.")
