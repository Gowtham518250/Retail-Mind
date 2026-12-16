import os

os.environ.setdefault(
    "SECRET_KEY",
    "unit-test-access-token-boundary-secret-key-123456789",
)

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials

import security


def _credentials():
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials="test-token")


class _FakeAccountQuery:
    def __init__(self, row=(42,)):
        self.row = row

    def filter(self, *args, **kwargs):
        return self

    def first(self):
        return self.row


class _ActiveShopAccountDb:
    def __init__(self, account_row=(42,)):
        self.account_row = account_row

    def query(self, *args, **kwargs):
        return _FakeAccountQuery(self.account_row)


def test_shop_access_rejects_missing_or_inactive_database_account(monkeypatch):
    monkeypatch.setattr(
        security,
        "decode_token",
        lambda token: {"sub": "42", "role": "OWNER"},
    )

    with pytest.raises(HTTPException) as error:
        security.get_current_user_dict(
            _credentials(),
            db=_ActiveShopAccountDb(account_row=None),
        )

    assert error.value.status_code == 401


def test_access_token_role_is_normalized(monkeypatch):
    monkeypatch.setattr(
        security,
        "decode_token",
        lambda token: {"sub": "42", "role": "owner"},
    )

    result = security.get_current_user_dict(_credentials(), db=_ActiveShopAccountDb())

    assert result["user_id"] == 42
    assert result["role"] == "OWNER"


@pytest.mark.parametrize(
    "payload",
    [
        {"sub": "42"},
        {"sub": "42", "role": ""},
        {"sub": "42", "role": "ADMIN"},
        {"sub": "42", "role": None},
    ],
)
def test_access_token_with_missing_or_unknown_role_is_rejected(monkeypatch, payload):
    monkeypatch.setattr(security, "decode_token", lambda token: payload)

    with pytest.raises(HTTPException) as error:
        security.get_current_user_dict(_credentials())

    assert error.value.status_code == 401


@pytest.mark.parametrize("subject", [None, "", "not-an-id", "0", "-1"])
def test_invalid_access_token_subject_is_rejected(monkeypatch, subject):
    monkeypatch.setattr(
        security,
        "decode_token",
        lambda token: {"sub": subject, "role": "OWNER"},
    )

    with pytest.raises(HTTPException) as error:
        security.get_current_user(_credentials())

    assert error.value.status_code == 401


@pytest.mark.parametrize("token_type", ["refresh", "realtime", "password_reset", "unknown"])
def test_non_access_token_types_cannot_be_used_for_api_access(monkeypatch, token_type):
    payload = {"sub": "42", "role": "OWNER", "type": token_type}
    monkeypatch.setattr(security, "decode_token", lambda token: payload)

    with pytest.raises(HTTPException) as user_error:
        security.get_current_user(_credentials())
    assert user_error.value.status_code == 401

    with pytest.raises(HTTPException) as role_error:
        security.get_current_user_dict(_credentials())
    assert role_error.value.status_code == 401


def test_storefront_customer_token_cannot_enter_shop_id_endpoints(monkeypatch):
    monkeypatch.setattr(
        security,
        "decode_token",
        lambda token: {"sub": "42", "role": "CUSTOMER"},
    )

    with pytest.raises(HTTPException) as error:
        security.get_current_user(_credentials())

    assert error.value.status_code == 403


def test_owner_access_identity_remains_accepted(monkeypatch):
    monkeypatch.setattr(
        security,
        "decode_token",
        lambda token: {"sub": "42", "role": "owner", "user_type": "OWNER"},
    )

    db = _ActiveShopAccountDb()
    assert security.get_current_user(_credentials(), db=db) == 42
    assert security.get_current_user_dict(_credentials(), db=db)["role"] == "OWNER"


def test_worker_token_cannot_enter_owner_shop_id_endpoints(monkeypatch):
    monkeypatch.setattr(
        security,
        "decode_token",
        lambda token: {"sub": "42", "role": "WORKER", "user_type": "WORKER"},
    )

    with pytest.raises(HTTPException) as error:
        security.get_current_user(_credentials())

    assert error.value.status_code == 403

    class FakeResult:
        def mappings(self):
            return self

        def all(self):
            return [{"shop_id": 99}]

    class FakeDb(_ActiveShopAccountDb):
        def execute(self, *args, **kwargs):
            return FakeResult()

    worker = security.get_current_user_dict(_credentials(), db=FakeDb())
    assert worker["user_id"] == 42
    assert worker["shop_id"] == 99
    assert worker["role"] == "WORKER"
