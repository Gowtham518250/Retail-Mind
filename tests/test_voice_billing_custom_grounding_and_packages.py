import re

from voice_billing_core import custom_name_is_grounded, size_tokens


def _normalize(value):
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def test_custom_name_does_not_match_inside_price_or_soapy():
    assert not custom_name_is_grounded(["rice"], ["price 50"], normalize=_normalize)
    assert not custom_name_is_grounded(["soap"], ["soapy liquid"], normalize=_normalize)


def test_custom_compound_name_matches_complete_token_edges():
    assert custom_name_is_grounded(["tooth brush"], ["toothbrush 20"], normalize=_normalize)
    assert custom_name_is_grounded(["toothbrush"], ["tooth brush 20"], normalize=_normalize)


def test_package_size_tokens_cover_retail_packaging():
    assert "4pack" in size_tokens("4 pack soap")
    assert "1dozen" in size_tokens("1 dozen eggs")
    assert "6bottle" in size_tokens("6 bottles juice")
    assert "10sachet" in size_tokens("10 sachets shampoo")
    assert "2box" in size_tokens("2 boxes biscuits")


def test_physical_size_and_package_count_remain_distinct():
    tokens = size_tokens("4 pack 100 g soap")
    assert "4pack" in tokens
    assert "100g" in tokens
