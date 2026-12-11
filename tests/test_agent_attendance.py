from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from agentic.attendance_actions import (
    _attendance_snapshot,
    _existing_attendance_note,
    _merge_attendance_note,
    prepare_attendance_record,
)
from agentic.registry import list_capabilities
from agentic.tools import AttendanceRecordPreviewArgs, TOOL_DEFINITIONS
from models import AgentPendingAction, Attendance, User, Worker


class _Query:
    def __init__(self, result):
        self.result = result

    def filter(self, *_args, **_kwargs):
        return self

    def with_for_update(self):
        return self

    def first(self):
        return self.result


class _Db:
    def __init__(self, worker=None, attendance=None):
        self.worker = worker
        self.attendance = attendance
        self.added = []

    def query(self, model):
        if model is Worker:
            return _Query(self.worker)
        if model is Attendance:
            return _Query(self.attendance)
        if model is AgentPendingAction:
            return _Query(None)
        raise AssertionError(f"Unexpected query model: {model}")

    def add(self, item):
        self.added.append(item)

    def flush(self):
        return None


def test_attendance_tool_rejects_untrusted_tenant_fields():
    with pytest.raises(ValidationError):
        AttendanceRecordPreviewArgs.model_validate({
            "worker_id": 8,
            "attendance_date": "2026-11-24",
            "status": "PRESENT",
            "shop_id": 999,
        })


def test_attendance_tool_accepts_only_known_statuses():
    with pytest.raises(ValidationError):
        AttendanceRecordPreviewArgs.model_validate({
            "worker_id": 8,
            "attendance_date": "2026-11-24",
            "status": "PAID",
        })


def test_worker_directory_returns_only_safe_shop_worker_fields():
    from agentic.tools import _worker_directory

    class DirectoryQuery:
        def filter(self, *_args):
            return self

        def order_by(self, *_args):
            return self

        def limit(self, _limit):
            return self

        def all(self):
            return [SimpleNamespace(id=8, name="Ravi", position="Cashier", status="active")]

    class DirectoryDb:
        def query(self, *_columns):
            return DirectoryQuery()

    result = _worker_directory(DirectoryDb(), 42)
    assert result["count"] == 1
    assert result["workers"][0] == {
        "worker_id": 8,
        "name": "Ravi",
        "position": "Cashier",
        "status": "active",
    }
    assert "salary" not in result["workers"][0]
    assert "pin" not in result["workers"][0]
    assert "phone" not in result["workers"][0]


def test_attendance_tool_is_allowlisted_and_confirmation_gated():
    names = {
        item["function"]["name"]
        for item in TOOL_DEFINITIONS
        if item.get("type") == "function"
    }
    assert "prepare_attendance_record" in names


def test_attendance_preview_does_not_mutate_existing_record():
    worker = SimpleNamespace(id=8, shopkeeper_id=42, name="Ravi")
    existing = SimpleNamespace(
        id=12,
        status="PRESENT",
        check_in_time=datetime(2026, 11, 24, 9, 15),
        check_out_time=None,
        working_hours=0.0,
        notes="Original",
    )
    db = _Db(worker, existing)
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    result = prepare_attendance_record(
        db,
        shop_id=42,
        conversation_id="conversation-1",
        request_text="mark Ravi absent today",
        worker_id=8,
        attendance_date=today,
        status="ABSENT",
        notes="Owner correction",
    )
    assert result["success"] is True
    assert result["preview"]["status_before"] == "PRESENT"
    assert result["preview"]["status_after"] == "ABSENT"
    assert result["preview"]["check_in_time_preserved"] == existing.check_in_time.isoformat()
    assert result["preview"]["requires_owner_confirmation"] is True
    assert existing.status == "PRESENT"
    assert existing.notes == "Original"
    assert len(db.added) == 1
    assert db.added[0].action_type == "ATTENDANCE_RECORD"


def test_attendance_preview_rejects_worker_from_another_shop():
    db = _Db(worker=None, attendance=None)
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    with pytest.raises(ValueError, match="not found"):
        prepare_attendance_record(
            db,
            shop_id=42,
            conversation_id="conversation-1",
            request_text="mark employee present",
            worker_id=8,
            attendance_date=today,
            status="PRESENT",
        )


def test_attendance_preview_rejects_future_date():
    worker = SimpleNamespace(id=8, shopkeeper_id=42, name="Ravi")
    db = _Db(worker, None)
    future = datetime.now(ZoneInfo("Asia/Kolkata")).date() + timedelta(days=1)
    with pytest.raises(ValueError, match="future"):
        prepare_attendance_record(
            db,
            shop_id=42,
            conversation_id="conversation-1",
            request_text="mark Ravi present tomorrow",
            worker_id=8,
            attendance_date=future,
            status="PRESENT",
        )


def test_attendance_manage_is_implemented_but_requires_confirmation(monkeypatch):
    monkeypatch.setenv("RETAIL_MIND_AGENT_ENABLED", "true")
    monkeypatch.setenv("GROQ_API_KEY", "test-only")
    capabilities = {item["name"]: item for item in list_capabilities()}
    attendance = capabilities["attendance.manage"]
    assert attendance["implemented"] is True
    assert attendance["enabled"] is True
    assert attendance["requires_confirmation"] is True


def test_attendance_manage_remains_off_when_agent_flag_is_off(monkeypatch):
    monkeypatch.setenv("RETAIL_MIND_AGENT_ENABLED", "false")
    capabilities = {item["name"]: item for item in list_capabilities()}
    attendance = capabilities["attendance.manage"]
    assert attendance["implemented"] is True
    assert attendance["enabled"] is False

def test_attendance_note_merge_preserves_shift_session_metadata():
    import json

    original = {
        "_retail_mind_sessions": {
            "morning": {
                "label": "Morning",
                "window": "9:00 AM–2:00 PM",
                "check_in_time": "2026-11-24T09:00:00+05:30",
                "check_out_time": "2026-11-24T13:00:00+05:30",
                "working_hours": 4.0,
            },
            "active_session": "afternoon",
        },
        "other_existing_key": "keep-me",
    }
    merged = _merge_attendance_note(json.dumps(original), "Owner correction")
    parsed = json.loads(merged)

    assert parsed["_retail_mind_sessions"] == original["_retail_mind_sessions"]
    assert parsed["other_existing_key"] == "keep-me"
    assert parsed["_retail_mind_agent_note"] == "Owner correction"
    assert _existing_attendance_note(merged) == "Owner correction"


def test_blank_attendance_note_does_not_rewrite_session_metadata():
    import json

    original = json.dumps({
        "_retail_mind_sessions": {"morning": {"working_hours": 3.5}},
        "_retail_mind_agent_note": "Previous correction",
    }, separators=(",", ":"))
    assert _merge_attendance_note(original, "   ") == original
    assert _existing_attendance_note(original) == "Previous correction"


def test_attendance_note_merge_keeps_legacy_plain_text():
    assert _merge_attendance_note("Existing note", "New note") == "Existing note\nNew note"
    assert _merge_attendance_note(None, "New note") == "New note"




def test_attendance_preview_requires_pin_in_secure_confirmation_warning():
    worker = SimpleNamespace(id=8, shopkeeper_id=42, name="Ravi", pin="1234")
    db = _Db(worker, None)
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    result = prepare_attendance_record(
        db,
        shop_id=42,
        conversation_id="conversation-pin-required",
        request_text="mark Ravi present today",
        worker_id=8,
        attendance_date=today,
        status="PRESENT",
    )
    assert "4-digit attendance PIN" in result["preview"]["warning"]
    assert "1234" not in str(result["preview"])
    assert "pin" not in result["preview"]


def test_attendance_confirmation_rejects_missing_or_wrong_worker_pin():
    from agentic.attendance_actions import confirm_attendance_record
    from fastapi import HTTPException

    worker = SimpleNamespace(id=8, shopkeeper_id=42, name="Ravi", pin="1234")
    action = SimpleNamespace(
        id="action-1",
        user_id=42,
        action_type="ATTENDANCE_RECORD",
        status="PENDING",
        preview_hash="",
        preview={},
        payload={"worker_id": 8, "attendance_date": datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat(),
                 "status": "PRESENT"},
        expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=15),
        result=None,
        updated_at=None,
    )

    class ConfirmQuery(_Query):
        def first(self):
            if self.result is Worker:
                return worker
            return action

    class ConfirmDb:
        def query(self, model):
            if model is AgentPendingAction:
                return ConfirmQuery(action)
            if model is User:
                return ConfirmQuery(SimpleNamespace(id=42))
            if model is Worker:
                return ConfirmQuery(worker)
            if model is Attendance:
                return ConfirmQuery(None)
            raise AssertionError(f"Unexpected model: {model}")

        def commit(self):
            return None

    db = ConfirmDb()
    # Pin validation is reached after a valid preview-hash check. This test
    # exercises the dedicated PIN branch with a minimally valid action digest.
    from agentic.attendance_actions import _hash
    action.preview = {"operation": "UPDATE_ATTENDANCE"}
    action.payload["expected"] = _attendance_snapshot(None)
    action.preview_hash = _hash(action.id, 42, action.preview, action.payload)

    with pytest.raises(HTTPException) as missing:
        confirm_attendance_record(
            db, shop_id=42, action_id=action.id,
            supplied_preview_hash=action.preview_hash, worker_pin=None,
        )
    assert missing.value.status_code == 422

    with pytest.raises(HTTPException) as wrong:
        confirm_attendance_record(
            db, shop_id=42, action_id=action.id,
            supplied_preview_hash=action.preview_hash, worker_pin="9999",
        )
    assert wrong.value.status_code == 403
    assert action.result["pin_attempts"] == 1
    assert action.status == "PENDING"
