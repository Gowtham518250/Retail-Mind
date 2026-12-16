from fastapi import APIRouter, Depends, HTTPException, Body, Request
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field
from typing import Optional
import hmac

from db import get_db
from session_service import SessionService
from models import User
from jwt_session_service import rotate_jwt_refresh_token
from security import get_current_user, check_rate_limit

router = APIRouter(prefix="/api/session", tags=["Session Management"])


class RefreshRequest(BaseModel):
    refresh_token: str = Field(..., min_length=1, max_length=4096)
    device_id: Optional[str] = Field("DefaultDevice", max_length=200)


@router.post("/refresh")
def refresh_token(
    req: RefreshRequest,
    db: Session = Depends(get_db),
    _rl: None = Depends(check_rate_limit),
):
    """
    Refresh an access token without forcing a login.

    The production login endpoint issues JWT refresh tokens, while the
    legacy SessionService also supports DB-backed opaque refresh tokens.
    Accept both formats here so the mobile client's existing /api/session/refresh
    call remains compatible with the actual login flow.
    """
    token = (req.refresh_token or "").strip()
    if not token:
        raise HTTPException(status_code=401, detail="Missing refresh token")

    # Primary production path: login currently issues a JWT refresh token.
    #
    # FIX (dead legacy-fallback bug): this used to call security.decode_token(),
    # which converts *any* decode failure (bad signature, expired, or simply
    # "not a JWT at all") into an HTTPException(401). That HTTPException was
    # then immediately re-raised below, so the "fall through to the DB-backed
    # legacy SessionService" path documented in this docstring was dead code -
    # any user still holding a pre-JWT opaque refresh token got a hard 401 on
    # every refresh attempt and could never recover without a full re-login.
    #
    # We now decode the JWT directly and only treat a genuine JWTError as
    # "not a JWT refresh token", letting it fall through to the legacy path.
    from jwt import InvalidTokenError as JWTError
    import jwt as jose_jwt
    from security import SECRET_KEY, ALGORITHM, create_access_token, create_refresh_token

    # Opaque legacy refresh tokens are generated from url-safe random bytes
    # and contain no JWT separators. Never send a JWT-shaped credential through
    # the legacy path: an expired/invalid JWT is also stored by fingerprint and
    # must not bypass JWT signature, expiry, role, or jti validation.
    if token.count(".") == 2:
        try:
            payload = jose_jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        except JWTError:
            raise HTTPException(status_code=401, detail="Invalid or expired JWT refresh token.")

        if payload.get("type") != "refresh":
            raise HTTPException(status_code=401, detail="Invalid token type. Expected refresh token.")
        return rotate_jwt_refresh_token(db, token)

    # Compatibility path for older DB-backed refresh tokens.
    result = SessionService.refresh_access_token(db, token, req.device_id)
    if "error" in result:
        raise HTTPException(status_code=401, detail=result["error"])
    return result


class LogoutRequest(BaseModel):
    access_token: str


@router.post("/logout")
def logout(
    req: LogoutRequest,
    request: Request,
    current_user: int = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Logs out only the access token authenticated on this request.

    The body token is retained for compatibility with existing clients, but
    cannot be used to invalidate another account's session.
    """
    authorization = request.headers.get("authorization", "")
    scheme, separator, bearer_token = authorization.partition(" ")
    submitted_token = (req.access_token or "").strip()
    bearer_token = bearer_token.strip()
    if (
        not separator
        or scheme.lower() != "bearer"
        or not bearer_token
        or not submitted_token
        or not hmac.compare_digest(bearer_token, submitted_token)
    ):
        raise HTTPException(
            status_code=403,
            detail="The logout token must match the authenticated session.",
        )

    # get_current_user validates the bearer token and derives this identity.
    # Keep the explicit use of current_user in the route contract for auditability.
    _ = current_user
    success = SessionService.logout(db, bearer_token)
    if not success:
        return {"status": "Already logged out or invalid token"}
    return {"status": "Logged out successfully"}


@router.post("/logout-all")
def logout_all_devices(user_id: int = Body(..., embed=True), current_user: int = Depends(get_current_user), db: Session = Depends(get_db)):
    """Logs the authenticated user out of all devices; never trust a caller-supplied identity."""
    if user_id != current_user:
        raise HTTPException(status_code=403, detail="Cannot manage sessions for another user")
    count = SessionService.logout_all_devices(db, current_user)
    return {"status": f"Logged out from {count} devices"}


@router.get("/active/{user_id}")
def get_active_sessions(user_id: int, current_user: int = Depends(get_current_user), db: Session = Depends(get_db)):
    """Returns active sessions for the authenticated user only."""
    if user_id != current_user:
        raise HTTPException(status_code=403, detail="Cannot view sessions for another user")
    return {"sessions": SessionService.get_active_sessions(db, current_user)}


class OfflineData(BaseModel):
    user_id: int
    data_type: str
    payload: dict


@router.post("/offline/queue")
def sync_offline_data(req: OfflineData, current_user: int = Depends(get_current_user), db: Session = Depends(get_db)):
    """Queues offline data only for the authenticated user."""
    if req.user_id != current_user:
        raise HTTPException(status_code=403, detail="Cannot queue data for another user")
    return SessionService.queue_offline_data(db, current_user, req.data_type, req.payload)


@router.post("/offline/sync")
def sync_all_offline_data(user_id: int = Body(..., embed=True), current_user: int = Depends(get_current_user), db: Session = Depends(get_db)):
    """Synchronizes offline data for the authenticated user only."""
    if user_id != current_user:
        raise HTTPException(status_code=403, detail="Cannot sync data for another user")
    return SessionService.sync_offline_queue(db, current_user)
