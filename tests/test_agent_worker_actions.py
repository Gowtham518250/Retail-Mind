import os
from decimal import Decimal
from types import SimpleNamespace
import pytest
from pydantic import ValidationError

os.environ.setdefault("SECRET_KEY", "retail-mind-agent-ci-only-not-for-production")

from fastapi import HTTPException

from agentic import business_actions as business_actions_module
from agentic.business_actions import prepare_create_worker
from agentic.tools import CreateWorkerArgs, TOOL_DEFINITIONS
from models import AgentPendingAction, Worker

class _Query:
    def __init__(self, result=None): self.result=result
    def filter(self, *_args, **_kwargs): return self
    def first(self):
        if isinstance(self.result, list): return self.result[0] if self.result else None
        return self.result

class _Db:
    def __init__(self, worker=None, action=None):
        self.worker=worker
        self.action=action
        self.added=[]
    def query(self, model):
        if model is Worker: return _Query(self.worker)
        if model is AgentPendingAction: return _Query(self.action)
        raise AssertionError(f"Unexpected query model: {model}")
    def add(self, item):
        if isinstance(item, Worker) and item.id is None:
            item.id = 123
        self.added.append(item)
    def flush(self): return None

def test_worker_tool_accepts_name_salary_and_forbids_shop_id():
    parsed=CreateWorkerArgs.model_validate({"name":"Gangadhar","salary":25000})
    assert parsed.name=="Gangadhar" and parsed.salary==Decimal("25000")
    with pytest.raises(ValidationError):
        CreateWorkerArgs.model_validate({"name":"Gangadhar","salary":25000,"shop_id":9})
    with pytest.raises(ValidationError):
        CreateWorkerArgs.model_validate({"name":"Gangadhar","salary":25000,"pin":"4831"})

def test_worker_tool_allows_missing_salary_for_editable_draft():
    assert CreateWorkerArgs.model_validate({"name":"Gangadhar"}).salary is None

def test_worker_tool_is_allowlisted():
    names={x["function"]["name"] for x in TOOL_DEFINITIONS if x.get("type")=="function"}
    assert "prepare_create_worker" in names

def test_worker_creation_prepares_confirmation_preview_without_writing_worker():
    db=_Db()
    result=prepare_create_worker(
        db,shop_id=42,conversation_id="worker-create-conversation",
        request_text="Create a worker with name gangadhar with salary 25000",
        name="Gangadhar",salary=Decimal("25000"),
    )
    assert result["success"] is True
    assert result["preview"]["operation"]=="CREATE_WORKER"
    assert result["preview"]["worker_name"]=="Gangadhar"
    assert result["preview"]["salary_monthly"]==25000.0
    assert result["preview"]["position"]=="Staff"
    assert result["preview"]["confirmation_required"] is True
    assert result["preview"]["worker_pin_required"] is True
    assert "PIN" in result["preview"]["warning"]
    assert len(db.added)==1
    assert db.added[0].action_type=="CREATE_WORKER"
    assert db.added[0].status=="PENDING"

def test_worker_creation_rejects_invalid_phone_and_duplicate_name():
    with pytest.raises(ValueError,match="valid 10-digit"):
        prepare_create_worker(
            _Db(),shop_id=42,conversation_id="worker-create-invalid",
            request_text="Create worker Gangadhar",name="Gangadhar",
            salary=25000,phone="123",
        )
    with pytest.raises(ValueError,match="already exists"):
        prepare_create_worker(
            _Db(worker=SimpleNamespace(name="Gangadhar")),
            shop_id=42,conversation_id="worker-create-duplicate",
            request_text="Create worker Gangadhar",name="Gangadhar",salary=25000,
        )


def test_worker_creation_confirmation_rejects_missing_pin_before_locking(monkeypatch):
    def should_not_lock(*_args, **_kwargs):
        pytest.fail("A missing worker PIN must be rejected before locking the action")

    monkeypatch.setattr(business_actions_module, "_lock_and_verify_action", should_not_lock)
    pending_action = SimpleNamespace(status="PENDING")
    with pytest.raises(HTTPException) as exc:
        business_actions_module.confirm_create_worker(
            _Db(action=pending_action), shop_id=42, action_id="worker-action",
            supplied_preview_hash="a" * 64, worker_pin=None,
        )
    assert exc.value.status_code == 422
    assert "4-digit attendance PIN" in exc.value.detail


def test_worker_creation_confirmation_saves_separate_pin_without_returning_it(monkeypatch):
    action = SimpleNamespace(
        id="worker-action",
        status="PENDING",
        payload={
            "name": "Gangadhar", "salary": "25000.00", "phone": None,
            "address": None, "assigned_work": "Billing", "position": "Cashier",
        },
        preview={"operation": "CREATE_WORKER"},
    )
    monkeypatch.setattr(
        business_actions_module, "_lock_and_verify_action",
        lambda *_args, **_kwargs: (action, None),
    )
    monkeypatch.setattr(
        business_actions_module, "_finish_action",
        lambda _db, _action, result: result,
    )
    db = _Db(action=action)

    result = business_actions_module.confirm_create_worker(
        db, shop_id=42, action_id=action.id,
        supplied_preview_hash="a" * 64, worker_pin="4831",
    )

    created = next(item for item in db.added if isinstance(item, Worker))
    assert created.pin == "4831"
    assert "pin" not in action.payload
    assert "pin" not in result
    assert "4831" not in result["message"]


def test_completed_worker_confirmation_retry_does_not_require_pin(monkeypatch):
    prior = {"success": True, "worker_id": 77, "message": "Worker already created."}
    completed = SimpleNamespace(
        id="worker-action", status="COMPLETED", result=prior,
        preview={"operation": "CREATE_WORKER"}, payload={},
        preview_hash="a" * 64,
    )
    monkeypatch.setattr(business_actions_module, "_digest", lambda *_args: "a" * 64)
    result = business_actions_module.confirm_create_worker(
        _Db(action=completed), shop_id=42, action_id="worker-action",
        supplied_preview_hash="a" * 64, worker_pin=None,
    )
    assert result == prior

    with pytest.raises(HTTPException) as exc:
        business_actions_module.confirm_create_worker(
            _Db(action=completed), shop_id=42, action_id="worker-action",
            supplied_preview_hash="b" * 64, worker_pin=None,
        )
    assert exc.value.status_code == 409


def test_persistent_worker_draft_execution_passes_pin_to_confirmation(monkeypatch):
    from agentic import drafts as drafts_module

    draft = SimpleNamespace(
        id="draft-1", user_id=42, status="approved", pending_action_id="action-1",
        execution_result=None, execution_idempotency_key=None,
        workflow="create_worker", draft_type="CREATE_WORKER",
        fields={}, items=None, steps=None, missing_fields=[], ambiguous_fields=[],
        validation_errors=[], requires_confirmation=True, source_channel="text",
        expires_at=None, approved_at=None, executed_at=None, cancelled_at=None,
        created_at=None, updated_at=None, note=None, title="New worker",
    )
    pending = SimpleNamespace(id="action-1", preview_hash="a" * 64, action_type="CREATE_WORKER")
    captured = {}

    class Query:
        def __init__(self, model): self.model=model
        def filter(self, *_args, **_kwargs): return self
        def with_for_update(self): return self
        def first(self):
            if self.model is drafts_module.AgentDraft: return draft
            if self.model is AgentPendingAction: return pending
            return None

    class Db:
        def query(self, model): return Query(model)
        def commit(self): return None
        def rollback(self): return None

    def fake_confirm(_db, **kwargs):
        captured.update(kwargs)
        return {"success": True, "worker_id": 123}

    monkeypatch.setattr(drafts_module, "serialize_draft", lambda *_a, **_k: {"draft_id":"draft-1","status":"executed"})
    monkeypatch.setattr(drafts_module, "_expire_if_needed", lambda *_a: False)
    monkeypatch.setattr(drafts_module, "_record_draft_audit", lambda *_a, **_k: None)
    monkeypatch.setattr(drafts_module, "confirm_agent_action", fake_confirm, raising=False)
    import agentic.service as service_module
    monkeypatch.setattr(service_module, "confirm_agent_action", fake_confirm)

    result = drafts_module.execute_persistent_draft(
        Db(), shop_id=42, current_user={"id":42}, draft_id="draft-1",
        idempotency_key="test-key", worker_pin="4831",
    )
    assert captured["worker_pin"] == "4831"
    assert result["success"] is True
