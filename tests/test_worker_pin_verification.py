from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from auth_routes import VerifyWorkerPinRequest, verify_worker_pin
from models import User, Worker


class _FakeQuery:
    def __init__(self, db, model):
        self.db = db
        self.model = model

    def filter(self, *expressions):
        self.db.filters.setdefault(self.model, []).extend(expressions)
        return self

    def first(self):
        if self.model is User:
            return self.db.owner
        return None

    def all(self):
        if self.model is Worker:
            return list(self.db.workers)
        return []


class _FakeDb:
    def __init__(self, owner, workers):
        self.owner = owner
        self.workers = workers
        self.filters = {}

    def query(self, model):
        return _FakeQuery(self, model)


def _request():
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/auth/verify-worker-pin",
            "headers": [],
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
            "scheme": "http",
            "query_string": b"",
        }
    )


@pytest.fixture(autouse=True)
def allow_rate_limit(monkeypatch):
    from rate_limiter import rate_limiter

    monkeypatch.setattr(
        rate_limiter,
        "is_allowed",
        lambda *args, **kwargs: (True, 4),
    )


def _owner(role="OWNER", active=True):
    return SimpleNamespace(id=42, user_type=role, is_active=active)


def _worker(worker_id=7, name="Ravi", pin="1234", status="active"):
    return SimpleNamespace(id=worker_id, name=name, pin=pin, status=status)


def _verify(db, pin="1234", owner_id=42):
    return verify_worker_pin(
        pin_request=VerifyWorkerPinRequest(pin=pin),
        request=_request(),
        current_user=owner_id,
        db=db,
    )


def test_correct_pin_returns_worker_identity_without_disclosing_pin():
    db = _FakeDb(_owner(), [_worker()])

    result = _verify(db)

    assert result == {
        "verified": True,
        "worker": {"id": 7, "name": "Ravi"},
    }
    assert "pin" not in result
    worker_filter = db.filters[Worker][0]
    assert 42 in worker_filter.compile().params.values()
    assert "shopkeeper_id" in str(worker_filter)


def test_on_leave_worker_can_verify_but_inactive_worker_cannot():
    on_leave_db = _FakeDb(_owner(), [_worker(status="on_leave")])
    inactive_db = _FakeDb(_owner(), [_worker(status="inactive")])

    assert _verify(on_leave_db)["worker"]["id"] == 7
    with pytest.raises(HTTPException) as error:
        _verify(inactive_db)
    assert error.value.status_code == 403


def test_wrong_pin_is_rejected():
    db = _FakeDb(_owner(), [_worker()])

    with pytest.raises(HTTPException) as error:
        _verify(db, pin="9999")

    assert error.value.status_code == 403
    assert error.value.detail == "Invalid Staff PIN"


def test_duplicate_active_pin_is_rejected_as_ambiguous():
    db = _FakeDb(
        _owner(),
        [
            _worker(worker_id=7, name="Ravi"),
            _worker(worker_id=8, name="Kiran"),
        ],
    )

    with pytest.raises(HTTPException) as error:
        _verify(db)

    assert error.value.status_code == 409


def test_non_owner_or_inactive_owner_cannot_verify_staff_pin():
    with pytest.raises(HTTPException) as wrong_role:
        _verify(_FakeDb(_owner(role="WORKER"), [_worker()]))
    assert wrong_role.value.status_code == 403

    with pytest.raises(HTTPException) as inactive_owner:
        _verify(_FakeDb(_owner(active=False), [_worker()]))
    assert inactive_owner.value.status_code == 403


def test_pin_must_be_exactly_four_ascii_digits():
    db = _FakeDb(_owner(), [_worker()])
    with pytest.raises(HTTPException) as error:
        _verify(db, pin="12x4")
    assert error.value.status_code == 400
