"""Database-backed, single-use JWT refresh-session handling.

Refresh tokens are restricted to shop OWNER/WORKER accounts. Untracked legacy
JWTs are accepted only until a configured migration deadline. Reuse of a
revoked token invalidates every active session for that account.
"""
import os
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

from models import User, RefreshToken, SessionToken
from security import ROLE_OWNER, ROLE_WORKER, create_access_token, create_refresh_token, decode_token, token_fingerprint
from datetime_utils import is_before_utc


def _expiry_from_payload(payload: dict) -> datetime:
    """Convert a JWT Unix expiry to the naive-UTC convention of DB DateTime columns."""
    try:
        return datetime.fromtimestamp(
            int(payload["exp"]), timezone.utc
        ).replace(tzinfo=None)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        raise HTTPException(status_code=401, detail="Invalid refresh token expiry.")


def _legacy_refresh_migration_open() -> bool:
    """Allow pre-session-table JWTs only during a short, explicit migration window."""
    raw_cutoff = os.getenv(
        "LEGACY_JWT_REFRESH_ACCEPT_UNTIL", "2026-12-30T00:00:00Z"
    ).strip()
    try:
        cutoff = datetime.fromisoformat(raw_cutoff.replace("Z", "+00:00"))
        if cutoff.tzinfo is None or cutoff.utcoffset() is None:
            cutoff = cutoff.replace(tzinfo=timezone.utc)
        else:
            cutoff = cutoff.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return False
    return datetime.now(timezone.utc) < cutoff


def _revoke_all_user_sessions(db: Session, user_id: int) -> None:
    """Revoke every refresh and access session after confirmed token reuse."""
    db.query(RefreshToken).filter(
        RefreshToken.user_id == user_id,
        RefreshToken.is_valid == True,
    ).update({"is_valid": False}, synchronize_session=False)
    db.query(SessionToken).filter(
        SessionToken.user_id == user_id,
        SessionToken.is_active == True,
    ).update({"is_active": False}, synchronize_session=False)
    db.commit()


def persist_jwt_session(
    db: Session,
    user_id: int,
    access_token: str,
    refresh_token: str,
    device_id: str = "unknown",
) -> None:
    """Persist a newly issued JWT refresh token and its access-session link."""
    payload = decode_token(refresh_token)
    if payload.get("type") != "refresh" or str(payload.get("sub")) != str(user_id):
        raise ValueError("Refresh token identity does not match the authenticated user.")

    account = db.query(User).filter(User.id == user_id).first()
    account_role = str(getattr(account, "user_type", "") or "").strip().upper()
    token_role = str(payload.get("role", "") or "").strip().upper()
    if (
        not account
        or not account.is_active
        or account_role not in {ROLE_OWNER, ROLE_WORKER}
        or token_role != account_role
    ):
        raise ValueError("Refresh token role does not match an active shop account.")

    refresh_record = RefreshToken(
        user_id=user_id,
        token_hash=token_fingerprint(refresh_token),
        expires_at=_expiry_from_payload(payload),
        is_valid=True,
    )
    db.add(refresh_record)
    db.flush()

    db.add(
        SessionToken(
            user_id=user_id,
            access_token_hash=token_fingerprint(access_token),
            refresh_token_id=refresh_record.id,
            device_id=(device_id or "unknown")[:200],
            is_active=True,
        )
    )
    db.flush()


def rotate_jwt_refresh_token(db: Session, refresh_token: str) -> dict[str, Any]:
    """Consume a shop-account refresh token and atomically issue a replacement."""
    token = (refresh_token or "").strip()
    if not token:
        raise HTTPException(status_code=401, detail="Missing refresh token.")

    payload = decode_token(token)
    if payload.get("type") != "refresh":
        raise HTTPException(status_code=401, detail="Invalid token type. Expected refresh token.")

    try:
        user_id = int(payload.get("sub"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid refresh token subject.")
    if user_id <= 0:
        raise HTTPException(status_code=401, detail="Invalid refresh token subject.")

    token_role = str(payload.get("role", "") or "").strip().upper()
    if token_role not in {ROLE_OWNER, ROLE_WORKER}:
        raise HTTPException(status_code=401, detail="This refresh-token role is not supported.")

    # Lock the account first; all token/session mutations for this identity
    # happen inside the same transaction.
    user = db.query(User).filter(User.id == user_id).with_for_update().first()
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="User not found or inactive.")

    role = str(getattr(user, "user_type", "") or "").strip().upper()
    if role not in {ROLE_OWNER, ROLE_WORKER} or token_role != role:
        raise HTTPException(status_code=401, detail="Refresh token role does not match this account.")

    old_record = (
        db.query(RefreshToken)
        .filter(RefreshToken.token_hash == token_fingerprint(token))
        .with_for_update()
        .first()
    )
    if old_record is not None:
        if old_record.user_id != user_id:
            raise HTTPException(status_code=401, detail="Refresh token identity is invalid.")
        if not old_record.is_valid:
            # A revoked token being presented again is a reuse signal. Revoke
            # the account's remaining sessions, not merely this token.
            try:
                _revoke_all_user_sessions(db, user_id)
            except Exception:
                db.rollback()
                raise
            raise HTTPException(
                status_code=401,
                detail="Refresh token reuse detected. All sessions were revoked; please sign in again.",
            )
        if is_before_utc(old_record.expires_at):
            old_record.is_valid = False
            db.commit()
            raise HTTPException(status_code=401, detail="Refresh token expired.")

        old_record.is_valid = False
        db.query(SessionToken).filter(
            SessionToken.refresh_token_id == old_record.id,
            SessionToken.is_active == True,
        ).update({"is_active": False}, synchronize_session=False)
    else:
        # Older JWTs predate jti and DB session persistence. Permit one final
        # exchange only before the migration deadline; all newer tokens must
        # have a registered refresh row.
        if payload.get("jti") or not _legacy_refresh_migration_open():
            raise HTTPException(status_code=401, detail="Refresh token session is not registered.")
        db.add(
            RefreshToken(
                user_id=user_id,
                token_hash=token_fingerprint(token),
                expires_at=_expiry_from_payload(payload),
                is_valid=False,
            )
        )
        db.flush()

    new_access_token = create_access_token(
        data={"sub": str(user.id), "role": role, "user_type": role}
    )
    new_refresh_token = create_refresh_token(user.id, role)
    persist_jwt_session(
        db,
        user.id,
        new_access_token,
        new_refresh_token,
        device_id="jwt-refresh",
    )
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise

    return {
        "success": True,
        "user_id": user.id,
        "user_name": user.user_name,
        "email": user.email,
        "role": role,
        "user_type": role,
        "access_token": new_access_token,
        "refresh_token": new_refresh_token,
        "token_type": "bearer",
        "message": "Session refreshed successfully",
    }
