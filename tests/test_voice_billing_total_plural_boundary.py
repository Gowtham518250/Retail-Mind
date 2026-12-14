"""Spoken totals, plural names and unpunctuated multi-item bills."""
from types import SimpleNamespace

import pytest

from test_voice_billing_parse_contract import _run_voice_billing_endpoint


def _product(product_id, name, unit, price):
    return SimpleNamespace(
        id=product_id, product_name=name, sku="", category="", unit=unit,
        unit_price=price, current_stock=100, user_id=7, is_active=True,
    )


CATALOG = [_product(1, "Rice", "kg", 50), _product(2, "Soap", "pcs", 30), _product(3, "Milk", "l", 60)]


def _line(name, quantity, unit="", amount=None, kind="none"):
    return {
        "product_name_en": name, "product_name_local": name.lower(), "quantity": quantity,
        "spoken_unit": unit, "spoken_price_amount": amount, "spoken_price_kind": kind,
        "confidence": 0.95,
    }


def _bill(monkeypatch, transcript, lines):
    result, *_ = _run_voice_billing_endpoint(
        monkeypatch, lines, transcript=transcript, language_code="en-IN", catalog_products=CATALOG,
    )
    return [(i["product_id"], i["quantity"], i["unit_price"]) for i in result["items"]]


@pytest.mark.parametrize("transcript,quantity,amount", [
    ("2 soap total 60", 2, 60),
    ("3 soap for all 90", 3, 90),
    ("3 soaps altogether 90", 3, 90),
    ("3 soap total 90 rupees", 3, 90),
])
def test_spoken_total_is_not_charged_per_item(monkeypatch, transcript, quantity, amount):
    lines = [_line("Soap", quantity, "", amount, "line_total")]
    assert _bill(monkeypatch, transcript, lines) == [(2, float(quantity), 30.0)]


def test_plural_speech_matches_singular_extraction(monkeypatch):
    assert _bill(monkeypatch, "add two soaps please", [_line("Soap", 2)]) == [(2, 2.0, 30.0)]


def test_unpunctuated_multi_item_bill_keeps_every_line(monkeypatch):
    lines = [_line("Rice", 2, "kg"), _line("Soap", 3), _line("Milk", 1, "l")]
    assert _bill(monkeypatch, "2 kg rice 3 soap 1 litre milk", lines) == [
        (1, 2.0, 50.0), (2, 3.0, 30.0), (3, 1.0, 60.0),
    ]


def test_large_unmarked_number_is_not_assumed_to_be_a_quantity(monkeypatch):
    lines = [_line("Rice", 2, "kg"), _line("Soap", 50)]
    assert _bill(monkeypatch, "2 kg rice 50 soap", lines) == []
