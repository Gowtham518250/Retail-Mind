import os

os.environ.setdefault("SECRET_KEY", "retail-mind-agent-ci-only-not-for-production")

import os

os.environ.setdefault("SECRET_KEY", "retail-mind-agent-ci-only-not-for-production")

from agentic.tools import (
    _extract_bill_customer_name,
    _is_bill_follow_up_message,
    _recent_bill_source_transcript,
    _strip_customer_identity_from_bill_text,
)

MSG = (
    "Create a invoice with customer name Gowtham phone number 8125436350 "
    "amount 10000 and products Mangoes with 10 quantity each price with 1000"
)


def test_customer_name_without_is_separator():
    assert _extract_bill_customer_name(MSG) == "Gowtham"


def test_customer_wants_is_not_a_name():
    assert _extract_bill_customer_name("customer wants 2 kg rice") is None


def test_identity_is_stripped_from_parser_text():
    text = _strip_customer_identity_from_bill_text(MSG, "Gowtham")
    assert "Gowtham" not in text and "8125436350" not in text
    assert "phone" not in text.lower()
    assert "Mangoes" in text and "1000" in text


def test_bare_phone_reply_is_follow_up_and_not_appended():
    assert _is_bill_follow_up_message("8125436350")
    ctx = {"recent_user_messages": [MSG, "8125436350"], "continuation_intent": "bill"}
    result = _recent_bill_source_transcript(ctx, "8125436350")
    assert "Latest owner instruction" not in result
    assert "Mangoes" in result
