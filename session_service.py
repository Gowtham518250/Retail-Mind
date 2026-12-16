"""
Session Management Service
Handles 7-day auto-login with RefreshToken + SessionToken
Prevents data loss on logout/login
"""

from sqlalchemy.orm import Session
from sqlalchemy.exc import SQLAlchemyError
from models import User, RefreshToken, SessionToken, OfflineDataQueue
from datetime import datetime, timedelta, timezone
from datetime_utils import is_before_utc
import secrets
import json
import logging
from fastapi import HTTPException
from contextlib import contextmanager, nullcontext
from security import token_fingerprint

logger = logging.getLogger(__name__)


@contextmanager
def transaction_handler(db: Session, operation_name: str):
    """
    Context manager for handling database transactions with proper error handling.
    Ensures rollback on error and proper logging.
    """
    try:
        yield
        db.commit()
        logger.info(f"Transaction committed successfully: {operation_name}")
    except SQLAlchemyError as e:
        db.rollback()
        logger.error(f"Database error in {operation_name}, transaction rolled back: {e}")
        raise HTTPException(status_code=500, detail=f"Database operation failed: {operation_name}")
    except Exception as e:
        db.rollback()
        logger.error(f"Unexpected error in {operation_name}, transaction rolled back: {e}")
        raise HTTPException(status_code=500, detail=f"Operation failed: {operation_name}")


class SessionService:
    
    @staticmethod
    def create_refresh_token(db: Session, user_id: int, device_id: str = None) -> dict:
        """Create a persisted opaque refresh token and a JWT access session."""
        from security import create_access_token

        try:
            with transaction_handler(db, "create_refresh_token"):
                user = db.query(User).filter(User.id == user_id).first()
                if not user or not user.is_active:
                    raise ValueError("User is not active.")
                role = str(getattr(user, "user_type", "") or "").strip().upper()
                if role not in {"OWNER", "WORKER"}:
                    raise ValueError("Account role is invalid.")

                refresh_value = secrets.token_urlsafe(64)
                refresh_record = RefreshToken(
                    user_id=user_id,
                    token_hash=token_fingerprint(refresh_value),
                    expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=7),
                    is_valid=True,
                )
                db.add(refresh_record)
                db.flush()

                access_token = create_access_token(
                    data={
                        "sub": str(user_id),
                        "role": role,
                        "user_type": role,
                    }
                )
                db.add(
                    SessionToken(
                        user_id=user_id,
                        access_token_hash=token_fingerprint(access_token),
                        refresh_token_id=refresh_record.id,
                        device_id=device_id or "unknown",
                        is_active=True,
                    )
                )

                return {
                    "user_id": user_id,
                    "refresh_token": refresh_value,
                    "access_token": access_token,
                    "expires_in": "7 days",
                    "device_id": device_id,
                }
        except Exception:
            db.rollback()
            raise

    @staticmethod
    def refresh_access_token(db: Session, refresh_token: str, device_id: str = None) -> dict:
        """Rotate a legacy DB-backed refresh token into a new JWT session."""
        from security import create_access_token

        token_value = (refresh_token or "").strip()
        if not token_value:
            return {"error": "Invalid refresh token"}

        try:
            # The database row lock serializes reuse of this specific refresh
            # token without blocking unrelated customers' refresh requests.
            with nullcontext():
                token_record = (
                    db.query(RefreshToken)
                    .filter(
                        RefreshToken.token_hash == token_fingerprint(token_value),
                    )
                    .with_for_update(of=RefreshToken)
                    .first()
                )
                if not token_record:
                    return {"error": "Invalid refresh token"}

                if not token_record.is_valid:
                    # Reuse of a previously consumed/revoked opaque refresh
                    # token is a compromise signal. This legacy schema has no
                    # token-family identifier, so revoke all of this account's
                    # remaining refresh and access sessions.
                    db.query(RefreshToken).filter(
                        RefreshToken.user_id == token_record.user_id,
                        RefreshToken.is_valid == True,
                    ).update({"is_valid": False}, synchronize_session=False)
                    db.query(SessionToken).filter(
                        SessionToken.user_id == token_record.user_id,
                        SessionToken.is_active == True,
                    ).update({"is_active": False}, synchronize_session=False)
                    db.commit()
                    return {
                        "error": "Refresh token reuse detected. All sessions were revoked; please sign in again."
                    }

                if is_before_utc(token_record.expires_at):
                    token_record.is_valid = False
                    db.commit()
                    return {"error": "Refresh token expired. Please login again."}

                user = (
                    db.query(User)
                    .filter(User.id == token_record.user_id)
                    .with_for_update()
                    .first()
                )
                if not user or not user.is_active:
                    token_record.is_valid = False
                    db.commit()
                    return {"error": "User not found or inactive"}

                role = str(getattr(user, "user_type", "") or "").strip().upper()
                if role not in {"OWNER", "WORKER"}:
                    token_record.is_valid = False
                    db.commit()
                    return {"error": "Account role is invalid"}

                # Consume the previous refresh and access session atomically.
                token_record.is_valid = False
                db.query(SessionToken).filter(
                    SessionToken.refresh_token_id == token_record.id,
                    SessionToken.is_active == True,
                ).update({"is_active": False}, synchronize_session=False)

                rotated_refresh_value = secrets.token_urlsafe(64)
                rotated_refresh_record = RefreshToken(
                    user_id=user.id,
                    token_hash=token_fingerprint(rotated_refresh_value),
                    expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=7),
                    is_valid=True,
                )
                db.add(rotated_refresh_record)
                db.flush()

                new_access_token = create_access_token(
                    data={
                        "sub": str(user.id),
                        "role": role,
                        "user_type": role,
                    }
                )
                db.add(
                    SessionToken(
                        user_id=user.id,
                        access_token_hash=token_fingerprint(new_access_token),
                        refresh_token_id=rotated_refresh_record.id,
                        device_id=device_id or "unknown",
                        is_active=True,
                    )
                )
                db.commit()

                logger.info("Successfully rotated legacy refresh session for user_id=%s", user.id)
                return {
                    "success": True,
                    "user_id": user.id,
                    "user_name": user.user_name,
                    "email": user.email,
                    "access_token": new_access_token,
                    "refresh_token": rotated_refresh_value,
                    "message": "Session refreshed successfully",
                }
        except SQLAlchemyError:
            db.rollback()
            logger.exception("Database error during legacy refresh-token rotation")
            return {"error": "Token refresh failed due to database error"}
        except Exception:
            db.rollback()
            logger.exception("Legacy refresh-token rotation failed")
            return {"error": "Token refresh failed"}

    @staticmethod
    def logout(db: Session, access_token: str) -> bool:
        """Logout: invalidate session"""
        try:
            session = db.query(SessionToken).filter_by(access_token_hash=token_fingerprint(access_token)).first()
            if session:
                session.is_active = False
                if session.refresh_token_id:
                    db.query(RefreshToken).filter(
                        RefreshToken.id == session.refresh_token_id
                    ).update({"is_valid": False}, synchronize_session=False)
                db.commit()
                logger.info("User logged out successfully.")
                return True
            return False
        except SQLAlchemyError as e:
            db.rollback()
            logger.error(f"Database error during logout: {e}")
            return False
        except Exception as e:
            db.rollback()
            logger.error(f"Failed to logout: {e}")
            return False
    
    @staticmethod
    def logout_all_devices(db: Session, user_id: int) -> int:
        """Logout from all devices"""
        try:
            sessions = db.query(SessionToken).filter_by(user_id=user_id, is_active=True).all()
            count = len(sessions)
            for session in sessions:
                session.is_active = False
            # Revoke all persisted refresh tokens, including inactive sessions.
            db.query(RefreshToken).filter(
                RefreshToken.user_id == user_id,
                RefreshToken.is_valid == True,
            ).update({"is_valid": False}, synchronize_session=False)
            db.commit()
            logger.info(f"Logged out from {count} devices for user {user_id}")
            return count
        except SQLAlchemyError as e:
            db.rollback()
            logger.error(f"Database error during logout all devices: {e}")
            return 0
        except Exception as e:
            db.rollback()
            logger.error(f"Failed to logout all devices: {e}")
            return 0
    
    @staticmethod
    def get_active_sessions(db: Session, user_id: int) -> list:
        """Get all active sessions for user (multi-device tracking)"""
        try:
            sessions = db.query(SessionToken).filter_by(
                user_id=user_id,
                is_active=True
            ).all()
            
            return [{
                "session_id": s.id,
                "device_id": s.device_id,
                "last_activity": s.last_activity.isoformat(),
                "created_at": s.created_at.isoformat()
            } for s in sessions]
        except Exception as e:
            logger.error(f"Failed to get active sessions: {e}")
            return []
    
    @staticmethod
    def verify_access_token(db: Session, access_token: str) -> dict:
        """Verify if access token is valid"""
        try:
            session = db.query(SessionToken).filter_by(
                access_token_hash=token_fingerprint(access_token),
                is_active=True
            ).first()
            
            if not session:
                return {"valid": False, "error": "Invalid or expired access token"}
            
            # Update last activity
            session.last_activity = datetime.now(timezone.utc).replace(tzinfo=None)
            db.commit()
            
            user = db.query(User).filter_by(id=session.user_id).first()
            
            return {
                "valid": True,
                "user_id": session.user_id,
                "user_name": user.user_name if user else None,
                "device_id": session.device_id
            }
        except SQLAlchemyError as e:
            db.rollback()
            logger.error(f"Database error during token verification: {e}")
            return {"valid": False, "error": "Token verification failed due to database error"}
        except Exception as e:
            db.rollback()
            logger.error(f"Failed to verify access token: {e}")
            return {"valid": False, "error": "Token verification failed"}
    
    @staticmethod
    def queue_offline_data(db: Session, user_id: int, data_type: str, payload: dict) -> dict:
        """Queue data when offline (e.g., sales made offline)"""
        try:
            queue_item = OfflineDataQueue(
                user_id=user_id,
                data_type=data_type,
                data_payload=json.dumps(payload)
            )
            db.add(queue_item)
            db.commit()
            
            return {
                "queued": True,
                "queue_id": queue_item.id,
                "type": data_type,
                "will_sync_when_online": True
            }
        except SQLAlchemyError as e:
            db.rollback()
            logger.error(f"Database error queuing offline data: {e}")
            return {"queued": False, "error": "Database error occurred"}
        except Exception as e:
            db.rollback()
            logger.error(f"Failed to queue offline data: {e}")
            return {"queued": False, "error": "The operation could not be completed. Please try again."}
    
    @staticmethod
    def sync_offline_queue(db: Session, user_id: int) -> dict:
        """Sync all pending offline data when app comes online"""
        try:
            pending = db.query(OfflineDataQueue).filter_by(
                user_id=user_id,
                synced=False
            ).all()
            
            if not pending:
                return {"synced": True, "count": 0, "message": "No offline data to sync"}
            
            synced_items = []
            for item in pending:
                try:
                    # In real implementation, process each item based on type
                    # For now, just mark as synced
                    item.synced = True
                    item.sync_timestamp = datetime.now(timezone.utc).replace(tzinfo=None)
                    synced_items.append({
                        "id": item.id,
                        "type": item.data_type,
                        "synced": True
                    })
                except Exception as e:
                    synced_items.append({
                        "id": item.id,
                        "type": item.data_type,
                        "error": "The operation could not be completed. Please try again."
                    })
            
            db.commit()
            
            return {
                "synced": True,
                "count": len(synced_items),
                "items": synced_items,
                "message": f"Synced {len(synced_items)} offline items"
            }
        except SQLAlchemyError as e:
            db.rollback()
            logger.error(f"Database error syncing offline queue: {e}")
            return {"synced": False, "error": "Database error occurred"}
        except Exception as e:
            db.rollback()
            logger.error(f"Failed to sync offline queue: {e}")
            return {"synced": False, "error": "The operation could not be completed. Please try again."}
    
    @staticmethod
    def delete_expired_tokens(db: Session) -> int:
        """Cleanup expired refresh tokens"""
        try:
            expired = db.query(RefreshToken).filter(
                RefreshToken.expires_at < datetime.now(timezone.utc).replace(tzinfo=None)
            ).delete(synchronize_session=False)
            db.commit()
            logger.info(f"Deleted {expired} expired refresh tokens")
            return expired
        except SQLAlchemyError as e:
            db.rollback()
            logger.error(f"Database error deleting expired tokens: {e}")
            return 0
        except Exception as e:
            db.rollback()
            logger.error(f"Failed to delete expired tokens: {e}")
            return 0
