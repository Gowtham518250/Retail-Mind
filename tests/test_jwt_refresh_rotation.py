"""Regression tests for persisted single-use JWT refresh sessions."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials

from db import sessionLocal
from models import User, RefreshToken, SessionToken
from security import (
    SECRET_KEY, ALGORITHM, REFRESH_TOKEN_EXPIRE_DAYS,
    hash_password, create_access_token, create_refresh_token, token_fingerprint,
)
from jwt_session_service import persist_jwt_session, rotate_jwt_refresh_token
from session_service import SessionService
import security


def _create_test_user(db):
    suffix = uuid.uuid4().hex
    user = User(
        user_name="JWT Rotation Test",
        email=f"jwt-rotation-{suffix}@example.com",
        password=hash_password("TestPassword123!"),
        user_type="OWNER",
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _cleanup_user(db, user_id):
    db.query(SessionToken).filter(SessionToken.user_id == user_id).delete(synchronize_session=False)
    db.query(RefreshToken).filter(RefreshToken.user_id == user_id).delete(synchronize_session=False)
    db.query(User).filter(User.id == user_id).delete(synchronize_session=False)
    db.commit()


def _issue_access(user_id):
    return create_access_token(
        data={"sub": str(user_id), "role": "OWNER", "user_type": "OWNER"}
    )


def test_jwt_refresh_token_rotates_once_and_persists_replacement():
    db = sessionLocal()
    user = _create_test_user(db)
    old_access = _issue_access(user.id)
    old_refresh = create_refresh_token(user.id, "OWNER")
    try:
        persist_jwt_session(db, user.id, old_access, old_refresh, "test-device")
        db.commit()

        result = rotate_jwt_refresh_token(db, old_refresh)
        db.commit()

        old_row = db.query(RefreshToken).filter(RefreshToken.token_hash == token_fingerprint(old_refresh)).one()
        new_row = db.query(RefreshToken).filter(
            RefreshToken.token_hash == token_fingerprint(result["refresh_token"])
        ).one()
        assert old_row.is_valid is False
        assert new_row.is_valid is True

        with pytest.raises(HTTPException) as error:
            rotate_jwt_refresh_token(db, old_refresh)
        assert error.value.status_code == 401

        # Reuse of the consumed credential revokes the replacement as well.
        db.expire_all()
        assert db.query(RefreshToken).filter(
            RefreshToken.token_hash == token_fingerprint(result["refresh_token"])
        ).one().is_valid is False
        assert db.query(SessionToken).filter(
            SessionToken.user_id == user.id,
            SessionToken.is_active == True,
        ).count() == 0
    finally:
        _cleanup_user(db, user.id)
        db.close()


def test_untracked_legacy_jwt_is_upgraded_once_then_replay_is_rejected(monkeypatch):
    import jwt
    monkeypatch.setenv("LEGACY_JWT_REFRESH_ACCEPT_UNTIL", "2099-01-01T00:00:00Z")

    db = sessionLocal()
    user = _create_test_user(db)
    legacy_token = jwt.encode(
        {
            "sub": str(user.id),
            "role": "OWNER",
            "type": "refresh",
            "exp": datetime.now(timezone.utc) + timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS),
        },
        SECRET_KEY,
        algorithm=ALGORITHM,
    )
    try:
        result = rotate_jwt_refresh_token(db, legacy_token)
        db.commit()
        tombstone = db.query(RefreshToken).filter(
            RefreshToken.token_hash == token_fingerprint(legacy_token)
        ).one()
        assert tombstone.is_valid is False
        assert result["refresh_token"]

        with pytest.raises(HTTPException) as error:
            rotate_jwt_refresh_token(db, legacy_token)
        assert error.value.status_code == 401

        # Reusing the tombstoned legacy JWT revokes the replacement session.
        db.expire_all()
        assert db.query(RefreshToken).filter(
            RefreshToken.token_hash == token_fingerprint(result["refresh_token"])
        ).one().is_valid is False
        assert db.query(SessionToken).filter(
            SessionToken.user_id == user.id,
            SessionToken.is_active == True,
        ).count() == 0
    finally:
        _cleanup_user(db, user.id)
        db.close()




def test_expired_jwt_refresh_never_falls_back_to_opaque_rotation(monkeypatch):
    import jwt
    from session_routes import RefreshRequest, refresh_token as refresh_endpoint
    from session_service import SessionService

    expired_token = jwt.encode(
        {
            "sub": "123",
            "role": "OWNER",
            "type": "refresh",
            "jti": "expired-refresh-test",
            "exp": datetime.now(timezone.utc) - timedelta(minutes=1),
        },
        SECRET_KEY,
        algorithm=ALGORITHM,
    )

    def should_not_fall_back(*_args, **_kwargs):
        pytest.fail("An expired JWT must never be treated as an opaque legacy token.")

    monkeypatch.setattr(SessionService, "refresh_access_token", should_not_fall_back)
    with pytest.raises(HTTPException) as error:
        refresh_endpoint(
            RefreshRequest(refresh_token=expired_token),
            db=None,
            _rl=None,
        )
    assert error.value.status_code == 401



def test_customer_role_cannot_use_shop_refresh_rotation():
    import jwt

    token = jwt.encode(
        {
            "sub": "123",
            "role": "CUSTOMER",
            "type": "refresh",
            "jti": "customer-refresh-test",
            "exp": datetime.now(timezone.utc) + timedelta(days=7),
        },
        SECRET_KEY,
        algorithm=ALGORITHM,
    )
    with pytest.raises(HTTPException) as error:
        rotate_jwt_refresh_token(None, token)
    assert error.value.status_code == 401


def test_refresh_token_role_must_match_database_account_role():
    db = sessionLocal()
    user = _create_test_user(db)
    mismatched_refresh = create_refresh_token(user.id, "WORKER")
    try:
        with pytest.raises(HTTPException) as error:
            rotate_jwt_refresh_token(db, mismatched_refresh)
        assert error.value.status_code == 401
    finally:
        _cleanup_user(db, user.id)
        db.close()


def test_untracked_legacy_jwt_is_rejected_after_migration_deadline(monkeypatch):
    import jwt

    monkeypatch.setenv("LEGACY_JWT_REFRESH_ACCEPT_UNTIL", "2020-01-01T00:00:00Z")
    db = sessionLocal()
    user = _create_test_user(db)
    legacy_token = jwt.encode(
        {
            "sub": str(user.id),
            "role": "OWNER",
            "type": "refresh",
            "exp": datetime.now(timezone.utc) + timedelta(days=7),
        },
        SECRET_KEY,
        algorithm=ALGORITHM,
    )
    try:
        with pytest.raises(HTTPException) as error:
            rotate_jwt_refresh_token(db, legacy_token)
        assert error.value.status_code == 401
    finally:
        _cleanup_user(db, user.id)
        db.close()


def test_logout_all_revokes_persisted_refresh_sessions():
    db = sessionLocal()
    user = _create_test_user(db)
    access = _issue_access(user.id)
    refresh = create_refresh_token(user.id, "OWNER")
    try:
        persist_jwt_session(db, user.id, access, refresh, "test-device")
        db.commit()
        count = SessionService.logout_all_devices(db, user.id)
        assert count == 1
        row = db.query(RefreshToken).filter(RefreshToken.token_hash == token_fingerprint(refresh)).one()
        assert row.is_valid is False
        with pytest.raises(HTTPException) as error:
            rotate_jwt_refresh_token(db, refresh)
        assert error.value.status_code == 401
        db.rollback()
    finally:
        _cleanup_user(db, user.id)
        db.close()


def test_access_tokens_are_unique_when_issued_in_the_same_second():
    payload = {"sub": "999", "role": "OWNER", "user_type": "OWNER"}
    first = create_access_token(payload)
    second = create_access_token(payload)
    assert first != second


def test_auth_token_issue_routes_commit_persisted_sessions():
    from pathlib import Path

    auth_source = (Path(__file__).resolve().parents[1] / "auth_routes.py").read_text()
    for marker in (
        'device_id="registration")',
        'device_id="google-login")',
        'device_id="password-login")',
    ):
        section = auth_source.split("persist_jwt_session", 1)
        assert marker in auth_source
    assert 'device_id="registration")\n    try:\n        db.commit()' in auth_source
    assert 'device_id="google-login")\n    try:\n        db.commit()' in auth_source
    assert 'device_id="password-login")\n        try:\n            db.commit()' in auth_source


def test_refresh_rotation_commits_before_returning_replacement_tokens():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "jwt_session_service.py").read_text()
    rotation = source.split("def rotate_jwt_refresh_token", 1)[1]
    assert "db.commit()" in rotation
    assert rotation.index("db.commit()") < rotation.index('return {')


def test_password_reset_revokes_all_persisted_sessions_and_refresh_tokens():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "auth_routes.py").read_text()
    reset_handler = source.split("def verify_reset_otp", 1)[1].split(
        "class ResetPasswordRequest", 1
    )[0]
    assert 'SessionToken.is_active == True' in reset_handler
    assert 'RefreshToken.is_valid == True' in reset_handler
    assert 'SessionToken.is_active == False' not in reset_handler
    assert reset_handler.index('RefreshToken.is_valid == True') < reset_handler.index("db.commit()")
    assert reset_handler.index('SessionToken.is_active == True') < reset_handler.index("db.commit()")


def test_all_primary_jwt_login_flows_commit_the_persisted_session():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "auth_routes.py").read_text()
    for marker in (
        'device_id="registration")\n    try:\n        db.commit()',
        'device_id="google-login")\n    try:\n        db.commit()',
        'device_id="password-login")\n        try:\n            db.commit()',
    ):
        assert marker in source


def test_revoked_owner_access_jwt_is_rejected_by_request_authentication():
    db = sessionLocal()
    user = _create_test_user(db)
    access = _issue_access(user.id)
    refresh = create_refresh_token(user.id, "OWNER")
    credentials = HTTPAuthorizationCredentials(
        scheme="Bearer",
        credentials=access,
    )
    try:
        persist_jwt_session(db, user.id, access, refresh, "test-device")
        db.commit()

        authenticated = security.get_current_user_dict(credentials, db=db)
        assert authenticated["user_id"] == user.id

        db.query(SessionToken).filter(
            SessionToken.user_id == user.id,
            SessionToken.access_token_hash == token_fingerprint(access),
        ).update({"is_active": False}, synchronize_session=False)
        db.commit()

        with pytest.raises(HTTPException) as error:
            security.get_current_user_dict(credentials, db=db)
        assert error.value.status_code == 401
    finally:
        _cleanup_user(db, user.id)
        db.close()


def test_legacy_opaque_refresh_token_rotates_to_tracked_jwt_session():
    db = sessionLocal()
    user = _create_test_user(db)
    old_refresh = uuid.uuid4().hex + uuid.uuid4().hex
    old_access = "legacy-opaque-access-token"
    old_row = RefreshToken(
        user_id=user.id,
        token_hash=token_fingerprint(old_refresh),
        expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=7),
        is_valid=True,
    )
    try:
        db.add(old_row)
        db.flush()
        db.add(
            SessionToken(
                user_id=user.id,
                access_token_hash=token_fingerprint(old_access),
                refresh_token_id=old_row.id,
                device_id="legacy-device",
                is_active=True,
            )
        )
        db.commit()

        result = SessionService.refresh_access_token(
            db, old_refresh, device_id="legacy-device"
        )
        assert result["success"] is True
        assert result["refresh_token"] != old_refresh

        old_record = db.query(RefreshToken).filter(
            RefreshToken.token_hash == token_fingerprint(old_refresh)
        ).one()
        new_record = db.query(RefreshToken).filter(
            RefreshToken.token_hash == token_fingerprint(result["refresh_token"])
        ).one()
        assert old_record.is_valid is False
        assert new_record.is_valid is True

        old_session = db.query(SessionToken).filter(
            SessionToken.access_token_hash == token_fingerprint(old_access)
        ).one()
        assert old_session.is_active is False

        import jwt
        from security import SECRET_KEY, ALGORITHM
        payload = jwt.decode(
            result["access_token"], SECRET_KEY, algorithms=[ALGORITHM]
        )
        assert payload["type"] == "access"
        assert payload["role"] == "OWNER"
        new_session = db.query(SessionToken).filter(
            SessionToken.access_token_hash == token_fingerprint(result["access_token"]),
            SessionToken.is_active == True,
        ).one()
        assert new_session.refresh_token_id == new_record.id

        replay = SessionService.refresh_access_token(db, old_refresh)
        assert "reuse detected" in replay["error"].lower()

        db.expire_all()
        new_record = db.query(RefreshToken).filter(
            RefreshToken.token_hash == token_fingerprint(result["refresh_token"])
        ).one()
        new_session = db.query(SessionToken).filter(
            SessionToken.access_token_hash == token_fingerprint(result["access_token"])
        ).one()
        assert new_record.is_valid is False
        assert new_session.is_active is False
    finally:
        _cleanup_user(db, user.id)
        db.close()


def test_deactivated_user_cannot_use_an_active_tracked_access_jwt():
    db = sessionLocal()
    user = _create_test_user(db)
    access = _issue_access(user.id)
    refresh = create_refresh_token(user.id, "OWNER")
    credentials = HTTPAuthorizationCredentials(
        scheme="Bearer",
        credentials=access,
    )
    try:
        persist_jwt_session(db, user.id, access, refresh, "test-device")
        db.commit()

        user.is_active = False
        db.commit()

        with pytest.raises(HTTPException) as error:
            security.get_current_user_dict(credentials, db=db)
        assert error.value.status_code == 401
    finally:
        _cleanup_user(db, user.id)
        db.close()


def test_new_jwt_sessions_never_store_plaintext_tokens():
    db = sessionLocal()
    user = _create_test_user(db)
    access = _issue_access(user.id)
    refresh = create_refresh_token(user.id, "OWNER")
    try:
        persist_jwt_session(db, user.id, access, refresh, "test-device")
        db.commit()
        refresh_row = db.query(RefreshToken).filter(
            RefreshToken.token_hash == token_fingerprint(refresh)
        ).one()
        session_row = db.query(SessionToken).filter(
            SessionToken.access_token_hash == token_fingerprint(access)
        ).one()
        assert refresh_row.token is None
        assert session_row.access_token is None
    finally:
        _cleanup_user(db, user.id)
        db.close()
