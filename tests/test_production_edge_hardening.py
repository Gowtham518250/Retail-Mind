"""Release regressions for production middleware and legacy auth edge cases."""
from pathlib import Path
import os

import pytest
from fastapi import HTTPException
from starlette.requests import Request

ROOT = Path(__file__).resolve().parents[1]


def source(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def test_cors_allows_guest_order_tracking_header():
    app_source = source("app.py")
    allowed_headers = app_source.split("allow_headers=[", 1)[1].split("]", 1)[0]
    assert '"X-Guest-Tracking-Token"' in allowed_headers


def test_order_transition_precheck_scopes_lookup_to_authenticated_shop():
    middleware_source = source("production_hardening_middleware.py")
    assert "def _authorized_owner_id(" in middleware_source
    assert "owner_id = _authorized_owner_id(request)" in middleware_source
    assert "OnlineOrder.id == order_id" in middleware_source
    assert "OnlineOrder.shop_id == owner_id" in middleware_source


def test_hardened_auth_tokens_include_role_claims():
    os.environ.setdefault(
        "SECRET_KEY",
        "ci-production-edge-hardening-test-secret-key-1234567890",
    )
    import jwt
    import auth_hardening_service as auth

    access, refresh = auth._create_tokens(123, "owner@example.com", "OWNER")
    access_payload = jwt.decode(
        access, auth.SECRET_KEY, algorithms=[auth.ALGORITHM]
    )
    refresh_payload = jwt.decode(
        refresh, auth.SECRET_KEY, algorithms=[auth.ALGORITHM]
    )
    assert access_payload["role"] == "OWNER"
    assert access_payload["user_type"] == "OWNER"
    assert access_payload["type"] == "access"
    assert refresh_payload["role"] == "OWNER"
    assert refresh_payload["user_type"] == "OWNER"
    assert refresh_payload["type"] == "refresh"


def test_hardened_active_sessions_cannot_be_read_by_another_owner():
    os.environ.setdefault(
        "SECRET_KEY",
        "ci-production-edge-hardening-test-secret-key-1234567890",
    )
    import auth_hardening_service as auth

    with pytest.raises(HTTPException) as error:
        auth.get_active_sessions(999, current_user=123, db=object())
    assert error.value.status_code == 403


def test_owner_id_extractor_rejects_non_owner_and_refresh_tokens(monkeypatch):
    import production_hardening_middleware as middleware

    request = Request({
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": "/store/owner/orders/4/action",
        "raw_path": b"/store/owner/orders/4/action",
        "query_string": b"action=ACCEPT",
        "headers": [(b"authorization", b"Bearer test-token")],
        "client": ("127.0.0.1", 12345),
        "server": ("example.test", 443),
    })

    monkeypatch.setattr(
        middleware,
        "decode_token",
        lambda token: {"sub": "123", "role": "OWNER", "type": "access"},
    )
    assert middleware._authorized_owner_id(request) == 123

    monkeypatch.setattr(
        middleware,
        "decode_token",
        lambda token: {"sub": "123", "role": "CUSTOMER", "type": "access"},
    )
    assert middleware._authorized_owner_id(request) is None

    monkeypatch.setattr(
        middleware,
        "decode_token",
        lambda token: {"sub": "123", "role": "OWNER", "type": "refresh"},
    )
    assert middleware._authorized_owner_id(request) is None

    monkeypatch.setattr(
        middleware,
        "decode_token",
        lambda token: {"sub": "123", "role": "OWNER", "type": "realtime"},
    )
    assert middleware._authorized_owner_id(request) is None


def test_hardened_registration_persists_account_profile_and_session_atomically():
    auth_source = source("auth_hardening_service.py")
    register = auth_source.split('def register_user', 1)[1].split(
        'class HardenedLoginRequest', 1
    )[0]
    assert "db.add(new_user)" in register
    assert "db.add(" in register and "ShopProfile(" in register
    assert register.index("_store_refresh_token") < register.index("db.commit()")
    assert register.index("_create_session_token") < register.index("db.commit()")

    store = auth_source.split("def _store_refresh_token", 1)[1].split(
        "def _create_session_token", 1
    )[0]
    assert "db.flush()" in store


def test_hardened_login_has_rate_limit_and_account_lockout():
    auth_source = source("auth_hardening_service.py")
    login = auth_source.split('def login_user', 1)[1].split(
        '@router.post("/refresh"', 1
    )[0]
    decorator_context = auth_source.split('@router.post("/login"', 1)[1].split(
        "def login_user", 1
    )[0]
    assert "rate_limit_endpoint(max_requests=5, window_seconds=60)" in decorator_context
    assert "check_login_lockout(ip)" in login
    assert "record_login_failure(ip)" in login
    assert "if not user.is_active" in login


def test_fallback_procfile_uses_the_hardened_production_entrypoint():
    procfile = source("Procfile")
    assert "production_app:app" in procfile
    assert "uvicorn app:api" not in procfile


def test_hardened_login_commits_persisted_access_session():
    auth_source = source("auth_hardening_service.py")
    login = auth_source.split('def login_user', 1)[1].split(
        '@router.post("/refresh"', 1
    )[0]
    assert "_store_refresh_token(db, user.id, refresh_token)" in login
    assert "_create_session_token(db, user.id, access_token, refresh_token)" in login
    assert login.index("_create_session_token") < login.index("db.commit()")


def test_hardened_refresh_rotates_only_the_matching_device_session():
    auth_source = source("auth_hardening_service.py")
    refresh = auth_source.split('def refresh_token(', 1)[1].split(
        '@router.post("/logout"', 1
    )[0]
    helper = auth_source.split("def _update_session_token(", 1)[1]
    assert "with_for_update()" in refresh
    assert "previous_refresh_token_id=refresh_token_record.id" in refresh
    assert "SessionToken.refresh_token_id == previous_refresh_token_id" in helper
    assert "SessionToken.user_id == user_id" in helper


def test_hardened_single_device_logout_revokes_its_refresh_token():
    auth_source = source("auth_hardening_service.py")
    logout = auth_source.split('def logout_user(', 1)[1].split(
        '@router.post("/logout-all"', 1
    )[0]
    assert "session.refresh_token_id" in logout
    assert '"is_valid": False' in logout
    assert "db.commit()" in logout
