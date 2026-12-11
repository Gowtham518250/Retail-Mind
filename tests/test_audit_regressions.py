"""Regression tests for the Dec-2026 audit: fractions, bill-intent routing, fast-path hazards."""
from decimal import Decimal
from types import SimpleNamespace as P

import pytest

from voice_billing_core import normalize_digit_fractions, quantity_is_grounded, spoken_numbers

NUMBER_WORDS = {"one": 1, "two": 2, "five": 5, "twenty": 20, "hundred": 100}
SCALE_WORDS = {"hundred": 100, "thousand": 1000}


@pytest.mark.parametrize(
    "text,expected",
    [
        ("rice 1/2 kg", "rice 0.5 kg"),
        ("sugar 3/4 kg", "sugar 0.75 kg"),
        ("1 1/2 kg dal", "1.5 kg dal"),
        ("½ kg salt", " 0.5  kg salt"),
        ("1½ kg salt", " 1.5  kg salt"),
        ("date 12/5/2026", "date 12/5/2026"),  # not a quantity fraction
        ("ratio 5/3", "ratio 5/3"),  # improper fraction left alone
    ],
)
def test_normalize_digit_fractions(text, expected):
    assert normalize_digit_fractions(text) == expected


def test_written_fraction_is_a_grounded_quantity():
    assert Decimal("0.5") in spoken_numbers("1/2 kg rice", NUMBER_WORDS, SCALE_WORDS)
    assert quantity_is_grounded(Decimal("0.5"), ["1/2 kg rice"], NUMBER_WORDS, SCALE_WORDS)
    assert quantity_is_grounded(Decimal("0.5"), ["½ kg rice"], NUMBER_WORDS, SCALE_WORDS)


def test_hundred_tens_ones_is_grounded():
    heard = spoken_numbers("two hundred twenty five grams", {**NUMBER_WORDS, "five": 5}, SCALE_WORDS)
    assert Decimal("225") in heard


def test_normalizer_does_not_split_fraction_into_two_numbers():
    import inventory

    assert inventory._voice_billing_normalize("rice 1/2 kg").split() == ["rice", "0.5", "kg"]


# ---- agent bill-intent routing -------------------------------------------------------------
def _forced(message, recent=()):
    from agentic.graph import _forced_action_tool
    from agentic.tools import TOOL_DEFINITIONS

    return _forced_action_tool({
        "tool_rounds": 0,
        "tool_definitions": TOOL_DEFINITIONS,
        "context": {"allow_actions": True, "user_text": message, "recent_user_messages": list(recent)},
    })


@pytest.mark.parametrize(
    "message",
    [
        "print bill 12",
        "delete invoice 45",
        "cancel bill 33",
        "send bill 120 to customer on whatsapp",
        "refund invoice 33",
        "I got a supplier bill of 5000 for rice",
        "reprint bill number 8",
    ],
)
def test_existing_document_requests_do_not_force_bill_creation(message):
    assert _forced(message) is None


@pytest.mark.parametrize("message", ["ok thanks", "yes", "okay", "yes show me stock levels", "ok, what is my sales today?"])
def test_acknowledgements_after_bill_talk_do_not_force_bill_creation(message):
    assert _forced(message, ["create a bill for 2 rice"]) is None


@pytest.mark.parametrize(
    "message",
    ["create bill for 2 kg rice 100", "make a bill: 3 soap 30", "generate invoice for Ravi 2 rice 50"],
)
def test_real_create_requests_still_force_bill_preview(message):
    assert _forced(message) == "prepare_bill_from_current_message"


def test_price_follow_up_still_forces_bill_preview():
    assert _forced("ok use ₹10", ["create a bill for 2 rice"]) == "prepare_bill_from_current_message"


# ---- fast path hazards (latent: the fast path is currently bypassed in inventory.py) ---------
def _fast(text):
    import inventory
    from voice_billing_fastpath import try_fast_parse

    products = [
        P(id=1, product_name="Five Star", sku="FS", unit="pcs"),
        P(id=2, product_name="Rice", sku="RICE", unit="kg"),
        P(id=3, product_name="Seven Up", sku="7UP", unit="bottle"),
    ]
    return try_fast_parse(
        text, products,
        normalize=inventory._voice_billing_normalize,
        expand_tokens=inventory._voice_billing_expanded_tokens,
    )


def test_fast_path_product_names_containing_number_words_keep_quantity_one():
    result = _fast("give me five star")
    assert result and result["items"][0]["quantity"] == "1"
    result = _fast("seven up")
    assert result and result["items"][0]["quantity"] == "1"


@pytest.mark.parametrize("text", ["-2 kg rice", "2 kg rice 50%", "1/2 kg rice"])
def test_fast_path_bails_on_characters_it_cannot_represent(text):
    assert _fast(text) is None
