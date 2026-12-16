"""Regression tests for storefront-customer session revocation."""
import os
os.environ.setdefault("SECRET_KEY", "retail-mind-customer-session-tests-only-not-production")

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import online_store


def test_customer_logout_increments_auth_version_and_commits():
    customer = SimpleNamespace(id=42, is_active=True, auth_version=3)

    class Query:
        def filter(self, *_args, **_kwargs):
            return self

        def with_for_update(self):
            return self

        def first(self):
            return customer

    class FakeDB:
        committed = False

        def query(self, _model):
            return Query()

        def commit(self):
            self.committed = True

        def rollback(self):
            raise AssertionError("rollback should not be called")

    db = FakeDB()
    result = online_store.customer_logout(
        current_user={"user_id": 42},
        db=db,
    )

    assert result["success"] is True
    assert customer.auth_version == 4
    assert db.committed is True


def test_customer_logout_rolls_back_if_revocation_commit_fails():
    customer = SimpleNamespace(id=42, is_active=True, auth_version=1)

    class Query:
        def filter(self, *_args, **_kwargs):
            return self

        def with_for_update(self):
            return self

        def first(self):
            return customer

    class FakeDB:
        rolled_back = False

        def query(self, _model):
            return Query()

        def commit(self):
            raise RuntimeError("database unavailable")

        def rollback(self):
            self.rolled_back = True

    db = FakeDB()
    with pytest.raises(HTTPException) as error:
        online_store.customer_logout(
            current_user={"user_id": 42},
            db=db,
        )

    assert error.value.status_code == 503
    assert db.rolled_back is True
