"""Regression coverage for sales KPI and Indic product-quantity queries."""

from query_retrival import (
    _make_deterministic_query_plan,
    _product_sales_search_terms,
)


def test_sales_count_question_does_not_become_product_search():
    question = "How many sales did I make today?"

    plan = _make_deterministic_query_plan(
        question,
        {
            "kind": "exact",
            "start_date": "2026-12-03",
            "end_date": "2026-12-03",
            "label": "today",
        },
    )

    assert plan["intent"] == "aggregate"
    assert plan["metric"] == "sales_count"
    assert _product_sales_search_terms(question) == []


def test_mixed_telugu_product_name_uses_exact_catalogue_entity():
    question = "How many kilograms మటన్ sold?"

    terms = _product_sales_search_terms(
        question,
        resolved_product_names=["మటన్"],
    )

    assert terms == ["మటన్"]


def test_measurement_units_are_not_product_search_terms():
    question = "How many kilograms of mutton sold today?"

    assert _product_sales_search_terms(question) == ["mutton"]
