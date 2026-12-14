"""Natural date phrases and questions that must not be read as a product name."""
from datetime import date

import pytest

import query_retrival as q


@pytest.fixture(autouse=True)
def _fixed_business_date(monkeypatch):
    monkeypatch.setattr(q, "_business_dates", lambda: (date(2026, 12, 14), date(2026, 12, 13)))


@pytest.mark.parametrize("question", [
    "sales between 1 and 10 december",
    "sales from december 1 to 10",
    "sales from 1 to 10 december",
])
def test_shared_month_range_covers_every_day(question):
    scope = q._resolve_explicit_date_scope(question)
    assert (scope["start_date"], scope["end_date"]) == (date(2026, 12, 1), date(2026, 12, 10))
    assert q._can_use_fast_business_query(question, scope)


def test_yesterdays_without_apostrophe():
    scope = q._resolve_explicit_date_scope("yesterdays sales")
    assert scope["start_date"] == date(2026, 12, 13)


@pytest.mark.parametrize("question", ["sales last weekend", "sales last fortnight", "sales on 5th"])
def test_unsupported_periods_ask_instead_of_guessing(question):
    assert q._has_unresolved_date_intent(question, q._resolve_explicit_date_scope(question))


@pytest.mark.parametrize("question", ["how much did I spend today", "last seven days sales"])
def test_common_kpi_wording_uses_deterministic_sql(question):
    assert q._can_use_fast_business_query(question, q._resolve_explicit_date_scope(question))


@pytest.mark.parametrize("question", [
    "worst selling product", "bottom 3 products by sales", "products not sold this month",
    "average sales per day",
])
def test_analysis_words_are_not_searched_as_product_names(question):
    assert q._product_sales_search_terms(question) == []


def test_product_names_are_still_extracted():
    assert q._product_sales_search_terms("sales of basmati rice") == ["basmati", "rice"]
