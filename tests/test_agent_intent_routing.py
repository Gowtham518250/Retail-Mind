from agentic.graph import _forced_action_tool, available_tool_definitions

def _state(message: str) -> dict:
    return {
        "tool_rounds": 0,
        "tool_definitions": available_tool_definitions(True),
        "context": {"user_text": message, "allow_actions": True,
                    "recent_user_messages": [], "continuation_intent": None},
    }

def test_invoice_create_question_in_telugu_precedes_due_balance_language():
    message = ("గణేష్ అనే కస్టమర్ నాకు 10,000 బాకీ ఉన్నాడు, "
               "తన phone number 9347588819, ఇన్వాయిస్ ఏమైనా క్రియేట్ చేస్తున్నా?")
    assert _forced_action_tool(_state(message)) == "prepare_bill_from_current_message"

def test_invoice_creation_intent_is_not_reclassified_as_khata_credit():
    assert _forced_action_tool(_state(
        "Ganesh owes ₹10,000. Phone 9347588819. Can you create an invoice?"
    )) == "prepare_bill_from_current_message"

def test_invoice_tutorial_question_does_not_force_a_write():
    assert _forced_action_tool(_state("How do I create an invoice?")) is None

def test_explicit_khata_credit_still_routes_to_khata():
    assert _forced_action_tool(_state("Add ₹5000 to Ganesh Khata")) == "prepare_khata_ledger_movement"

def test_worker_creation_request_routes_to_owner_confirmed_preview():
    assert _forced_action_tool(_state(
        "Create a worker with name gangadhar with salary 25000"
    )) == "prepare_create_worker"

def test_worker_creation_tutorial_does_not_force_a_write():
    assert _forced_action_tool(_state("How do I create a worker?")) is None
