"""Endpoint-level regression tests for ambiguity, unit conversion and quantity grounding."""
import pytest
from decimal import Decimal
from types import SimpleNamespace

from test_voice_billing_parse_contract import _run_voice_billing_endpoint
from voice_billing_core import (
    canonical_unit,
    convert_quantity,
    quantity_is_grounded,
    repair_spoken_unit,
    spoken_unit_is_grounded,
    size_tokens,
)
from inventory import _VOICE_BILLING_NUMBER_WORDS, _VOICE_BILLING_SCALE_WORDS


def _p(pid, name, unit="pcs", price=40, stock=50):
    return SimpleNamespace(id=pid, product_name=name, sku="", category="", unit=unit,
                           unit_price=price, current_stock=stock, user_id=7, is_active=True)


def _item(name, qty, unit="", pid=None, **extra):
    base = {"product_id": pid, "product_name_en": name, "product_name_local": "", "quantity": qty,
            "spoken_unit": unit, "spoken_price_kind": "none", "confidence": 0.95}
    base.update(extra)
    return base


def test_ambiguous_pack_sizes_are_not_silently_picked(monkeypatch):
    catalog = [_p(1, "Lux Soap 100g"), _p(2, "Lux Soap 150g")]
    result, *_ = _run_voice_billing_endpoint(
        monkeypatch, [_item("Lux Soap", 2, pid=1)], transcript="2 lux soap", catalog_products=catalog)
    item = result["items"][0]
    assert item["catalog_matched"] is False and item["product_id"] is None
    assert {c["product_id"] for c in item["ambiguous_candidates"]} == {1, 2}
    assert item["needs_confirmation"] and result["needs_clarification"]


def test_spoken_pack_size_disambiguates(monkeypatch):
    catalog = [_p(1, "Lux Soap 100g"), _p(2, "Lux Soap 150g")]
    result, *_ = _run_voice_billing_endpoint(
        monkeypatch, [_item("Lux Soap 150g", 2, pid=2)], transcript="2 lux soap 150g", catalog_products=catalog)
    assert result["items"][0]["product_id"] == 2


def test_grams_are_converted_to_the_catalog_unit(monkeypatch):
    catalog = [_p(5, "Sugar", unit="kg", price=44)]
    result, *_ = _run_voice_billing_endpoint(
        monkeypatch, [_item("Sugar", 500, "g", pid=5)], transcript="500 grams sugar", catalog_products=catalog)
    item = result["items"][0]
    assert item["quantity"] == 0.5 and item["unit_converted"] is True and item["spoken_quantity"] == 500
    assert item["unit_price"] == 44.0


def test_incompatible_unit_is_flagged_not_guessed(monkeypatch):
    catalog = [_p(6, "Fortune Oil", unit="l", price=150)]
    result, *_ = _run_voice_billing_endpoint(
        monkeypatch, [_item("Fortune Oil", 2, "kg", pid=6)], transcript="2 kg fortune oil", catalog_products=catalog)
    item = result["items"][0]
    assert item["unit_mismatch"] is True and item["needs_confirmation"] is True
    assert item["product_id"] is None  # old clients must not deduct stock on unit mismatch


def test_quantity_the_speaker_never_said_is_rejected_from_the_draft(monkeypatch):
    catalog = [_p(7, "Dettol Soap")]
    result, *_ = _run_voice_billing_endpoint(
        monkeypatch, [_item("Dettol Soap", 8, pid=7)], transcript="3 dettol soap", catalog_products=catalog)

    # An ungrounded quantity must not be returned as a billable line. Older
    # clients may ignore needs_confirmation and otherwise save/deduct stock.
    assert result["items"] == []
    assert result["needs_clarification"] is True
    assert "quantity" in result["clarification_question"].lower()


def test_multi_item_bill_matches_each_line_to_its_own_product(monkeypatch):
    catalog = [_p(1, "Sona Masoori Rice", "kg", 50), _p(2, "Sunflower Oil", "l", 140)]
    result, *_ = _run_voice_billing_endpoint(
        monkeypatch,
        [_item("Rice", 2, "kg", pid=1), _item("Sunflower Oil", 1, "l", pid=2)],
        transcript="2 kg rice and 1 litre sunflower oil", catalog_products=catalog)
    assert [i["product_id"] for i in result["items"]] == [1, 2]


def test_local_product_name_newlines_are_cleaned(monkeypatch):
    catalog = [_p(1, "Sona Masoori Rice", "kg", 50)]
    result, *_ = _run_voice_billing_endpoint(
        monkeypatch, [_item("Rice", 2, "kg", pid=1, product_name_local="బియ్యం\nరైస్")],
        transcript="2 kg rice", catalog_products=catalog)
    assert "\n" not in result["items"][0]["product_name_local"]


def test_unit_conversion_is_decimal_exact():
    r = convert_quantity(Decimal("750"), "g", "kg")
    assert r.converted and r.quantity == Decimal("0.750")
    assert convert_quantity(Decimal("1"), "dozen", "pcs").quantity == Decimal("12")
    assert convert_quantity(Decimal("2"), "kg", "l").incompatible
    assert convert_quantity(Decimal("2"), "box", "pcs").incompatible




def test_quantity_does_not_infer_dozen_from_an_unrelated_number():
    assert not quantity_is_grounded(
        Decimal("24"), ["2 kg rice"], _VOICE_BILLING_NUMBER_WORDS, _VOICE_BILLING_SCALE_WORDS
    )
    assert quantity_is_grounded(
        Decimal("24"), ["2 dozen eggs"], _VOICE_BILLING_NUMBER_WORDS, _VOICE_BILLING_SCALE_WORDS
    )


def test_null_model_product_id_can_still_resolve_a_unique_catalog_item(monkeypatch):
    catalog = [_p(42, "Sona Masoori Rice", unit="kg", price=50)]
    result, *_ = _run_voice_billing_endpoint(
        monkeypatch,
        [_item("Sona Masoori Rice", 2, "kg", pid=None)],
        transcript="2 kg sona masoori rice",
        catalog_products=catalog,
    )
    assert result["items"][0]["product_id"] == 42
    assert result["items"][0]["catalog_matched"] is True


def test_translated_name_cannot_attach_a_different_catalog_product(monkeypatch):
    tomato = _p(91, "Tomato", unit="kg", price=40)
    result, *_ = _run_voice_billing_endpoint(
        monkeypatch,
        [
            _item(
                "Tomato",
                2,
                "kg",
                product_name_local="వంకాయ",
                spoken_price_amount=80,
                spoken_price_kind="unit",
            )
        ],
        transcript="2 kg వంకాయ 80",
        language_code="te-IN",
        translated_text="2 kg tomato 80",
        catalog_products=[tomato],
    )

    item = result["items"][0]
    # The machine translation says Tomato, but the original speech says brinjal.
    # A wrong translation must never attach Tomato's product ID or deduct its stock.
    assert item["product_id"] is None
    assert item["catalog_matched"] is False
    assert item["product_name"] == "Brinjal"
    assert item["product_name_local"] == "వంకాయ"
    assert item["catalog_product_name"] is None


def test_catalog_link_does_not_overwrite_ai_extracted_bill_name(monkeypatch):
    catalog = [_p(92, "Sona Masoori Rice", unit="kg", price=50)]
    result, *_ = _run_voice_billing_endpoint(
        monkeypatch,
        [
            _item(
                "Rice",
                2,
                "kg",
                product_name_local="rice",
            )
        ],
        transcript="2 kg rice",
        language_code="en-IN",
        translated_text="2 kg rice",
        catalog_products=catalog,
    )

    item = result["items"][0]
    assert item["product_id"] == 92
    assert item["catalog_matched"] is True
    assert item["product_name"] == "Rice"
    assert item["catalog_product_name"] == "Sona Masoori Rice"


def test_another_lines_sku_does_not_hijack_this_line():
    """SKU "MILK" spoken in a different line must not turn the soap line into Milk."""
    from types import SimpleNamespace
    from voice_billing_core import resolve_catalog_product
    import inventory as inv

    soap = SimpleNamespace(id=2, product_name="Lux Soap", sku="LUXS")
    milk = SimpleNamespace(id=3, product_name="Milk", sku="MILK")
    kwargs = dict(
        normalize=inv._voice_billing_normalize,
        expand_tokens=inv._voice_billing_expanded_tokens,
    )
    utterance = "3 soap and 1 litre milk"
    result = resolve_catalog_product(["soap"], utterance, [milk, soap], **kwargs)
    assert result.status == "matched" and result.product.id == 2
    result = resolve_catalog_product(["milk"], utterance, [milk, soap], **kwargs)
    assert result.status == "matched" and result.product.id == 3


def test_spoken_sku_still_identifies_its_own_line():
    from types import SimpleNamespace
    from voice_billing_core import resolve_catalog_product
    import inventory as inv

    a = SimpleNamespace(id=1, product_name="Boost Drink", sku="BST-1")
    b = SimpleNamespace(id=2, product_name="Boost Drink Large", sku="BST-2")
    result = resolve_catalog_product(
        ["bst 2"], "2 bst 2", [a, b],
        normalize=inv._voice_billing_normalize, expand_tokens=inv._voice_billing_expanded_tokens,
    )
    assert result.status == "matched" and result.product.id == 2


@pytest.mark.parametrize(("spoken_unit", "factor"), [
    ("కేజీ", 1000),
    ("కేజీలు", 1000),
    ("కేజీల", 1000),
    ("కేజీలను", 1000),
    ("కిలోలు", 1000),
    ("కిలోల", 1000),
    ("కిలోగ్రాముల", 1000),
    ("గ్రాముల", 1),
])
def test_telugu_inflected_mass_units_are_recognized(spoken_unit, factor):
    info = canonical_unit(spoken_unit)
    assert info is not None
    assert info.dimension == "mass"
    assert info.factor == factor
    assert repair_spoken_unit(
        [f"5 {spoken_unit} మటన్"], _VOICE_BILLING_NUMBER_WORDS
    ) == spoken_unit
    assert spoken_unit_is_grounded("kg" if factor == 1000 else "g", [f"5 {spoken_unit} మటన్"])



def test_hyphenated_pack_size_is_supported_without_conflating_packet_and_pack():
    assert size_tokens("4-pack") == frozenset({"4pack"})
    assert size_tokens("4 pack") == frozenset({"4pack"})
    assert size_tokens("4 packet") == frozenset({"4packet"})
