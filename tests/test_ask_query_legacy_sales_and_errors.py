"""Regression tests: Ask Query legacy-`sales` rejection and error classification.

Root cause (CloudWatch: reason=legacy_sales_table_not_explicitly_requested):
for ordinary sales questions ask_query replaces the model's SQL with a
server-built "invoices first, legacy `sales` fallback" query, and then its own
final AST gate rejected that very query because it names `sales`. The tests
below drive the real ask_query() orchestration and the real validator against
the real rag_table_catalog.json; only the Groq network calls and the DB cursor
are stubbed. Integration tests at the bottom run against a real PostgreSQL
(DATABASE_URL) and skip when none is reachable.
"""
import json
import os
import uuid
from datetime import date
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.documents import Document
from sqlalchemy.exc import OperationalError, ProgrammingError

import query_retrival as qr
from ask_query_errors import (
    AskQueryError, RATE_LIMIT_CODES, classify_db_error, is_timeout_error,
)
from query_safety import validate_read_only_tenant_sql

CATALOG = json.loads((Path(qr.BASE_DIR) / "rag_table_catalog.json").read_text())


def _content(table):
    entry = CATALOG[table]
    return entry.get("content", "") if isinstance(entry, dict) else str(entry)


NO_DATE = {"kind": "unspecified", "start_date": None, "end_date": None, "label": "not specified"}


# --------------------------------------------------------------------------
# Harness: real ask_query(), stubbed Groq + DB cursor
# --------------------------------------------------------------------------
class Harness:
    def __init__(self, monkeypatch, *, llm_sql, retrieved=("invoices", "sales"), rows=None,
                 execute_error=None, generate_error=None, date_scope=NO_DATE):
        self.prompts, self.executed, self.review_calls = [], [], []
        self.rows = rows if rows is not None else [{"total_sales_amount": 1250}]
        mp = monkeypatch
        mp.setattr(qr, "GROQ_API_KEY", "test-key")
        mp.setattr(qr, "full_table_catalog", CATALOG)
        mp.setattr(qr, "_load_shop_entity_vocabulary", lambda *_a: {"products": (), "customers": (), "workers": ()})
        mp.setattr(qr, "_match_shop_entities", lambda *_a: [])
        mp.setattr(qr, "_persist_query_history", lambda **_k: None)
        mp.setattr(qr, "_resolve_explicit_date_scope", lambda *_a: date_scope)
        mp.setattr(qr, "_has_unresolved_date_intent", lambda *_a: False)
        mp.setattr(qr, "_can_use_fast_business_query", lambda *_a, **_k: False)
        mp.setattr(qr, "_can_use_translated_fast_business_query", lambda *_a, **_k: False)
        for name in [n for n in dir(qr) if n.startswith("_fast_") and callable(getattr(qr, n))
                     and n not in {"_fast_business_query"}]:
            mp.setattr(qr, name, lambda *_a, **_k: None)
        mp.setattr(qr, "_fast_business_query", lambda *_a, **_k: None)

        docs = tuple(
            Document(page_content=_content(t), metadata={"table": t, "source": f"{t}.txt"})
            for t in retrieved
        )
        mp.setattr(qr, "_cached_schema_search", lambda *_a: docs)

        def fake_generate(prompt, model):
            self.prompts.append(prompt)
            if generate_error:
                raise generate_error
            return "TABLE: x\n\nSQL:\n" + llm_sql
        mp.setattr(qr, "_generate_sql_with_groq", fake_generate)

        def fake_review(question, generated_sql, schema_context, query_plan, date_scope):
            # Same gate the real reviewer applies to whatever the model returns.
            self.review_calls.append(generated_sql)
            if not qr._is_safe_read_only_tenant_select(generated_sql, question=question):
                return None
            return generated_sql
        mp.setattr(qr, "_review_generated_sql_with_groq", fake_review)
        mp.setattr(qr, "_repair_failed_sql_with_groq", lambda **_k: None)

        def fake_execute(db, sql, params):
            self.executed.append((sql, params))
            if execute_error:
                raise execute_error
            return self.rows
        mp.setattr(qr, "_execute_query_rows", fake_execute)

        class _Db:
            def rollback(self): pass
        self.db = _Db()

    def ask(self, question):
        return qr.ask_query(query=question, language_code="en", db=self.db, user_id=7)


MODEL_LEGACY_SQL = "SELECT COUNT(*) AS c FROM sales WHERE shopkeeper_id = :user_id"
MODEL_INVOICE_SQL = (
    "SELECT COALESCE(SUM(total_amount),0) AS total_sales_amount FROM invoices "
    "WHERE user_id = :user_id AND status NOT IN ('CANCELLED','DRAFT')"
)


# 1 / 6 -- the production bug -------------------------------------------------
@pytest.mark.parametrize("question", [
    "What is the total sales amount?",
    "How many sales did I make?",
    "How many units were sold?",
])
def test_ordinary_sales_question_is_answered_not_rejected(monkeypatch, question):
    h = Harness(monkeypatch, llm_sql=MODEL_LEGACY_SQL)
    result = h.ask(question)
    assert result["row_count"] == 1
    sql, params = h.executed[0]
    # Server-built invoice-first template ran; legacy table only as fallback.
    assert "FROM invoices" in sql and "CASE WHEN invoice_rows" in sql
    assert params["user_id"] == 7
    assert "shopkeeper_id = :user_id" in sql  # fallback still tenant-scoped
    assert h.review_calls == [], "fixed server template needs no LLM reviewer call"


def test_server_template_passes_real_validator_for_all_three_metrics(monkeypatch):
    for q in ("What is the total sales amount?", "How many sales did I make?",
              "How many units were sold?"):
        h = Harness(monkeypatch, llm_sql=MODEL_LEGACY_SQL)
        h.ask(q)
        sql = h.executed[0][0]
        ok, reason = validate_read_only_tenant_sql(sql, CATALOG)
        assert ok, (q, reason)


# 7 -- outdated allowlist / model-chosen legacy table must STILL be refused ----
def test_model_written_legacy_sales_sql_returns_clarification_without_blocking(monkeypatch):
    h = Harness(monkeypatch, llm_sql=MODEL_LEGACY_SQL)
    result = h.ask("Which customers owe me money?")
    assert result["query_status"] == "not_executed"
    assert result["answer_status"] == "needs_clarification"
    assert result["needs_clarification"] is True
    assert result["row_count"] == 0 and result["results"] == []
    assert result["answer"] and result["message"] == result["answer"]
    assert h.executed == [], "rejected SQL must never reach the database"


def test_explicit_raw_sales_table_request_is_allowed(monkeypatch):
    h = Harness(monkeypatch, llm_sql=MODEL_LEGACY_SQL, retrieved=("sales",))
    result = h.ask("Show the raw sales table row count")
    assert result["row_count"] == 1 and "FROM sales" in h.executed[0][0]


def test_validator_waiver_is_provenance_only():
    legacy = "SELECT COUNT(*) FROM sales WHERE shopkeeper_id = :user_id"
    qr.full_table_catalog = CATALOG
    assert not qr._is_safe_read_only_tenant_select(legacy, question="How many sales?")
    # Waiver still enforces tenant scope: an unscoped legacy read is rejected.
    assert not qr._is_safe_read_only_tenant_select(
        "SELECT COUNT(*) FROM sales", question="How many sales?", server_built_legacy_fallback=True)


# schema retrieval no longer hands the model a table the validator will refuse --
@pytest.mark.parametrize("question", [
    "Which product is my best seller?",
    "How many transactions did we have?",
    "What was my turnover?",
])
def test_legacy_sales_schema_not_shown_to_model_for_ordinary_questions(monkeypatch, question):
    h = Harness(monkeypatch, llm_sql=MODEL_INVOICE_SQL, retrieved=("sales", "invoices", "invoice_line_items"))
    try:
        h.ask(question)
    except AskQueryError:
        pass
    assert h.prompts, "model must have been called"
    assert "TABLE: sales\n" not in h.prompts[0]
    assert "TABLE: invoices" in h.prompts[0]


# 2/3/4/5 -- customers, inventory, khata, multi-table all validate & run -------
@pytest.mark.parametrize("question,sql,tables", [
    ("List my customers",
     "SELECT customer_name FROM customers WHERE user_id = :user_id", ("customers",)),
    ("Which products are low on stock?",
     "SELECT product_name, current_stock FROM products WHERE user_id = :user_id AND is_active = TRUE AND current_stock <= min_stock",
     ("inventory",)),
    ("What are the khata balances?",
     "SELECT * FROM khata_balances WHERE shop_id = :user_id", ("khata_balances",)),
    ("Top customers by invoice total",
     "SELECT c.customer_name, SUM(i.total_amount) AS total FROM invoices i JOIN customers c ON c.id = i.customer_id "
     "WHERE i.user_id = :user_id AND c.user_id = :user_id AND i.status NOT IN ('CANCELLED','DRAFT') GROUP BY c.customer_name",
     ("invoices", "customers")),
])
def test_valid_non_sales_questions_run(monkeypatch, question, sql, tables):
    h = Harness(monkeypatch, llm_sql=sql, retrieved=tables, rows=[{"x": 1}])
    assert h.ask(question)["row_count"] == 1
    assert h.executed[0][1]["user_id"] == 7


# 8/9 -- security preserved ----------------------------------------------------
@pytest.mark.parametrize("sql", [
    "SELECT * FROM invoices",                                           # no tenant scope
    "SELECT * FROM invoices WHERE user_id = 8",                         # other tenant literal
    "SELECT * FROM invoices WHERE user_id = :user_id OR 1=1",           # bypassable
    "SELECT * FROM users WHERE id = :user_id",                          # unauthorised table
    "DELETE FROM invoices WHERE user_id = :user_id",                    # destructive
    "SELECT 1; DROP TABLE invoices",                                    # injection / stacked
    "SELECT * FROM invoices WHERE user_id = :user_id -- x",             # comment
])
def test_unsafe_sql_returns_clarification_and_is_never_executed(monkeypatch, sql):
    h = Harness(monkeypatch, llm_sql=sql, retrieved=("invoices",))
    result = h.ask("Show me invoices")
    assert result["query_status"] == "not_executed"
    assert result["answer_status"] == "needs_clarification"
    assert result["row_count"] == 0 and result["results"] == []
    assert h.executed == [], "unsafe SQL must never reach the database"


# 10 -- actual rate limits are the ONLY 429s ----------------------------------
class RateLimitError(Exception):
    status_code = 429


def test_provider_rate_limit_is_429_with_retry_after(monkeypatch):
    h = Harness(monkeypatch, llm_sql="x", generate_error=RateLimitError("rate_limit_exceeded"))
    with pytest.raises(AskQueryError) as exc:
        h.ask("What is the total sales amount?")
    assert exc.value.status_code == 429
    assert exc.value.code == "AI_PROVIDER_RATE_LIMITED" in RATE_LIMIT_CODES
    assert exc.value.retryable and exc.value.headers["Retry-After"] == "30"


def test_burst_limit_response_is_a_real_429():
    import subscription_quota_middleware as quota
    shop = 424242
    results = [quota._allow_ai_burst(shop, "/askquery") for _ in range(16)]
    assert results[:15] == [True] * 15 and results[15] is False


# 12 / 13 -- database and provider failures keep their own classification -----
def test_database_connection_failure_is_503_not_429_and_skips_llm_repair(monkeypatch):
    err = OperationalError("SELECT 1", {}, Exception("connection refused"))
    h = Harness(monkeypatch, llm_sql=MODEL_INVOICE_SQL, retrieved=("invoices",), execute_error=err)
    monkeypatch.setattr(qr, "_repair_failed_sql_with_groq",
                        lambda **_k: pytest.fail("must not spend an LLM repair on a DB outage"))
    with pytest.raises(AskQueryError) as exc:
        h.ask("Show invoices")
    assert exc.value.status_code == 503 and exc.value.code == "DATABASE_UNAVAILABLE"


def test_bad_generated_sql_at_db_returns_clarification_not_http_422(monkeypatch):
    err = ProgrammingError("SELECT", {}, Exception('column "nope" does not exist'))
    h = Harness(monkeypatch, llm_sql=MODEL_INVOICE_SQL, retrieved=("invoices",), execute_error=err)
    result = h.ask("Show invoices")
    assert result["query_status"] == "not_executed"
    assert result["answer_status"] == "needs_clarification"
    assert result["row_count"] == 0 and result["results"] == []
    assert result["answer"]
    assert len(h.executed) == 1, "do not re-run a known-invalid read query without a valid repair"


def test_ai_provider_timeout_is_504(monkeypatch):
    h = Harness(monkeypatch, llm_sql="x", generate_error=TimeoutError("read timed out"))
    with pytest.raises(AskQueryError) as exc:
        h.ask("Show invoices")
    assert exc.value.status_code == 504 and exc.value.code == "AI_PROVIDER_TIMEOUT"


def test_other_provider_failure_is_502(monkeypatch):
    h = Harness(monkeypatch, llm_sql="x", generate_error=RuntimeError("boom"))
    with pytest.raises(AskQueryError) as exc:
        h.ask("Show invoices")
    assert exc.value.status_code == 502 and exc.value.code == "AI_PROVIDER_ERROR"


def test_classifier_and_timeout_helpers():
    assert classify_db_error(RuntimeError("x"))[0] == 500
    assert is_timeout_error(TimeoutError()) and not is_timeout_error(ValueError())


# HTTP contract: handler wiring (what the dashboard actually receives) ---------
def _client():
    import app as app_module
    return TestClient(app_module.api, raise_server_exceptions=False)


def test_http_body_has_detail_code_retryable_and_retry_after():
    api = FastAPI()
    from ask_query_errors import AskQueryError as E
    import app as app_module
    handler = app_module.api.exception_handlers[E]
    api.add_exception_handler(E, handler)

    @api.get("/boom")
    def boom():
        raise E(429, "AI_PROVIDER_RATE_LIMITED", "slow down", retryable=True, retry_after=30)

    @api.get("/invalid")
    def invalid():
        raise E(422, "SQL_VALIDATION_REJECTED", "cannot answer", reason="x")

    c = TestClient(api)
    r = c.get("/boom")
    assert r.status_code == 429 and r.headers["Retry-After"] == "30"
    assert r.json() == {"detail": "slow down", "code": "AI_PROVIDER_RATE_LIMITED",
                        "retryable": True, "retry_after_seconds": 30}
    r = c.get("/invalid")
    assert r.status_code == 422 and r.json()["code"] == "SQL_VALIDATION_REJECTED"
    assert "retry_after_seconds" not in r.json() and "Retry-After" not in r.headers


def test_unhandled_exception_body_now_carries_detail_and_code():
    import app as app_module
    h = app_module.api.exception_handlers[Exception]
    import asyncio
    from starlette.requests import Request
    req = Request({"type": "http", "method": "POST", "path": "/askquery", "headers": []})
    resp = asyncio.run(h(req, RuntimeError("x")))
    body = json.loads(resp.body)
    assert resp.status_code == 500 and body["code"] == "INTERNAL_ERROR"
    assert body["detail"] and body["error"] and body["path"] == "/askquery"  # legacy keys kept


def test_validation_rejections_are_never_rate_limit_codes():
    for code in ("SQL_VALIDATION_REJECTED", "SQL_EXECUTION_REJECTED", "SQL_NOT_GENERATED",
                 "SQL_REVIEW_UNAVAILABLE", "DATABASE_ERROR", "DATABASE_UNAVAILABLE",
                 "AI_PROVIDER_ERROR", "AI_PROVIDER_TIMEOUT"):
        assert code not in RATE_LIMIT_CODES


def test_sql_generation_without_sql_returns_a_normal_clarification_response(monkeypatch):
    h = Harness(monkeypatch, llm_sql=MODEL_INVOICE_SQL)
    monkeypatch.setattr(qr, "_generate_sql_with_groq", lambda *_a, **_k: "I cannot map this safely.")
    result = h.ask("Show my unusual report")
    assert result["query_status"] == "not_executed"
    assert result["answer_status"] == "needs_clarification"
    assert result["answer"] and result["message"] == result["answer"]
    assert result["generated_sql"] == "" and result["sql"] == ""
    assert result["results"] == [] and result["row_count"] == 0
    assert h.executed == []


def test_low_translation_confidence_returns_telugu_clarification_response(monkeypatch):
    h = Harness(monkeypatch, llm_sql=MODEL_INVOICE_SQL)
    monkeypatch.setattr(
        qr,
        "_translate_query_and_classify",
        lambda *_a, **_k: {
            "english_query": "What were my sales?",
            "classification": {
                "intent": "general",
                "metric": "other",
                "confidence": 0.2,
                "translation_confidence": 0.2,
                "source": "test",
            },
        },
    )
    result = qr.ask_query(
        query="నా అమ్మకాలు ఎంత?",
        language_code="te",
        db=h.db,
        user_id=7,
    )
    assert result["query_status"] == "not_executed"
    assert result["answer_status"] == "needs_clarification"
    assert "డేటాబేస్‌లో" in result["answer"]
    assert h.executed == []


def test_unsupported_date_scope_returns_clarification_response(monkeypatch):
    h = Harness(monkeypatch, llm_sql=MODEL_INVOICE_SQL)
    monkeypatch.setattr(qr, "_has_unresolved_date_intent", lambda *_a: True)
    result = h.ask("Show my sales in a date range that is not supported")
    assert result["query_status"] == "not_executed"
    assert result["answer_status"] == "needs_clarification"
    assert result["answer"] and result["message"] == result["answer"]
    assert h.executed == []


# --------------------------------------------------------------------------
# Real PostgreSQL integration: execute the server template against a real
# schema and prove tenant isolation and invoice-first/legacy-fallback behaviour.
# --------------------------------------------------------------------------
def _pg_engine():
    url = os.getenv("DATABASE_URL", "")
    if not url.startswith("postgres"):
        pytest.skip("DATABASE_URL is not PostgreSQL")
    from sqlalchemy import create_engine, text
    try:
        engine = create_engine(url)
        with engine.connect() as c:
            c.execute(text("select 1"))
        return engine
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"PostgreSQL unreachable: {exc}")


@pytest.fixture()
def pg(monkeypatch):
    from sqlalchemy import text
    engine = _pg_engine()
    schema = f"askquery_it_{uuid.uuid4().hex}"
    with engine.begin() as c:
        c.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        c.execute(text(f"CREATE SCHEMA {schema}"))
        c.execute(text(f"SET search_path TO {schema}"))
        c.execute(text("""
            CREATE TABLE invoices (id serial primary key, user_id int, status text,
                                   total_amount numeric, invoice_date date);
            CREATE TABLE invoice_line_items (id serial primary key, invoice_id int, quantity numeric);
            CREATE TABLE sales (id serial primary key, shopkeeper_id int, product_name text,
                                quantity int, total numeric, sale_date date);
        """))
    from sqlalchemy.orm import sessionmaker
    Session = sessionmaker(bind=engine)
    db = Session()
    db.execute(text(f"SET search_path TO {schema}"))
    yield db
    db.close()
    with engine.begin() as c:
        c.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))


def _run_real(monkeypatch, db, question, scope=NO_DATE):
    """ask_query() with the REAL _execute_query_rows against real PostgreSQL."""
    h = Harness(monkeypatch, llm_sql=MODEL_LEGACY_SQL, date_scope=scope)
    monkeypatch.setattr(qr, "_execute_query_rows", qr_real_execute)
    h.db = db
    return h.ask(question)


qr_real_execute = qr._execute_query_rows


def test_pg_invoice_first_and_tenant_isolated(monkeypatch, pg):
    from sqlalchemy import text
    pg.execute(text("""
        INSERT INTO invoices (user_id,status,total_amount,invoice_date) VALUES
          (7,'PAID',100,'2026-12-01'),(7,'PAID',50,'2026-12-02'),(7,'CANCELLED',999,'2026-12-02'),
          (8,'PAID',7000,'2026-12-01');
        INSERT INTO sales (shopkeeper_id,product_name,quantity,total,sale_date) VALUES
          (7,'old',1,5000,'2026-12-01'),(8,'other',1,8000,'2026-12-01');
    """))
    pg.commit()
    result = _run_real(monkeypatch, pg, "What is the total sales amount?")
    assert float(result["results"][0]["total_sales_amount"]) == 150.0  # invoices only; no 999/7000/5000


def test_pg_falls_back_to_legacy_sales_only_for_this_tenant(monkeypatch, pg):
    from sqlalchemy import text
    pg.execute(text("""
        INSERT INTO sales (shopkeeper_id,product_name,quantity,total,sale_date) VALUES
          (7,'a',1,30,'2026-12-01'),(7,'b',2,70,'2026-12-02'),(8,'x',1,9999,'2026-12-01');
    """))
    pg.commit()
    result = _run_real(monkeypatch, pg, "What is the total sales amount?")
    assert float(result["results"][0]["total_sales_amount"]) == 100.0  # shop 8's 9999 excluded


# The template had never previously survived the date-scope gate (it was always
# rejected earlier), so prove it for every resolved-period shape.
TODAY = date(2026, 12, 19)
SCOPES = {
    "today": {"kind": "exact", "start_date": TODAY, "end_date": TODAY, "label": "today"},
    "yesterday": {"kind": "exact", "start_date": date(2026, 12, 18), "end_date": date(2026, 12, 18), "label": "yesterday"},
    "range": {"kind": "range", "start_date": date(2026, 12, 1), "end_date": date(2026, 12, 7), "label": "last week"},
    "exact_day": {"kind": "exact", "start_date": date(2026, 12, 3), "end_date": date(2026, 12, 3), "label": "2026-12-03"},
}


@pytest.mark.parametrize("scope_name", sorted(SCOPES))
@pytest.mark.parametrize("question", [
    "What is the total sales amount?", "How many sales did I make?", "How many units were sold?",
])
def test_template_survives_resolved_date_scopes(monkeypatch, question, scope_name):
    h = Harness(monkeypatch, llm_sql=MODEL_LEGACY_SQL, date_scope=SCOPES[scope_name])
    assert h.ask(question)["row_count"] == 1
    sql = h.executed[0][0]
    assert "invoice_date" in sql and "sale_date" in sql  # both sources date-scoped


def test_pg_range_scoped_sales_total(monkeypatch, pg):
    from sqlalchemy import text
    pg.execute(text("""
        INSERT INTO invoices (user_id,status,total_amount,invoice_date) VALUES
          (7,'PAID',100,'2026-12-02'),(7,'PAID',40,'2026-12-20'),(8,'PAID',5000,'2026-12-02');
    """))
    pg.commit()
    result = _run_real(monkeypatch, pg, "What is the total sales amount last week?", scope=SCOPES["range"])
    assert float(result["results"][0]["total_sales_amount"]) == 100.0


@pytest.mark.parametrize("question,column,expected", [
    ("What is the total sales amount?", "total_sales_amount", "Total billed sales: ₹1,250.00."),
    ("How many sales did I make?", "sales_count", "Number of sales: 1250."),
    ("How many units were sold?", "total_units_sold", "Total units sold: 1250."),
])
def test_server_template_result_is_summarised_as_a_total(monkeypatch, question, column, expected):
    h = Harness(monkeypatch, llm_sql=MODEL_LEGACY_SQL, rows=[{column: 1250}])
    answer = h.ask(question)["answer"]
    assert answer == expected, answer
    assert "no overall total has been inferred" not in answer


def test_model_written_single_row_is_still_not_presented_as_a_total():
    from query_answering import format_query_answer
    plan = {"intent": "aggregate", "metric": "sales_amount"}
    answer = format_query_answer([{"total_amount": 99}], plan, "SELECT total_amount FROM invoices WHERE user_id = :user_id")
    assert "no overall total has been inferred" in answer


# ---- Final scope and quota regressions ---------------------------------------
GROUPED_SQL = (
    "SELECT ili.product_name, SUM(ili.quantity) AS q FROM invoice_line_items ili "
    "JOIN invoices i ON i.id = ili.invoice_id WHERE i.user_id = :user_id GROUP BY ili.product_name"
)


@pytest.mark.parametrize("question", [
    "Top 5 products by total sales",
    "What is the total sales amount by customer?",
    "Total sales of Rice",
    "Which day had the highest revenue?",
    "What was my total revenue per month?",
    "Total sales on credit",
])
def test_grouped_or_filtered_sales_questions_never_get_the_shop_wide_template(monkeypatch, question):
    h = Harness(monkeypatch, llm_sql=GROUPED_SQL, retrieved=("invoices", "invoice_line_items"))
    h.ask(question)
    assert h.executed[0][0] == GROUPED_SQL, "model's grouped/filtered SQL must not be replaced by a single total"


def test_entity_question_never_uses_the_template(monkeypatch):
    h = Harness(monkeypatch, llm_sql=GROUPED_SQL, retrieved=("invoices", "invoice_line_items"))
    monkeypatch.setattr(qr, "_match_shop_entities", lambda *_a: [{"type": "product", "name": "Rice"}])
    h.ask("What is the total sales amount?")
    assert h.executed[0][0] == GROUPED_SQL


@pytest.mark.parametrize("status", [400, 422, 502, 504])
def test_askquery_failures_after_paid_provider_call_still_consume_quota(status):
    import subscription_quota_middleware as quota
    assert quota._should_consume_quota("/askquery", status, provider_started=True) is True
    assert quota._should_consume_quota("/askquery", status, provider_started=False) in (False,) or status >= 500


def test_empty_question_422_before_provider_is_not_billed():
    import subscription_quota_middleware as quota
    assert quota._should_consume_quota("/askquery", 422, provider_started=False) is False


def test_reviewer_prompt_no_longer_invites_legacy_sales_the_validator_rejects():
    import inspect
    src = inspect.getsource(qr._review_generated_sql_with_groq)
    assert "only the fallback when no qualifying invoices exist" not in src
    assert "must NOT be used" in src


def _install_approved_sql_recovery(monkeypatch, h):
    recovery_calls = []
    candidate = (
        "SELECT invoice_number, total_amount FROM invoices "
        "WHERE user_id = :user_id"
    )
    monkeypatch.setattr(
        qr,
        "_review_generated_sql_with_groq",
        lambda **_kwargs: None,
    )

    def recover(**kwargs):
        recovery_calls.append(kwargs)
        return candidate

    monkeypatch.setattr(qr, "_repair_failed_sql_with_groq", recover)
    return recovery_calls, candidate


def test_reviewer_rejection_recovers_clear_english_question(monkeypatch):
    h = Harness(monkeypatch, llm_sql=MODEL_INVOICE_SQL, retrieved=("invoices",))
    recovery_calls, candidate = _install_approved_sql_recovery(monkeypatch, h)

    result = h.ask("Show my invoices")

    assert result["row_count"] == 1
    assert h.executed[0][0] == candidate
    assert len(recovery_calls) == 1
    assert recovery_calls[0]["question"] == "Show my invoices"
    assert recovery_calls[0]["query_plan"]["intent"] == "general"
    assert recovery_calls[0]["date_scope"]["kind"] == "unspecified"


@pytest.mark.parametrize("translation_source", ["test", "high_reasoning_translation_verifier"])
def test_reviewer_rejection_recovers_high_confidence_translated_question(monkeypatch, translation_source):
    h = Harness(monkeypatch, llm_sql=MODEL_INVOICE_SQL, retrieved=("invoices",))
    recovery_calls, candidate = _install_approved_sql_recovery(monkeypatch, h)
    monkeypatch.setattr(
        qr,
        "_translate_query_and_classify",
        lambda *_args: {
            "english_query": "Show my invoices",
            "classification": {
                "intent": "general",
                "metric": "other",
                "confidence": 0.95,
                "translation_confidence": 0.96,
                "source": translation_source,
            },
        },
    )

    result = qr.ask_query(
        query="నా ఇన్‌వాయిస్‌లు చూపించు",
        language_code="te",
        db=h.db,
        user_id=7,
    )

    assert result["translated_query"] == "Show my invoices"
    assert result["row_count"] == 1
    assert h.executed[0][0] == candidate
    assert len(recovery_calls) == 1
    assert recovery_calls[0]["question"] == "Show my invoices"


def test_rejected_repair_candidate_is_never_executed(monkeypatch):
    h = Harness(monkeypatch, llm_sql=MODEL_INVOICE_SQL, retrieved=("invoices",))
    monkeypatch.setattr(qr, "_review_generated_sql_with_groq", lambda **_kwargs: None)
    monkeypatch.setattr(
        qr,
        "_repair_failed_sql_with_groq",
        lambda **_kwargs: "SELECT * FROM invoices",
    )

    result = h.ask("Show my invoices")

    assert result["query_status"] == "not_executed"
    assert result["answer_status"] == "needs_clarification"
    assert h.executed == []


def test_missing_sql_block_uses_schema_aware_generation_recovery(monkeypatch):
    h = Harness(monkeypatch, llm_sql=MODEL_INVOICE_SQL, retrieved=("invoices",))
    candidate = (
        "SELECT invoice_number, total_amount FROM invoices "
        "WHERE user_id = :user_id"
    )
    monkeypatch.setattr(
        qr,
        "_generate_sql_with_groq",
        lambda *_args, **_kwargs: "I understood the question but did not format SQL.",
    )
    recovery_calls = []
    monkeypatch.setattr(
        qr,
        "_repair_failed_sql_with_groq",
        lambda **kwargs: recovery_calls.append(kwargs) or candidate,
    )

    result = h.ask("Show my invoices")

    assert result["row_count"] == 1
    assert h.executed[0][0] == candidate
    assert len(recovery_calls) == 1
    assert recovery_calls[0]["execution_error"]
    assert recovery_calls[0]["query_plan"]["intent"] == "general"


