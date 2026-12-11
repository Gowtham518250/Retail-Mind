import os
from decimal import Decimal
from types import SimpleNamespace
import pytest
from pydantic import ValidationError

os.environ.setdefault("SECRET_KEY", "retail-mind-agent-ci-only-not-for-production")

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
    def __init__(self, worker=None): self.worker=worker; self.added=[]
    def query(self, model):
        if model is Worker: return _Query(self.worker)
        if model is AgentPendingAction: return _Query(None)
        raise AssertionError(f"Unexpected query model: {model}")
    def add(self, item): self.added.append(item)
    def flush(self): return None

def test_worker_tool_accepts_name_salary_and_forbids_shop_id():
    parsed=CreateWorkerArgs.model_validate({"name":"Gangadhar","salary":25000})
    assert parsed.name=="Gangadhar" and parsed.salary==Decimal("25000")
    with pytest.raises(ValidationError):
        CreateWorkerArgs.model_validate({"name":"Gangadhar","salary":25000,"shop_id":9})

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
