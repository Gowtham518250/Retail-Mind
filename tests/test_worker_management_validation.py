"""Worker-directory validation and uniqueness regressions."""
from decimal import Decimal

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from attendance import WorkerCreate as AttendanceWorkerCreate, WorkerUpdate as AttendanceWorkerUpdate
from retail_intelligence import WorkerCreate as RetailWorkerCreate, WorkerUpdate as RetailWorkerUpdate
from worker_management import ensure_unique_worker_attendance_pin


@pytest.mark.parametrize("schema", [AttendanceWorkerCreate, RetailWorkerCreate])
def test_worker_creation_requires_positive_salary_and_four_digit_pin(schema):
    with pytest.raises(ValidationError):
        schema(name="Ravi")
    with pytest.raises(ValidationError):
        schema(name="Ravi", salary=0, pin="1234")
    with pytest.raises(ValidationError):
        schema(name="Ravi", salary=10000, pin="123")
    with pytest.raises(ValidationError):
        schema(name="Ravi", salary=10000, pin="12a4")
    valid = schema(name="Ravi", salary=Decimal("10000.00"), pin="0123")
    assert valid.salary == Decimal("10000.00")
    assert valid.pin == "0123"


@pytest.mark.parametrize("schema", [AttendanceWorkerUpdate, RetailWorkerUpdate])
def test_worker_update_rejects_nonpositive_salary_and_malformed_pin(schema):
    for payload in ({"salary": 0}, {"salary": -1}, {"pin": "999"}, {"pin": "12x4"}):
        with pytest.raises(ValidationError):
            schema(**payload)


class _Query:
    def __init__(self, duplicate=None):
        self.duplicate = duplicate
        self.filters = []

    def filter(self, *expressions):
        self.filters.extend(expressions)
        return self

    def first(self):
        return self.duplicate


class _Db:
    def __init__(self, duplicate=None):
        self.query_object = _Query(duplicate)

    def query(self, *columns):
        return self.query_object


def test_worker_pin_duplicate_is_rejected_with_conflict():
    duplicate = object()
    db = _Db(duplicate)
    with pytest.raises(HTTPException) as error:
        ensure_unique_worker_attendance_pin(db, 42, "0123")
    assert error.value.status_code == 409
    assert "already assigned" in error.value.detail
    compiled = [str(item) for item in db.query_object.filters]
    assert any("workers.shopkeeper_id" in item for item in compiled)
    assert any("workers.pin" in item for item in compiled)


def test_pin_uniqueness_can_exclude_the_worker_being_updated():
    db = _Db()
    assert ensure_unique_worker_attendance_pin(db, 42, "0123", exclude_worker_id=7) == "0123"
    assert any("workers.id" in str(item) for item in db.query_object.filters)


def test_pin_uniqueness_rejects_non_ascii_digit_variants():
    db = _Db()
    with pytest.raises(HTTPException) as error:
        ensure_unique_worker_attendance_pin(db, 42, "１２３４")
    assert error.value.status_code == 422


def test_legacy_worker_routes_enforce_uniqueness_and_have_soft_delete():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    attendance_source = (root / "attendance.py").read_text(encoding="utf-8")
    retail_source = (root / "retail_intelligence.py").read_text(encoding="utf-8")
    auth_source = (root / "auth_routes.py").read_text(encoding="utf-8")
    assert "ensure_unique_worker_attendance_pin" in attendance_source
    assert "ensure_unique_worker_attendance_pin" in retail_source
    assert "ensure_unique_worker_attendance_pin" in auth_source
    assert '@router.delete("/workers/{worker_id}"' in retail_source
    assert "history_preserved" in retail_source


def test_worker_pin_migration_clears_legacy_collisions_and_adds_unique_index():
    from pathlib import Path

    migration = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/077_worker_attendance_pin_uniqueness.py"
    ).read_text(encoding="utf-8")
    assert 'down_revision = "076_worker_billing_auth"' in migration
    assert "ROW_NUMBER() OVER" in migration
    assert "uq_workers_shopkeeper_pin" in migration
    assert "pin IS NOT NULL" in migration
