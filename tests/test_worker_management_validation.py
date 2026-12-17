"""Regression tests for worker validation, unique attendance PINs, and removal."""
from inspect import getsource

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from attendance import WorkerCreate, WorkerUpdate, get_workers, delete_worker
from worker_deletion import hard_delete_worker
from models import Attendance, Invoice, LeaveRequest, WorkerIdentityArchive, WorkerOfflineAttributionProof
from models import Worker
from worker_pins import ensure_unique_worker_pin


def test_worker_create_requires_positive_salary_and_four_digit_pin():
    valid = WorkerCreate(name="Ravi", salary=12000, pin="4821")
    assert valid.salary == 12000
    assert valid.pin == "4821"

    for payload in (
        {"name": "Ravi", "pin": "4821"},
        {"name": "Ravi", "salary": 0, "pin": "4821"},
        {"name": "Ravi", "salary": -1, "pin": "4821"},
        {"name": "Ravi", "salary": 12000},
        {"name": "Ravi", "salary": 12000, "pin": "123"},
        {"name": "Ravi", "salary": 12000, "pin": "12a4"},
    ):
        with pytest.raises(ValidationError):
            WorkerCreate(**payload)


def test_worker_update_rejects_non_positive_salary_and_bad_pin():
    with pytest.raises(ValidationError):
        WorkerUpdate(salary=0)
    with pytest.raises(ValidationError):
        WorkerUpdate(salary=-10)
    with pytest.raises(ValidationError):
        WorkerUpdate(pin="12x4")
    assert WorkerUpdate(salary=1, pin="5678")


def test_attendance_pin_is_unique_per_shop():
    class Query:
        def __init__(self, found):
            self.found = found

        def filter(self, *conditions):
            return self

        def first(self):
            return self.found

    class FakeDB:
        def __init__(self, found):
            self.found = found

        def query(self, _column):
            return Query(self.found)

    assert ensure_unique_worker_pin(
        FakeDB(None), shop_id=10, pin="1234"
    ) == "1234"

    with pytest.raises(HTTPException) as exc:
        ensure_unique_worker_pin(FakeDB((7,)), shop_id=10, pin="1234")
    assert exc.value.status_code == 409


def test_worker_model_has_partial_unique_pin_index_per_shop():
    indexes = {index.name: index for index in Worker.__table__.indexes}
    assert "uq_workers_shopkeeper_pin" in indexes
    index = indexes["uq_workers_shopkeeper_pin"]
    assert index.unique is True
    assert [column.name for column in index.columns] == ["shopkeeper_id", "pin"]


def test_active_worker_list_hides_removed_records():
    source = getsource(get_workers)
    assert "Worker.shopkeeper_id == user_id" in source
    assert 'func.lower(func.coalesce(Worker.status, "active")) == "active"' in source


def test_delete_worker_uses_physical_delete_service():
    route_source = getsource(delete_worker)
    service_source = getsource(hard_delete_worker)
    assert "hard_delete_worker" in route_source
    assert "db.delete(worker)" in service_source
    assert "WorkerIdentityArchive" in service_source
    assert "sold_by_worker_id_snapshot" in service_source
    assert "sold_by_worker_name_snapshot" in service_source
    assert "worker_id_snapshot" in service_source
    assert "WorkerOfflineAttributionProof" in service_source
    assert "offline_attribution_expires_at > now" in service_source


def test_worker_history_snapshots_are_not_foreign_keys():
    assert Attendance.__table__.c.worker_id_snapshot.foreign_keys == set()
    assert LeaveRequest.__table__.c.worker_id_snapshot.foreign_keys == set()
    assert Invoice.__table__.c.sold_by_worker_id_snapshot.foreign_keys == set()
    assert WorkerIdentityArchive.__table__.c.worker_id.foreign_keys == set()
    assert WorkerOfflineAttributionProof.__table__.c.worker_id.foreign_keys == set()


def test_worker_attendance_pin_is_unique_for_each_shop():
    indexes = {index.name: index for index in Worker.__table__.indexes}
    index = indexes["uq_workers_shopkeeper_pin"]
    assert index.unique is True
    assert [column.name for column in index.columns] == ["shopkeeper_id", "pin"]
