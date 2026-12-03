"""Accuracy regressions for product-filtered quantity and history questions."""

from datetime import date

from query_retrival import (
    _fast_product_sales_history_query,
    _is_product_quantity_aggregate_query,
    _product_sales_search_terms,
)


class _Mappings:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return _Mappings(self._rows)


class _Db:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def execute(self, sql, params):
        self.calls.append((str(sql), dict(params)))
        return _Result(self.rows)


def _row(name="Mutton", unit="kg", quantity=14, revenue=5600):
    return {
        "source_row_id": 1,
        "invoice_id": 10,
        "invoice_number": "INV-10",
        "customer_name": "Ravi",
        "product_name": name,
        "sale_date": date(2026, 12, 3),
        "quantity_sold": quantity,
        "unit_price": 400,
        "line_total": revenue,
        "current_selling_price": 420,
        "product_unit": unit,
        "sales_count": 3,
        "total_quantity_sold": quantity,
        "total_sales_revenue": revenue,
        "total_history_rows": 3,
        "sale_source": "INVOICE",
    }


def _scope():
    return {
        "kind": "exact",
        "start_date": date(2026, 12, 3),
        "end_date": date(2026, 12, 3),
        "label": "today",
    }


def test_product_quantity_question_is_not_misreported_as_transaction_history():
    question = "How many kilograms of mutton sold today?"
    assert _is_product_quantity_aggregate_query(question)

    db = _Db([_row()])
    result = _fast_product_sales_history_query(
        question, db, user_id=7, date_scope=_scope()
    )

    assert result is not None
    assert result["answer"] == "You sold 14 kg of Mutton today."
    assert result["results"][0]["total_quantity_sold"] == 14
    assert result["has_more"] is False
    sql, params = db.calls[0]
    assert "i.user_id = :user_id" in sql
    assert "i.invoice_date BETWEEN :start_date AND :end_date" in sql
    assert params["user_id"] == 7
    assert params["start_date"] == date(2026, 12, 3)


def test_quantity_aggregate_does_not_add_incompatible_product_units():
    question = "How many units of rice sold today?"
    db = _Db([
        _row(name="Rice 1kg Pack", unit="pcs", quantity=8, revenue=800),
        _row(name="Loose Rice", unit="kg", quantity=12, revenue=720),
    ])

    result = _fast_product_sales_history_query(
        question, db, user_id=7, date_scope=_scope()
    )

    assert result is not None
    assert "different units" in result["answer"]
    assert "Rice 1kg Pack: 8 pcs" in result["answer"]
    assert "Loose Rice: 12 kg" in result["answer"]
    assert "20" not in result["answer"]


def test_explicit_history_request_keeps_transaction_level_answer():
    question = "Show mutton sales history and selling price"
    assert not _is_product_quantity_aggregate_query(question)

    result = _fast_product_sales_history_query(
        question, _Db([_row()]), user_id=7, date_scope=_scope()
    )

    assert result is not None
    assert "Product sales history" in result["answer"]
    assert result["results"][0]["invoice_number"] == "INV-10"


def test_multi_product_entity_match_is_not_forced_into_single_product_handler():
    assert _product_sales_search_terms(
        "Show rice and wheat sales",
        resolved_product_names=["Rice", "Wheat"],
    ) == []


def test_natural_sell_verb_routes_to_product_quantity_answer():
    question = "How many kg of rice did I sell today?"
    assert _is_product_quantity_aggregate_query(question)

    db = _Db([_row(name="Rice", unit="kg", quantity=9, revenue=450)])
    result = _fast_product_sales_history_query(
        question, db, user_id=7, date_scope=_scope()
    )

    assert result is not None
    assert result["answer"] == "You sold 9 kg of Rice today."



def test_shop_wide_how_many_items_did_i_sell_today_uses_fast_kpi_sql():
    from query_retrival import (
        _can_use_fast_business_query,
        _fast_business_query,
        _make_deterministic_query_plan,
    )

    question = "How many items did I sell today?"
    scope = {
        "kind": "exact",
        "start_date": date(2026, 12, 3),
        "end_date": date(2026, 12, 3),
        "label": "today",
    }

    plan = _make_deterministic_query_plan(question, scope)
    assert plan["intent"] == "aggregate"
    assert plan["metric"] == "units_sold"
    assert _can_use_fast_business_query(question, scope)

    class _OneMappings:
        def one(self):
            return {"total_units_sold": 27}

    class _OneResult:
        def mappings(self):
            return _OneMappings()

    class _AggregateDb:
        def __init__(self):
            self.calls = []

        def execute(self, sql, params):
            self.calls.append((str(sql), dict(params)))
            return _OneResult()

    db = _AggregateDb()
    result = _fast_business_query(question, db, user_id=19, date_scope=scope)

    assert result is not None
    assert result["results"] == [{"total_units_sold": 27.0}]
    assert result["answer"] == "You sold 27 item(s) today."
    sql, params = db.calls[0]
    assert "i.user_id = :user_id" in sql
    assert "i.invoice_date = :business_date" in sql
    assert "i.status NOT IN ('CANCELLED','DRAFT')" in sql
    assert params["user_id"] == 19
    assert params["business_date"] == date(2026, 12, 3)
