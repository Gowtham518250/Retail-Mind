import os

os.environ.setdefault("SECRET_KEY", "retail-mind-agent-ci-only-not-for-production")

from agentic.tools import (
    _bill_draft,
    _extract_bill_customer_name,
    _strip_customer_identity_from_bill_text,
    _strip_receivable_amounts_from_bill_text,
)


def test_draft_lists_missing_price_and_keeps_known_facts():
    parsed = {"items": [{"product_name": "Mangoes", "quantity": 10, "unit_price": 0, "price_missing": True}]}
    draft = _bill_draft(parsed, "Gowtham", "8125436350")
    assert draft["customer_name"] == "Gowtham"
    assert draft["customer_phone"] == "8125436350"
    assert draft["missing_fields"] == ["unit_price"]
    row = draft["items"][0]
    assert row["product_name"] == "Mangoes" and row["quantity"] == 10
    assert row["unit_price"] is None and row["missing"] == ["unit_price"]


def test_empty_parse_requires_customer_identity_and_one_blank_editable_row():
    draft = _bill_draft({"items": []}, None, None)
    assert len(draft["items"]) == 1
    assert set(draft["missing_fields"]) == {
        "customer_name", "customer_phone", "product_name", "quantity", "unit_price"
    }
    assert set(draft["required_fields"]) == {
        "customer_name", "customer_phone", "product_name", "quantity", "unit_price"
    }


def test_ungrounded_quantity_is_flagged_not_trusted():
    parsed = {"items": [{"product_name": "Rice", "quantity": 60, "unit_price": 50, "quantity_grounded": False}]}
    assert _bill_draft(parsed, None, None)["items"][0]["missing"] == ["quantity"]


def test_force_missing_customer_name():
    parsed = {"items": [{"product_name": "Rice", "quantity": 1, "unit_price": 50}]}
    draft = _bill_draft(parsed, None, "8125436350", force_missing=["customer_name"])
    assert "customer_name" in draft["missing_fields"]


def test_extract_telugu_customer_name_from_spoken_bill_request():
    transcript = "గణేష్ అనే కస్టమర్ నాకు పదివేలు బాకీ ఉన్నాడు. ఇన్వాయిస్ క్రియేట్ చెయ్."
    assert _extract_bill_customer_name(transcript) == "గణేష్"
    stripped = _strip_customer_identity_from_bill_text(transcript, "గణేష్")
    assert "గణేష్ అనే కస్టమర్" not in stripped



def test_receivable_amount_is_not_treated_as_a_bill_line_price():
    spoken = (
        "గణేష్ అనే కస్టమర్ నాకు 10,000 బాకీ ఉన్నాడు. "
        "Milk 2 kg at ₹50. Create an invoice."
    )
    cleaned = _strip_receivable_amounts_from_bill_text(spoken)
    assert "10,000" not in cleaned
    assert "బాకీ" not in cleaned
    assert "Milk 2 kg at ₹50" in cleaned


def test_receivable_amount_in_english_is_removed_but_product_price_is_kept():
    spoken = "Ganesh owes ₹10,000. Bill 2 kg rice at ₹50 per kg."
    cleaned = _strip_receivable_amounts_from_bill_text(spoken)
    assert "10,000" not in cleaned
    assert "₹50" in cleaned
