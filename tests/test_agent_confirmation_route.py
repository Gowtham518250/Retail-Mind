"""Regression test for the agent action confirmation route."""
import os
import uuid

os.environ.setdefault("SECRET_KEY", "retail-mind-agent-ci-only-not-for-production")

from agentic import routes as routes_module


def test_agent_confirmation_route_calls_service_not_itself(monkeypatch):
    action_id = str(uuid.uuid4())
    calls = {}

    monkeypatch.setattr(routes_module, "resolve_shop_id", lambda _user: 123)
    monkeypatch.setattr(
        routes_module,
        "_require_agent_access",
        lambda _db, shop_id, feature: calls.update(access=(shop_id, feature)),
    )

    def fake_service(db, *, shop_id, current_user, action_id, supplied_preview_hash, worker_pin=None):
        calls["service"] = {
            "db": db,
            "shop_id": shop_id,
            "current_user": current_user,
            "action_id": action_id,
            "supplied_preview_hash": supplied_preview_hash,
            "worker_pin": worker_pin,
        }
        return {"success": True, "status": "COMPLETED"}

    monkeypatch.setattr(
        routes_module, "confirm_agent_action_service", fake_service
    )
    db = object()
    user = {"id": 123}
    request = routes_module.AgentConfirmRequest(preview_hash="a" * 64)

    result = routes_module.confirm_agent_action(
        action_id, request, current_user=user, db=db
    )

    assert result == {"success": True, "status": "COMPLETED"}
    assert calls["access"] == (123, "actions")
    assert calls["service"] == {
        "db": db,
        "shop_id": 123,
        "current_user": user,
        "action_id": action_id,
        "supplied_preview_hash": "a" * 64,
        "worker_pin": None,
    }

def test_cancel_of_expired_agent_preview_is_idempotent(monkeypatch):
    from types import SimpleNamespace

    action_id = str(uuid.uuid4())
    expired_action = SimpleNamespace(status="EXPIRED")

    class _Query:
        def filter(self, *_args, **_kwargs):
            return self

        def with_for_update(self):
            return self

        def first(self):
            return expired_action

    class _DB:
        def query(self, _model):
            return _Query()

    monkeypatch.setattr(routes_module, "resolve_shop_id", lambda _user: 123)

    result = routes_module.cancel_agent_action(
        action_id, current_user={"user_id": 123}, db=_DB()
    )

    assert result == {
        "success": True,
        "action_id": action_id,
        "status": "EXPIRED",
    }


def test_ai_invoice_audit_note_is_not_rejected_as_sql_injection():
    from security import sanitize_input

    action_id = "852049ef-b5c9-47c8-b80d-a90c8306fb3c"
    note = f"Created via Retail Mind AI assistant. Action {action_id}"

    assert sanitize_input(note, "notes") == note


def test_input_sanitizer_preserves_sql_words_punctuation_and_html_like_text():
    from security import sanitize_input

    values = (
        "name; DROP TABLE invoices",
        "SELECT * FROM invoices",
        "INSERT INTO invoices (invoice_number) VALUES ('x')",
        "comment -- hidden",
        "/* hidden comment */",
        "Select Gold Rice",
        "Update address",
        "shop; branch -- shelf",
        "onerror=display()",
    )
    for value in values:
        assert sanitize_input(value, "notes") == value
    assert sanitize_input("  Select Gold Rice  ", "product_name") == "Select Gold Rice"


def test_failed_invoice_validation_can_be_retried_without_duplicate_invoice(monkeypatch):
    from datetime import timedelta
    from types import SimpleNamespace

    import agentic.service as service
    import invoices_billing

    action_id = str(uuid.uuid4())
    preview = {"operation": "CREATE_INVOICE", "total_amount": 50.0}
    payload = {
        "invoice_number": "AIM-20261208-RETRYTEST",
        "customer_name": "Cash Customer",
        "customer_phone": None,
        "total_amount": "50.00",
        "tax": "0.00",
        "paid_amount": "0.00",
        "invoice_date": "2026-12-08",
        "due_date": "2026-12-08",
        "notes": f"Created via Retail Mind AI assistant. Action {action_id}",
        "line_items": [{
            "product_id": None,
            "stock_tracked": False,
            "product_name": "mangoes",
            "quantity": "2.000",
            "unit_price": "25.00",
            "discount_amount": "0.00",
        }],
    }
    action = SimpleNamespace(
        id=action_id,
        user_id=123,
        action_type="CREATE_INVOICE",
        status="FAILED",
        error_code="INVOICE_ROUTE_400",
        preview=preview,
        payload=payload,
        preview_hash="",
        expires_at=service._utcnow() + timedelta(minutes=10),
        started_at=service._utcnow(),
        updated_at=service._utcnow(),
        completed_at=None,
        result=None,
    )
    action.preview_hash = service._action_hash(
        action.id, action.user_id, action.preview, action.payload
    )

    class _Query:
        def filter(self, *_args, **_kwargs):
            return self

        def with_for_update(self):
            return self

        def first(self):
            return action

    class _DB:
        def __init__(self):
            self.commits = 0
            self.expirations = 0

        def query(self, _model):
            return _Query()

        def commit(self):
            self.commits += 1

        def expire_all(self):
            self.expirations += 1

    verified = {
        "success": True,
        "verified": True,
        "invoice_id": 77,
        "invoice_number": payload["invoice_number"],
        "total_amount": 50.0,
    }
    verify_calls = {"count": 0}

    def fake_verification(_db, *, shop_id, action):
        verify_calls["count"] += 1
        return None if verify_calls["count"] <= 2 else verified

    created = []
    monkeypatch.setattr(service, "_invoice_verification", fake_verification)
    monkeypatch.setattr(
        invoices_billing,
        "create_invoice",
        lambda data, db, current_user: created.append(data) or {"success": True},
    )

    result = service.confirm_invoice_action(
        _DB(),
        shop_id=123,
        current_user={"user_id": 123},
        action_id=action_id,
        supplied_preview_hash=action.preview_hash,
    )

    assert created, "The failed validation action should be retried"
    assert result["verified"] is True
    assert action.status == "COMPLETED"
