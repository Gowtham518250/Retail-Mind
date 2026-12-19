import os

os.environ.setdefault("SECRET_KEY", "retail-mind-agent-ci-only-not-for-production")

import pytest

from agentic.tools import (
    _extract_bill_customer_name,
    _strip_customer_identity_from_bill_text,
)


@pytest.mark.parametrize(
    "spoken, expected",
    [
        ("create an invoice for Ramesh 2 kg rice at 60", "Ramesh"),
        ("create invoice for Ramesh Kumar, 2 kg sugar 45 rupees", "Ramesh Kumar"),
        ("make a bill for Suresh with 5 kg atta", "Suresh"),
        ("bill to Priya phone 9876543210 for 3 soap", "Priya"),
        ("invoice for Mr. Anil Sharma 1 litre oil 150", "Anil Sharma"),
        ("Ramesh ka bill banao 2 kg chawal 60 rupees", "Ramesh"),
        ("Sunita ke liye bill 3 kg dal at 120", "Sunita"),
        ("bill banao Mahesh ke liye 2 kg sugar", "Mahesh"),
    ],
)
def test_customer_name_is_found_in_natural_speech(spoken, expected):
    assert _extract_bill_customer_name(spoken) == expected


@pytest.mark.parametrize(
    "spoken",
    [
        "create invoice for rice 2 kg at 60",
        "bill for 5 kg rice and 2 kg sugar",
        "Create a bill for rice, quantity 1, price 200",
        "customer wants 2 kg rice",
    ],
)
def test_product_phrases_are_not_taken_as_customer_names(spoken):
    assert _extract_bill_customer_name(spoken) is None


def test_spoken_name_is_removed_from_item_text():
    text = "create an invoice for Ramesh 2 kg rice at 60"
    assert _strip_customer_identity_from_bill_text(text, "Ramesh") == "2 kg rice at 60"
    hinglish = "Ramesh ka bill banao 2 kg chawal 60"
    assert _strip_customer_identity_from_bill_text(hinglish, "Ramesh") == "2 kg chawal 60"