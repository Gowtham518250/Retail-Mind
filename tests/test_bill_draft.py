import os

os.environ.setdefault("SECRET_KEY", "retail-mind-agent-ci-only-not-for-production")

from agentic.tools import _bill_draft


def test_draft_lists_missing_price_and_keeps_known_facts():
    parsed = {"items": [{"product_name": "Mangoes", "quantity": 10, "unit_price": 0, "price_missing": True}]}
    draft = _bill_draft(parsed, "Gowtham", "8125436350")
    assert draft["customer_name"] == "Gowtham"
    assert draft["customer_phone"] == "8125436350"
    assert draft["missing_fields"] == ["unit_price"]
    row = draft["items"][0]
    assert row["product_name"] == "Mangoes" and row["quantity"] == 10
    assert row["unit_price"] is None and row["missing"] == ["unit_price"]


def test_empty_parse_gives_one_blank_editable_row():
    draft = _bill_draft({"items": []}, None, None)
    assert len(draft["items"]) == 1
    assert set(draft["missing_fields"]) == {"product_name", "quantity", "unit_price"}


def test_ungrounded_quantity_is_flagged_not_trusted():
    parsed = {"items": [{"product_name": "Rice", "quantity": 60, "unit_price": 50, "quantity_grounded": False}]}
    assert _bill_draft(parsed, None, None)["items"][0]["missing"] == ["quantity"]


def test_force_missing_customer_name():
    parsed = {"items": [{"product_name": "Rice", "quantity": 1, "unit_price": 50}]}
    assert _bill_draft(parsed, None, "8125436350", force_missing=["customer_name"])["missing_fields"] == ["customer_name"]
