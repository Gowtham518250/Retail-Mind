"""Regression tests for safe bill/Khata clarification continuation."""
import os
from datetime import datetime, timedelta

os.environ.setdefault("SECRET_KEY", "retail-mind-agent-ci-only-not-for-production")

from agentic.graph import _forced_action_tool, _continuation_interrupted
from agentic.service import _detect_continuation_intent, _turn_pending_intent


def _state(text, continuation=None, prior=None):
    return {
        "tool_rounds": 0,
        "context": {
            "user_text": text,
            "recent_user_messages": prior or [],
            "allow_actions": True,
            "continuation_intent": continuation,
        },
    }


def _row(role, intent=None, age_minutes=1):
    return {
        "role": role,
        "content": "x",
        "created_at": datetime.utcnow() - timedelta(minutes=age_minutes),
        "pending_intent": intent,
    }


def _clarification(tool, message="Which price should I use?"):
    return [{"name": tool, "result": {
        "success": False,
        "needs_clarification": True,
        "message": message,
    }}]


def test_bill_and_khata_short_replies_continue_the_matching_tool():
    assert _forced_action_tool(_state("50 rupees per kg", "bill")) == "prepare_bill_from_current_message"
    assert _forced_action_tool(_state("Ravi 500", "khata")) == "prepare_khata_ledger_movement"


def test_read_query_clears_old_pending_intent():
    for message in (
        "show today's sales",
        "Can you show today's sales?",
        "Please tell me today's sales",
    ):
        assert _forced_action_tool(_state(message, "bill")) is None
        assert _turn_pending_intent(message, "bill", True, [], []) is None


def test_english_and_indic_cancellation_breaks_continuation():
    for message in ("cancel this", "stop", "never mind", "please cancel this", "రద్దు చేయండి", "यह रद्द करो", "வேண்டாம்"):
        assert _continuation_interrupted(message)
        assert _forced_action_tool(_state(message, "bill")) is None


def test_new_stock_or_attendance_operation_breaks_bill_continuation():
    assert _continuation_interrupted("add 10 kg to stock")
    assert _forced_action_tool(_state("add 10 kg to stock", "bill")) is None
    assert _continuation_interrupted("mark Ravi absent")
    assert _forced_action_tool(_state("mark Ravi absent", "khata")) is None
    assert _continuation_interrupted("రవి హాజరు పెట్టు")
    assert _forced_action_tool(_state("రవి హాజరు పెట్టు", "bill")) is None

def test_product_price_edit_interrupts_pending_bill_or_khata():
    for message in (
        "update rice price to 100",
        "set the product rate to 80",
        "update rice ధర 100",
    ):
        assert _continuation_interrupted(message)
        assert _forced_action_tool(_state(message, "bill")) is None
        assert _forced_action_tool(_state(message, "khata")) is None

def test_new_bill_with_explicit_price_is_not_mistaken_for_product_master_edit():
    message = "Create a bill for rice, quantity 1, price ₹200"
    assert not _continuation_interrupted(message)
    assert _forced_action_tool(_state(message, "khata")) == "prepare_bill_from_current_message"


def test_new_bill_or_khata_request_replaces_opposite_pending_intent():
    assert _forced_action_tool(_state("create a bill for rice", "khata")) == "prepare_bill_from_current_message"
    assert _forced_action_tool(_state("add ₹500 to Khata for Ravi", "bill")) == "prepare_khata_ledger_movement"



def test_continuation_requires_latest_recent_assistant_marker():
    assert _detect_continuation_intent(
        [_row("user"), _row("assistant", "bill")], True
    ) == "bill"
    assert _detect_continuation_intent(
        [_row("assistant", "bill"), _row("user"), _row("assistant")], True
    ) is None
    assert _detect_continuation_intent(
        [_row("assistant", "khata"), _row("user")], True
    ) is None


def test_continuation_expires_and_respects_action_gate():
    assert _detect_continuation_intent([_row("assistant", "khata", age_minutes=45)], True) is None
    assert _detect_continuation_intent([_row("assistant", "khata")], False) is None


def test_only_explicit_tool_clarification_creates_pending_marker():
    assert _turn_pending_intent(
        "create a bill for rice", None, True, [],
        _clarification("prepare_bill_from_current_message"),
    ) == "bill"
    assert _turn_pending_intent(
        "add 500 to Khata", None, True, [],
        _clarification("prepare_khata_ledger_movement"),
    ) == "khata"


def test_tool_errors_and_missing_tool_results_do_not_create_pending_marker():
    failed = [{"name": "prepare_bill_from_current_message", "result": {
        "success": False, "error_code": "TOOL_EXECUTION_FAILED",
        "message": "Temporary failure",
    }}]
    assert _turn_pending_intent("create bill for rice", None, True, [], failed) is None
    assert _turn_pending_intent("create bill for rice", None, True, [], []) is None
    assert _turn_pending_intent(
        "500", "bill", True, [],
        [{"name": "prepare_bill_from_current_message", "result": {
            "success": False, "error_code": "TOOL_COMMIT_FAILED",
        }}],
    ) is None


def test_preview_creation_clears_pending_marker():
    outputs = [{"name": "prepare_bill_from_current_message", "result": {
        "success": True, "action_id": "a", "preview_hash": "h",
        "preview": {}, "status": "PENDING",
    }}]
    assert _turn_pending_intent("500", "bill", True, [{"action_id": "a"}], outputs) is None



def test_new_financial_clarification_replaces_previous_pending_intent():
    assert _turn_pending_intent(
        "create a bill for rice", "khata", True, [],
        _clarification("prepare_bill_from_current_message"),
    ) == "bill"
