"""Regression tests for startup readiness, minimum-step agentic billing, and query accuracy."""
import asyncio
import json
import os
from types import SimpleNamespace

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-pytest-only-1234567890")
os.environ.setdefault("RETAIL_MIND_AGENT_ENABLED", "true")

from fastapi.testclient import TestClient

import app as app_module
from agentic import graph as agent_graph
from agentic import tools as agent_tools
from query_retrieval_optimization import hybrid_rank_tables
from query_safety import validate_read_only_tenant_sql


def test_query_safety_accepts_postgres_user_id_placeholder():
    catalog = {"invoices": {"content": "TABLE: invoices\nCOLUMNS:\n- user_id (integer)"}}
    assert validate_read_only_tenant_sql(
        "SELECT COUNT(*) FROM invoices WHERE user_id = :user_id",
        catalog,
    ) == (True, "ok")


def test_hybrid_rank_tables_resolves_colloquial_retail_synonyms():
    catalog = {
        "khata_balances": {"content": "TABLE: khata_balances\nCOLUMNS: shop_id, customer_id, balance"},
        "invoices": {"content": "TABLE: invoices\nCOLUMNS: user_id, invoice_date, total_amount"},
        "products": {"content": "TABLE: products\nCOLUMNS: user_id, product_name, current_stock"},
    }
    ranked = hybrid_rank_tables("who owes udhar money", catalog, [], limit=3)
    assert ranked[0] == "khata_balances"


def test_forced_action_tool_does_not_hijack_read_bill_queries():
    read_state = {
        "context": {"user_text": "show bills for last 7 days", "allow_actions": True},
        "tool_definitions": agent_graph.available_tool_definitions(True),
        "tool_rounds": 0,
    }
    assert agent_graph._forced_action_tool(read_state) is None


def test_bill_customer_name_does_not_swallow_common_product_names():
    assert agent_tools._extract_bill_customer_name("Create a bill for rice, quantity 1, price 200") is None
    assert agent_tools._extract_bill_customer_name("Create a bill for 2 kg sugar at 45") is None
    assert agent_tools._extract_bill_customer_name(
        "Create an invoice for Ganesh (phone +91 93475 88819) for Ghee, 5 kg at 1000"
    ) == "Ganesh"


def test_agent_bill_creation_uses_single_fast_step_without_extra_llm_call(monkeypatch):
    monkeypatch.setenv("RETAIL_MIND_AGENT_ENABLED", "true")

    async def fail_if_llm_called(*_args, **_kwargs):
        raise AssertionError("LLM planner should not be called when fast bill dispatch succeeds")

    async def fake_dispatch(tool_name, raw_args, context):
        assert tool_name == "prepare_bill_from_current_message"
        return {
            "success": True,
            "action_id": "act-123",
            "status": "PENDING",
            "preview_hash": "a" * 64,
            "preview": {
                "operation": "CREATE_INVOICE",
                "invoice_number": "AIM-20261207-TEST",
                "customer_name": "Cash Customer",
                "total_amount": 100.0,
                "items": [
                    {"product_name": "Rice", "quantity": 2, "unit_price": 50.0, "line_total": 100.0}
                ],
            },
        }

    monkeypatch.setattr(agent_graph, "_call_model", fail_if_llm_called)
    monkeypatch.setattr(agent_graph, "dispatch_tool", fake_dispatch)
    monkeypatch.setattr(agent_graph, "_AGENT_GRAPH", None)

    result = asyncio.run(
        agent_graph.invoke_agent(
            [{"role": "user", "content": "Create a bill for 2 kg rice at 50"}],
            {
                "shop_id": 1,
                "conversation_id": "a4b47f00-94a6-40e6-8540-72c5db03f501",
                "user_text": "Create a bill for 2 kg rice at 50",
                "language_code": "en",
                "allow_actions": True,
                "recent_user_messages": [],
            },
            allow_actions=True,
        )
    )

    assert result["tool_rounds"] == 1
    assert "Rice" in result["answer"]
    assert "Confirm" in result["answer"]


def test_query_business_data_is_registered_in_read_only_tools():
    read_names = {item["function"]["name"] for item in agent_graph.available_tool_definitions(False)}
    assert "query_business_data" in read_names


def test_app_cors_allows_cloudflare_worker_origin():
    assert "https://retail-mind-flutter-web.workers.dev" in app_module.ALLOWED_ORIGINS


def test_invalid_shop_id_returns_404_not_tuple_200():
    client = TestClient(app_module.api, base_url="http://localhost")
    resp = client.get("/shop/not-a-number")
    assert resp.status_code == 404
    ssr_resp = client.get("/shop/not-a-number/ssr")
    assert ssr_resp.status_code == 404
