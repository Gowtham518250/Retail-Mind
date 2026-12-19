from datetime import date

import query_retrival


class _FakeMappings:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return _FakeMappings(self._rows)


class _FakeDb:
    def __init__(self, rows):
        self.rows = rows
        self.sql = None
        self.params = None

    def execute(self, sql, params):
        self.sql = str(sql)
        self.params = params
        return _FakeResult(self.rows)


def _month_scope():
    return {
        "kind": "range",
        "start_date": date(2026, 11, 1),
        "end_date": date(2026, 11, 30),
        "label": "last month",
    }


def test_top_selling_quantity_query_groups_invoice_line_quantities_and_returns_ties():
    db = _FakeDb([
        {"product_name": "Rice", "quantity_sold": 15},
        {"product_name": "Sunflower Oil", "quantity_sold": 15},
    ])

    result = query_retrival._fast_top_product_quantity_query(
        "Which product sold the most?",
        db,
        user_id=7,
        date_scope=_month_scope(),
    )

    assert result is not None
    assert result["results"] == [
        {"product_name": "Rice", "quantity_sold": 15.0},
        {"product_name": "Sunflower Oil", "quantity_sold": 15.0},
    ]
    assert "Rice (15)" in result["answer"]
    assert "Sunflower Oil (15)" in result["answer"]
    assert "tied for the highest sales quantity" in result["answer"]
    assert "FROM invoices i" in db.sql
    assert "JOIN invoice_line_items ili ON ili.invoice_id = i.id" in db.sql
    assert "SUM(ili.quantity)::numeric AS quantity_sold" in db.sql
    assert "i.user_id = :user_id" in db.sql
    assert "i.status NOT IN ('CANCELLED', 'DRAFT')" in db.sql
    assert "i.invoice_date BETWEEN :start_date AND :end_date" in db.sql
    assert "SUM(s.quantity)::numeric AS quantity_sold" in db.sql
    assert "s.shopkeeper_id = :user_id" in db.sql
    assert "s.sale_date BETWEEN :start_date AND :end_date" in db.sql
    assert "NOT EXISTS (SELECT 1 FROM invoice_product_units)" in db.sql
    assert "MAX(quantity_sold)" in db.sql
    assert "WHERE units.quantity_sold = maximum.max_quantity" in db.sql
    assert db.params == {
        "user_id": 7,
        "start_date": date(2026, 11, 1),
        "end_date": date(2026, 11, 30),
    }


def test_top_selling_quantity_intent_is_separate_from_revenue_and_plain_lists():
    assert query_retrival._fast_top_product_quantity_query(
        "Which product sold the most?",
        _FakeDb([]),
        user_id=1,
    ) is not None

    assert query_retrival._fast_top_product_quantity_query(
        "Which product sold the most revenue?",
        _FakeDb([]),
        user_id=1,
    ) is None

    assert query_retrival._fast_top_product_quantity_query(
        "Which products were sold?",
        _FakeDb([]),
        user_id=1,
    ) is None

    assert query_retrival._fast_top_product_quantity_query(
        "What was my total sales amount?",
        _FakeDb([]),
        user_id=1,
    ) is None


def test_no_invoice_sales_returns_clear_empty_state():
    result = query_retrival._fast_top_product_quantity_query(
        "Which product sold the most?",
        _FakeDb([]),
        user_id=3,
        date_scope={"kind": "unspecified", "start_date": None, "end_date": None, "label": "not specified"},
    )
    assert result is not None
    assert result["results"] == []
    assert "couldn't find completed product sales records" in result["answer"].lower()


def test_telugu_top_selling_question_uses_quantity_path_before_rag(monkeypatch):
    db = _FakeDb([
        {"product_name": "Rice", "quantity_sold": 15},
        {"product_name": "Sunflower Oil", "quantity_sold": 15},
    ])
    scope = {
        "kind": "unspecified",
        "start_date": None,
        "end_date": None,
        "label": "not specified",
    }

    monkeypatch.setattr(
        query_retrival,
        "_load_shop_entity_vocabulary",
        lambda *_args: {"products": (), "customers": (), "workers": ()},
    )
    monkeypatch.setattr(query_retrival, "_match_shop_entities", lambda *_args: [])
    monkeypatch.setattr(
        query_retrival,
        "_translate_query_and_classify",
        lambda *_args: {
            "english_query": "Which product sold the most?",
            "classification": {
                "intent": "general",
                "metric": "other",
                "confidence": 0.99,
                "translation_confidence": 0.99,
                "source": "test",
            },
        },
    )
    monkeypatch.setattr(query_retrival, "_resolve_explicit_date_scope", lambda *_args: scope)
    monkeypatch.setattr(query_retrival, "_has_unresolved_date_intent", lambda *_args: False)
    monkeypatch.setattr(query_retrival, "_persist_query_history", lambda **_kwargs: None)
    monkeypatch.setattr(query_retrival, "_fast_sales_day_comparison_query", lambda *_args: None)
    monkeypatch.setattr(query_retrival, "_fast_product_sales_history_query", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(query_retrival, "_fast_top_product_revenue_query", lambda *_args: None)
    monkeypatch.setattr(
        query_retrival,
        "_fast_sold_products_query",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("Top-selling quantity intent must be handled before generic product listing")
        ),
    )
    monkeypatch.setattr(
        query_retrival,
        "_cached_schema_search",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("Top-selling quantity intent must not fall through to RAG/Text-to-SQL")
        ),
    )

    response = query_retrival.ask_query(
        query="ఎక్కువ అమ్ముడుపోయే ప్రాడక్ట్ ఏమీటి?",
        language_code="te",
        db=db,
        user_id=7,
    )

    assert response["translated_query"] == "Which product sold the most?"
    assert response["row_count"] == 2
    assert "Rice (15)" in response["answer"]
    assert "Sunflower Oil (15)" in response["answer"]
    assert response["generated_sql"].startswith("DIRECT_QUERY: top product by quantity")


def test_normal_sales_question_is_blocked_from_legacy_sales_table(monkeypatch):
    catalog = {
        "sales": {
            "content": (
                "TABLE: sales\n"
                "COLUMNS:\n"
                "- shopkeeper_id (integer): authenticated shop scope\n"
                "- product_name (string)\n"
                "- quantity (integer)\n"
            )
        }
    }
    monkeypatch.setattr(query_retrival, "full_table_catalog", catalog)
    legacy_sql = (
        "SELECT s.product_name, SUM(s.quantity) AS quantity_sold "
        "FROM sales s WHERE s.shopkeeper_id = :user_id "
        "GROUP BY s.product_name"
    )

    assert not query_retrival._is_safe_read_only_tenant_select(
        legacy_sql,
        question="Which product sold the most?",
    )
    assert query_retrival._is_safe_read_only_tenant_select(
        legacy_sql,
        question="Show the raw sales table for this shop.",
    )


def test_normal_sales_question_rejects_invoice_cte_that_can_return_legacy_rows(monkeypatch):
    # These fixtures intentionally use real newline characters so the catalog's
    # TABLE headings are recognized by the AST validator.
    catalog = {
        "invoices": {
            "content": (
                "TABLE: invoices\n"
                "COLUMNS:\n"
                "- user_id (integer): authenticated shop scope\n"
            )
        },
        "sales": {
            "content": (
                "TABLE: sales\n"
                "COLUMNS:\n"
                "- shopkeeper_id (integer): authenticated shop scope\n"
                "- quantity (integer)\n"
            )
        },
    }
    monkeypatch.setattr(query_retrival, "full_table_catalog", catalog)
    misleading_invoice_first_sql = (
        "WITH invoice_rows AS ("
        "SELECT COUNT(*) AS cnt FROM invoices i WHERE i.user_id = :user_id"
        "), sales_rows AS ("
        "SELECT SUM(s.quantity) AS qty FROM sales s WHERE s.shopkeeper_id = :user_id"
        ") "
        "SELECT CASE WHEN invoice_rows.cnt >= 0 THEN sales_rows.qty "
        "ELSE sales_rows.qty END AS selected_total "
        "FROM invoice_rows CROSS JOIN sales_rows"
    )

    assert not query_retrival._is_safe_read_only_tenant_select(
        misleading_invoice_first_sql,
        question="How many units did I sell?",
    )
    assert query_retrival._is_safe_read_only_tenant_select(
        misleading_invoice_first_sql,
        question="Show the raw sales table for this shop.",
    )


def test_top_quantity_handler_declines_top_n_and_unsupported_filters():
    unsupported_questions = [
        "Show top 5 products sold today.",
        "Show top five products sold today.",
        "Show best 3 products sold today.",
        "Show 3 best products sold today.",
        "Show top selling products.",
        "Show the most sold items.",
        "List the top selling product.",
        "Which product had the highest cost among products sold?",
        "Which product sold the most to customer Ravi today?",
        "Which product sold the most in the snacks category?",
        "Which product sold the most in branch Kukatpally?",
        "Which product sold the most by supplier Ravi?",
    ]
    for question in unsupported_questions:
        assert query_retrival._fast_top_product_quantity_query(
            question, _FakeDb([]), user_id=7
        ) is None, question

    # A singular, unfiltered maximum question remains eligible for the fast path.
    assert query_retrival._fast_top_product_quantity_query(
        "Which is the top selling product?",
        _FakeDb([]),
        user_id=7,
    ) is not None


def test_top_n_selling_products_uses_invoice_lines_and_requested_month_scope():
    from query_retrival import _fast_top_n_product_quantity_query

    db = _FakeDb([
        {"product_name": "Rice", "quantity_sold": 24},
        {"product_name": "Sugar", "quantity_sold": 18},
        {"product_name": "Milk", "quantity_sold": 12},
    ])
    scope = query_retrival._resolve_explicit_date_scope(
        "List my top 5 selling products this month"
    )
    result = _fast_top_n_product_quantity_query(
        "List my top 5 selling products this month",
        db,
        user_id=7,
        date_scope=scope,
    )

    assert result is not None
    assert result["results"] == [
        {"product_name": "Rice", "quantity_sold": 24.0},
        {"product_name": "Sugar", "quantity_sold": 18.0},
        {"product_name": "Milk", "quantity_sold": 12.0},
    ]
    assert result["answer"].startswith("Top 5 selling products this month")
    assert "FROM invoices i" in db.sql
    assert "JOIN invoice_line_items ili ON ili.invoice_id = i.id" in db.sql
    assert "i.user_id = :user_id" in db.sql
    assert "i.status NOT IN ('CANCELLED', 'DRAFT')" in db.sql
    assert "i.invoice_date BETWEEN :start_date AND :end_date" in db.sql
    assert "s.shopkeeper_id = :user_id" in db.sql
    assert "NOT EXISTS (SELECT 1 FROM invoice_product_units)" in db.sql
    assert "ORDER BY quantity_sold DESC, product_name ASC" in db.sql
    assert "LIMIT :limit" in db.sql
    assert db.params["user_id"] == 7
    assert db.params["limit"] == 5
    assert db.params["start_date"] == scope["start_date"]
    assert db.params["end_date"] == scope["end_date"]


def test_top_n_selling_products_accepts_number_words_and_rejects_money_or_filtered_rankings():
    from query_retrival import _fast_top_n_product_quantity_query

    assert _fast_top_n_product_quantity_query(
        "Show the top five products sold this month", _FakeDb([]), user_id=1
    ) is not None
    assert _fast_top_n_product_quantity_query(
        "List my top 5 selling products by revenue this month", _FakeDb([]), user_id=1
    ) is None
    assert _fast_top_n_product_quantity_query(
        "List the top 5 products sold to customer Ravi", _FakeDb([]), user_id=1
    ) is None
    assert _fast_top_n_product_quantity_query(
        "List products sold this month", _FakeDb([]), user_id=1
    ) is None


def test_english_top_n_product_question_returns_before_rag_or_sql_llm(monkeypatch):
    import query_retrival

    db = _FakeDb([
        {"product_name": "Rice", "quantity_sold": 24},
        {"product_name": "Sugar", "quantity_sold": 18},
    ])
    scope = {
        "kind": "range",
        "start_date": date(2026, 12, 1),
        "end_date": date(2026, 12, 19),
        "label": "this month",
    }
    monkeypatch.setattr(
        query_retrival,
        "_load_shop_entity_vocabulary",
        lambda *_args: {"products": (), "customers": (), "workers": ()},
    )
    monkeypatch.setattr(query_retrival, "_match_shop_entities", lambda *_args: [])
    monkeypatch.setattr(query_retrival, "_resolve_explicit_date_scope", lambda *_args: scope)
    monkeypatch.setattr(query_retrival, "_has_unresolved_date_intent", lambda *_args: False)
    monkeypatch.setattr(query_retrival, "_persist_query_history", lambda **_kwargs: None)
    monkeypatch.setattr(query_retrival, "_fast_sales_day_comparison_query", lambda *_args: None)
    monkeypatch.setattr(query_retrival, "_fast_product_sales_history_query", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(query_retrival, "_fast_top_product_revenue_query", lambda *_args: None)
    monkeypatch.setattr(
        query_retrival,
        "_fast_top_product_quantity_query",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("Top-N requests must use the Top-N handler, not the singular maximum handler")
        ),
    )
    monkeypatch.setattr(
        query_retrival,
        "_fast_sold_products_query",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("Top-N requests must be handled before generic product listing")
        ),
    )
    monkeypatch.setattr(
        query_retrival,
        "_cached_schema_search",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("A known Top-N query must not fall through to RAG/Text-to-SQL")
        ),
    )

    response = query_retrival.ask_query(
        query="List my top 5 selling products this month",
        language_code="en",
        db=db,
        user_id=7,
    )

    assert response["answer"].startswith("Top 5 selling products this month")
    assert response["row_count"] == 2
    assert response["generated_sql"].startswith("DIRECT_QUERY: top 5 products by quantity")
    assert response["results"] == [
        {"product_name": "Rice", "quantity_sold": 24.0},
        {"product_name": "Sugar", "quantity_sold": 18.0},
    ]
