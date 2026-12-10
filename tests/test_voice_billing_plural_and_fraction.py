"""Regression tests for plural identity, fractional quantities and spoken rate semantics."""
from decimal import Decimal
from types import SimpleNamespace

import pytest

from test_voice_billing_parse_contract import _run_voice_billing_endpoint
from voice_billing_core import quantity_is_grounded, spoken_numbers


def _p(pid, name, unit="pcs", price=10):
    return SimpleNamespace(
        id=pid, product_name=name, sku="", category="", unit=unit,
        unit_price=price, current_stock=100, user_id=7, is_active=True,
    )


CATALOG = [
    _p(1, "Egg", "pcs", 6),
    _p(2, "Tomato", "kg", 30),
    _p(3, "Onion", "kg", 40),
    _p(4, "Good Day Biscuit", "pcs", 20),
    _p(5, "Dettol Soap", "pcs", 45),
    _p(6, "Sugar", "kg", 44),
    _p(7, "Pav Bhaji", "pcs", 80),
]


def _line(name, qty, unit="", price=None, kind="none"):
    return {
        "product_name_en": name,
        "product_name_local": "",
        "quantity": qty,
        "spoken_unit": unit,
        "spoken_price_amount": price,
        "spoken_price_kind": kind if price is not None else "none",
        "confidence": 0.97,
    }


def _one(monkeypatch, transcript, line, catalog=CATALOG, language="en-IN"):
    result, *_ = _run_voice_billing_endpoint(
        monkeypatch,
        [line],
        transcript=transcript,
        language_code=language,
        catalog_products=catalog,
    )
    assert result["items"], result
    return result["items"][0]


@pytest.mark.parametrize(
    "transcript,llm_name,qty,price,expected_id",
    [
        ("2 eggs 6 each", "egg", 2, 6, 1),
        ("2 eggs 6 each", "eggs", 2, 6, 1),
        ("3 tomatoes 30", "tomato", 3, 30, 2),
        ("2 kg onions 40", "onion", 2, 40, 3),
        ("4 good day biscuits 20", "good day biscuit", 4, 20, 4),
        ("2 dettol soaps 45", "dettol soap", 2, 45, 5),
    ],
)
def test_spoken_plural_links_to_the_singular_catalog_product(
    monkeypatch, transcript, llm_name, qty, price, expected_id
):
    item = _one(
        monkeypatch,
        transcript,
        _line(llm_name, qty, "", price, "unit"),
    )
    assert item["product_id"] == expected_id
    assert item["product_identity_status"] == "verified_catalog"


@pytest.mark.parametrize(
    "plural,singular",
    [
        ("cookies", "cookie"),
        ("movies", "movie"),
        ("knives", "knife"),
        ("tomatoes", "tomato"),
        ("businesses", "business"),
        ("series", "series"),
        ("shoes", "shoe"),
    ],
)
def test_plural_fold_handles_regular_irregular_and_invariant_words(plural, singular):
    import inventory as inv

    assert inv._voice_billing_fold_phrase(plural) == singular


def test_phrase_match_is_word_ordered_and_plural_aware():
    import inventory as inv

    assert inv._voice_billing_phrase_in_text("Good Day Biscuit", "4 good day biscuits 20")
    assert inv._voice_billing_phrase_in_text("Egg", "2 eggs 6 each")
    assert not inv._voice_billing_phrase_in_text("Day Good Biscuit", "4 good day biscuits 20")


@pytest.mark.parametrize(
    "transcript,quantity",
    [
        ("half kg sugar", Decimal("0.5")),
        ("one and half kg sugar", Decimal("1.5")),
        ("quarter kg sugar", Decimal("0.25")),
        ("sawa kg sugar", Decimal("1.25")),
    ],
)
def test_fraction_quantity_words_are_removed_from_product_identity_and_grounded(
    transcript, quantity
):
    import inventory as inv

    assert inv._voice_billing_source_line_product_tokens([transcript]) == ("sugar",)
    assert quantity_is_grounded(
        quantity,
        [transcript],
        inv._VOICE_BILLING_NUMBER_WORDS,
        inv._VOICE_BILLING_SCALE_WORDS,
    )


def test_pav_is_not_removed_when_it_is_a_product_name():
    import inventory as inv

    assert inv._voice_billing_source_line_product_tokens(["Pav Bhaji 80"]) == (
        "pav", "bhaji"
    )
    assert inv._voice_billing_source_line_product_tokens(["pav kg sugar 22"]) == (
        "sugar",
    )


def test_spoken_fraction_sawa_is_recognized_as_one_and_quarter():
    assert Decimal("1.25") in spoken_numbers("sawa kg sugar", {}, {})


def test_spoken_unit_price_that_equals_catalog_line_total_requires_confirmation(monkeypatch):
    item = _one(
        monkeypatch,
        "12 eggs 72",
        _line("eggs", 12, "", 72, "unit"),
        catalog=[_p(1, "Egg", "pcs", 6)],
    )
    assert item["product_id"] == 1
    assert item["unit_price"] == 72.0
    assert item["price_needs_confirmation"] is True
    assert item["needs_confirmation"] is True
    assert "per item or the total" in item["price_warning"].lower()


@pytest.mark.parametrize(
    "transcript",
    [
        "12 eggs 72 each",
        "12 eggs 72 చొప్పున",
        "12 eggs 72 ప్రతి ఒక్కటి",
        "12 eggs 72 ഓരോന്നിനും",
        "12 eggs 72 प्रत्येक",
    ],
)
def test_explicit_multilingual_per_unit_cue_avoids_false_total_warning(monkeypatch, transcript):
    item = _one(
        monkeypatch,
        transcript,
        _line("eggs", 12, "", 72, "unit"),
        catalog=[_p(1, "Egg", "pcs", 6)],
    )
    assert item["product_id"] == 1
    assert item["unit_price"] == 72.0
    assert item["price_needs_confirmation"] is False
    assert item["needs_confirmation"] is False


def test_telugu_product_name_containing_rate_prefix_keeps_line_total(monkeypatch):
    line = _line("Pratibha Rice", 2, "kg", 100, "line_total")
    line["product_name_local"] = "ప్రతిభ rice"
    result, *_ = _run_voice_billing_endpoint(
        monkeypatch,
        [line],
        transcript="2 kg ప్రతిభ rice 100",
        language_code="te-IN",
        translated_text="2 kg Pratibha Rice 100",
        catalog_products=[_p(8, "Pratibha Rice", "kg", 50)],
    )

    assert result["items"]
    item = result["items"][0]
    # The Telugu local label is preserved, but its English translation is not
    # sufficient evidence to link stock automatically. The rate-prefix fix is
    # verified independently: the trailing 100 is a line total, not ₹100/kg.
    assert item["product_id"] is None
    assert item["product_identity_status"] == "needs_confirmation"
    assert item["quantity"] == 2.0
    assert item["unit_price"] == 50.0
    assert item["spoken_price_kind"] == "line_total"
    assert item["price_source"] == "spoken_line_total"
    assert item["price_needs_confirmation"] is False


def test_telugu_rate_markers_are_not_product_identity_tokens():
    import inventory as inv

    assert inv._voice_billing_source_line_product_tokens(
        ["12 eggs 72 చొప్పున"]
    ) == ("eggs",)
    assert inv._voice_billing_source_line_product_tokens(
        ["12 eggs 72 ప్రతి ఒక్కటి"]
    ) == ("eggs",)
    assert inv._voice_billing_source_line_product_tokens(
        ["2 kg ప్రతిభ rice 100"]
    ) == ("ప్రతిభ", "rice")


def test_slash_per_kg_cue_prevents_weighted_line_total_reinterpretation(monkeypatch):
    item = _one(
        monkeypatch,
        "2 kg sugar 100/kg",
        _line("Sugar", 2, "kg", 100, "unit"),
        catalog=[_p(6, "Sugar", "kg", 50)],
    )

    assert item["product_id"] == 6
    assert item["spoken_price_kind"] == "unit"
    assert item["unit_price"] == 100.0
    assert item["price_source"] == "spoken_unit"
    assert item["price_needs_confirmation"] is False



def test_rupee_prefixed_slash_per_kg_cue_prevents_weighted_line_total_reinterpretation(monkeypatch):
    item = _one(
        monkeypatch,
        "2 kg sugar ₹50/kg",
        _line("Sugar", 2, "kg", 50, "unit"),
        catalog=[_p(6, "Sugar", "kg", 25)],
    )

    assert item["product_id"] == 6
    assert item["spoken_price_kind"] == "unit"
    assert item["unit_price"] == 50.0
    assert item["price_source"] == "spoken_unit"
    assert item["price_needs_confirmation"] is False
