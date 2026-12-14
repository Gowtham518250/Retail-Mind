"""Regression tests for the pre-deployment review fixes.

Run this file on its own:
    pytest -q tests/test_release_review_regressions.py
"""
import ast
import glob
import os
import re

os.environ.setdefault("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/retail_mind_test")
os.environ.setdefault("SECRET_KEY", "release-review-regression-secret-key-1234567890")
os.environ.setdefault("ALLOWED_HOSTS", "testserver,localhost,127.0.0.1")

from fastapi.testclient import TestClient  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CORS_ORIGIN = "https://retail-mind-flutter-web.workers.dev"

_SKIP = re.compile(
    r"(^|/)(tests?|alembic|scripts|tools|load-tests)/|test_|_test|probe|massive|ultra|Testing|"
    r"grep_|fix_|inspect_|scratch|reinit|cleanup|live_|e2e|flutter_flow|verify_|check_|find_|"
    r"print_|new_testing|diagnose|operations_routes\.py"
)


def test_khata_sync_helper_fingerprint_is_imported():
    import new_feature_routers

    assert callable(getattr(new_feature_routers, "fingerprint", None))


def test_orm_models_are_never_given_unknown_columns():
    """Catch model constructors and attributes that reference unmapped columns."""
    import models

    mapped = {
        name: cls for name, cls in vars(models).items()
        if isinstance(cls, type) and hasattr(cls, "__mapper__")
    }
    problems = []
    for path in glob.glob(os.path.join(ROOT, "**", "*.py"), recursive=True):
        rel = os.path.relpath(path, ROOT).replace(os.sep, "/")
        if _SKIP.search(rel) or "test_venv" in rel or rel.startswith("."):
            continue
        try:
            with open(path, encoding="utf-8", errors="ignore") as handle:
                tree = ast.parse(handle.read())
        except SyntaxError:
            continue
        local = {node.name for node in ast.walk(tree) if isinstance(node, ast.ClassDef)}
        foreign = {
            (alias.asname or alias.name)
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module not in (None, "models")
            for alias in node.names
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                cls = mapped.get(node.func.id)
                if cls is not None and node.func.id not in local | foreign:
                    for keyword in node.keywords:
                        if keyword.arg and keyword.arg not in cls.__mapper__.attrs.keys():
                            problems.append(f"{rel}:{node.lineno} {node.func.id}({keyword.arg}=...)")
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                cls = mapped.get(node.value.id)
                if (
                    cls is not None
                    and node.value.id not in local | foreign
                    and not node.attr.startswith("_")
                    and not hasattr(cls, node.attr)
                ):
                    problems.append(f"{rel}:{node.lineno} {node.value.id}.{node.attr}")
    assert not problems, "Unknown ORM columns referenced:\n" + "\n".join(sorted(problems))


def test_multi_action_steps_are_converted_from_stored_fields_to_values():
    from agentic.drafts import _steps_for_submission

    stored = [{
        "step_index": 1,
        "workflow": "create_product",
        "fields": [{"key": "product_name", "value": "Mango"}, {"key": "unit_price", "value": "80"}],
        "items": None,
    }]
    result = _steps_for_submission(stored)
    assert result[0]["values"] == {"product_name": "Mango", "unit_price": "80"}
    assert result[0]["workflow"] == "create_product"
    already = [{"workflow": "create_expense", "values": {"category": "Fuel", "amount": "5"}}]
    assert _steps_for_submission(already) == already


def test_cors_preflight_allows_idempotency_headers_and_patch():
    from app import api

    client = TestClient(api)
    response = client.options(
        "/api/khata/sync",
        headers={
            "Origin": CORS_ORIGIN,
            "Access-Control-Request-Method": "PATCH",
            "Access-Control-Request-Headers": "authorization,idempotency-key,x-idempotency-key,content-type",
        },
    )
    assert response.status_code == 200, response.text
    assert "PATCH" in response.headers["access-control-allow-methods"]
    allowed = response.headers["access-control-allow-headers"].lower()
    assert "idempotency-key" in allowed and "x-idempotency-key" in allowed
