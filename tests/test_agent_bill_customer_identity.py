"""Regression coverage for customer identity in AI-prepared invoice previews."""
import asyncio
import os
from types import SimpleNamespace

os.environ.setdefault("SECRET_KEY", "retail-mind-agent-ci-only-not-for-production")

import inventory as inventory_module
from agentic import tools as agent_tools
from agentic.graph import _format_pending_action_answer
from models import Customer


class _Query:
    def __init__(self, result=None):
        self.result = result

    def filter(self, *_args, **_kwargs):
        return self

    def limit(self, *_args, **_kwargs):
        return self

    def all(self):
        return [self.result] if self.result is not None else []

    def first(self):
        return self.result


class _DB:
    def __init__(self, customer=None):
        self.customer = customer
        self.added = []

    def query(self, model):
        if model is Customer:
            return _Query(self.customer)
        return _Query(None)

    def add(self, value):
        self.added.append(value)

    def flush(self):
        return None


def _mock_parser(monkeypatch, captured):
    async def fake_parse(request, *, user_id, db):
        captured["transcript"] = request.transcript
        return {
            "success": True,
            "needs_clarification": False,
            "items": [
                {
                    "product_name": "Ghee",
                    "quantity": 5,
                    "quantity_grounded": True,
                    "unit_grounded": True,
                    "unit_price": 1000,
                    "needs_confirmation": False,
                    "price_missing": False,
                    "price_needs_confirmation": False,
                }
            ],
        }

    monkeypatch.setattr(inventory_module, "parse_voice_billing", fake_parse)


def test_formatted_indian_mobile_and_customer_name_are_extracted():
    text = (
        "Create an invoice for Ganesh "
        "(phone +91 93475 88819) for Ghee, 5 kg at ₹1,000 per kg."
    )
    assert agent_tools._extract_indian_mobile(text) == "9347588819"
    assert agent_tools._extract_bill_customer_name(text) == "Ganesh"


def test_bill_preview_preserves_explicit_customer_name_and_phone(monkeypatch):
    captured = {}
    _mock_parser(monkeypatch, captured)
    db = _DB()

    result = asyncio.run(
        agent_tools._prepare_bill(
            db,
            {
                "shop_id": 1,
                "conversation_id": "a4b47f00-94a6-40e6-8540-72c5db03f501",
                "user_text": (
                    "Create an invoice for Ganesh "
                    "(phone +91 93475 88819) for Ghee, 5 kg at ₹1,000 per kg."
                ),
                "language_code": "en",
                "recent_user_messages": [],
            },
        )
    )

    assert result["success"] is True
    assert result["preview"]["customer_name"] == "Ganesh"
    assert result["preview"]["customer_phone"] == "9347588819"
    assert result["preview"]["items"][0]["product_name"] == "Ghee"
    assert result["preview"]["total_amount"] == 5000.0
    assert captured["transcript"].startswith("Ghee")
    assert "Ganesh" not in captured["transcript"]
    assert "9347588819" not in captured["transcript"]
    assert "phone" not in captured["transcript"].lower()
    action = db.added[0]
    assert action.payload["customer_name"] == "Ganesh"
    assert action.payload["customer_phone"] == "9347588819"


def test_phone_name_conflict_requires_clarification_before_preview(monkeypatch):
    captured = {}
    _mock_parser(monkeypatch, captured)
    saved_customer = SimpleNamespace(customer_name="Ramesh Kumar")
    db = _DB(customer=saved_customer)

    result = asyncio.run(
        agent_tools._prepare_bill(
            db,
            {
                "shop_id": 1,
                "conversation_id": "a4b47f00-94a6-40e6-8540-72c5db03f501",
                "user_text": (
                    "Create an invoice for Ganesh "
                    "(phone +91 93475 88819) for Ghee, 5 kg at ₹1,000 per kg."
                ),
                "language_code": "en",
                "recent_user_messages": [],
            },
        )
    )

    assert result["success"] is False
    assert result["needs_clarification"] is True
    assert "Ramesh Kumar" in result["message"]
    assert "Ganesh" in result["message"]
    assert not db.added


def test_bill_preview_answer_echoes_customer_name_and_phone():
    answer = _format_pending_action_answer(
        {
            "status": "PENDING",
            "preview": {
                "operation": "CREATE_INVOICE",
                "invoice_number": "AIM-20261127-TEST",
                "customer_name": "Ganesh",
                "customer_phone": "9347588819",
                "total_amount": 5000,
                "items": [
                    {
                        "product_name": "Ghee",
                        "quantity": 5,
                        "unit_price": 1000,
                        "line_total": 5000,
                    }
                ],
            },
        },
        "en",
    )

    assert "Bill preview is ready for Ganesh." in answer
    assert "Customer phone: 9347588819" in answer

def test_new_unrelated_bill_does_not_inherit_previous_customer_identity(monkeypatch):
    captured = {}
    _mock_parser(monkeypatch, captured)
    db = _DB()

    result = asyncio.run(
        agent_tools._prepare_bill(
            db,
            {
                "shop_id": 1,
                "conversation_id": "a4b47f00-94a6-40e6-8540-72c5db03f501",
                "user_text": "Create a new bill for rice, 2 kg at ₹80 per kg.",
                "language_code": "en",
                "recent_user_messages": [
                    "Create an invoice for Ganesh (phone +91 93475 88819) for Ghee, 5 kg at ₹1,000 per kg."
                ],
            },
        )
    )

    assert result["success"] is True
    assert result["preview"]["customer_name"] == "Cash Customer"
    assert result["preview"]["customer_phone"] is None


def test_agent_bill_preview_blocks_unverified_product_translation(monkeypatch):
    captured = {}

    async def fake_parse(request, *, user_id, db):
        return {
            "success": True,
            "needs_clarification": False,
            "items": [
                {
                    "product_name": "Brinjal",
                    "product_name_en": "Brinjal",
                    "product_name_local": "బెండకాయలు",
                    "display_name": "బెండకాయలు",
                    "name_needs_confirmation": True,
                    "name_warning": "ఉత్పత్తి పేరును నిర్ధారించండి.",
                    "quantity": 2,
                    "quantity_grounded": True,
                    "unit_grounded": True,
                    "unit_price": 30,
                    "price_missing": False,
                    "price_needs_confirmation": False,
                    "needs_confirmation": False,
                }
            ],
        }

    monkeypatch.setattr(inventory_module, "parse_voice_billing", fake_parse)
    db = _DB()

    result = asyncio.run(
        agent_tools._prepare_bill(
            db,
            {
                "shop_id": 1,
                "conversation_id": "f20e9e6f-61f5-4fc2-9c22-1d0f4b4aa8d1",
                "user_text": "2 kg ബെണ്ടകായలు 60",
                "language_code": "te",
                "recent_user_messages": [],
            },
        )
    )

    assert result["success"] is False
    assert result["needs_clarification"] is True
    assert result["message"] == "ఉత్పత్తి పేరును నిర్ధారించండి."
    assert not db.added


def test_agent_bill_preview_honors_general_item_needs_confirmation(monkeypatch):
    async def fake_parse(request, *, user_id, db):
        return {
            "success": True,
            "needs_clarification": False,
            "items": [
                {
                    "product_name": "Ghee",
                    "quantity": 5,
                    "quantity_grounded": True,
                    "unit_grounded": True,
                    "unit_price": 100,
                    "price_missing": False,
                    "price_needs_confirmation": False,
                    "name_needs_confirmation": False,
                    "needs_confirmation": True,
                }
            ],
        }

    monkeypatch.setattr(inventory_module, "parse_voice_billing", fake_parse)
    db = _DB()

    result = asyncio.run(
        agent_tools._prepare_bill(
            db,
            {
                "shop_id": 1,
                "conversation_id": "0ae4083e-c4f0-40c5-930c-fd5c755a2a64",
                "user_text": "Create a bill for Ghee, 5 kg at ₹100 per kg.",
                "language_code": "en",
                "recent_user_messages": [],
            },
        )
    )

    assert result["success"] is False
    assert result["needs_clarification"] is True
    assert not db.added




def test_customer_name_with_borrow_amount_is_extracted_and_removed_from_items():
    user_text = "Create invoice with customer name Gowtham and borrow 10000"

    assert agent_tools._extract_bill_customer_name(user_text) == "Gowtham"
    parser_text = agent_tools._strip_customer_identity_from_bill_text(user_text, "Gowtham")
    parser_text = agent_tools._strip_receivable_amounts_from_bill_text(parser_text)
    assert parser_text == ""


def test_barow_and_borrow_amounts_are_not_read_as_invoice_line_prices():
    assert agent_tools._strip_receivable_amounts_from_bill_text("barrow 10000") == ""
    assert agent_tools._strip_receivable_amounts_from_bill_text("borrow 10000") == ""


def test_customer_name_prefills_and_saved_phone_is_matched_for_borrow_context(monkeypatch):
    captured = {}

    async def no_item_parse(request, *, user_id, db):
        captured["transcript"] = request.transcript
        return {
            "success": False,
            "needs_clarification": True,
            "items": [],
            "clarification_question": "Please provide the product, quantity and price.",
        }

    monkeypatch.setattr(inventory_module, "parse_voice_billing", no_item_parse)
    saved_customer = SimpleNamespace(
        customer_name="Gowtham",
        phone="9347588819",
        is_active=True,
    )
    result = asyncio.run(
        agent_tools._prepare_bill(
            _DB(customer=saved_customer),
            {
                "shop_id": 1,
                "conversation_id": "f20e9e6f-61f5-4fc2-9c22-1d0f4b4aa8d1",
                "user_text": "Create invoice with customer name Gowtham and barrow 10000",
                "language_code": "en",
                "recent_user_messages": [],
            },
        )
    )

    assert captured["transcript"] == ""
    assert result["success"] is False
    draft = result["bill_draft"]
    assert draft["customer_name"] == "Gowtham"
    assert draft["customer_phone"] == "9347588819"
    assert "customer_name" not in draft["missing_fields"]
    assert "customer_phone" not in draft["missing_fields"]
    assert set(draft["required_fields"]) >= {"customer_name", "customer_phone"}
