"""The Telugu sentence from a shop where only junk lines reached the screen."""
import pytest

import inventory
from test_voice_billing_parse_contract import _run_voice_billing_endpoint

SENTENCE = "10 kg-ల బంగాళదుంప ₹300, 2 kg-ల చికెన్ ₹300, 1 కిలో మటన్ ₹700, 5 kg-ల బెల్లం ₹300."
LINES = [("Potato", "బంగాళదుంప", 10, 300), ("Chicken", "చికెన్", 2, 300),
         ("Mutton", "మటన్", 1, 700), ("Jaggery", "బెల్లం", 5, 300)]


@pytest.mark.parametrize("spoken", [
    "పది కిలోల బంగాళదుంప మూడు వందలు, రెండు కిలోల చికెన్ మూడు వందలు, ఒక కిలో మటన్ ఏడు వందలు, ఐదు కిలోల బెల్లం మూడు వందలు.",
    "పది కిలోల బంగాళదుంప మూడొందలు, రెండు కిలోల చికెన్ మూడొందలు, ఒక కిలో మటన్ ఏడొందలు, ఐదు కిలోల బెల్లం మూడొందలు.",
])
def test_words_and_digits_give_the_same_numbers(spoken):
    signature = inventory._voice_billing_asr_numeric_signature
    assert signature(spoken) == signature(SENTENCE)


def test_all_four_lines_keep_quantity_and_line_total(monkeypatch):
    model = [{"product_name_en": en, "product_name_local": local, "quantity": qty, "spoken_unit": "kg",
              "spoken_price_amount": amount, "spoken_price_kind": "line_total", "confidence": 0.95}
             for en, local, qty, amount in LINES]
    result, *_ = _run_voice_billing_endpoint(
        monkeypatch, model, transcript=SENTENCE, language_code="te-IN", catalog_products=[])
    items = result["items"]
    assert [float(i["quantity"]) for i in items] == [10, 2, 1, 5]
    assert [round(float(i["quantity"]) * float(i["unit_price"]), 2) for i in items] == [300, 300, 700, 300]
