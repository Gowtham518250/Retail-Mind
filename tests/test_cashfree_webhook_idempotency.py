"""Cashfree webhook replay and event-key regression tests."""
import os

os.environ.setdefault(
    "SECRET_KEY",
    "cashfree-webhook-test-secret-key-at-least-32-characters",
)

from subscription_billing import _cashfree_subscription_webhook_event_key


def test_cashfree_event_key_uses_provider_event_id_and_event_type():
    payload = {"event_id": "evt_123", "data": {"subscription_id": "sub_1"}}
    first = _cashfree_subscription_webhook_event_key(
        payload, "SUBSCRIPTION_STATUS_CHANGED", b'{"event_id":"evt_123"}'
    )
    replay = _cashfree_subscription_webhook_event_key(
        payload, "SUBSCRIPTION_STATUS_CHANGED", b'{"event_id":"evt_123"}'
    )
    different_event = _cashfree_subscription_webhook_event_key(
        payload, "SUBSCRIPTION_PAYMENT_SUCCESS", b'{"event_id":"evt_123"}'
    )

    assert first == replay
    assert first != different_event
    assert len(first) == 64


def test_cashfree_event_key_uses_payment_attempt_id_when_event_id_missing():
    payload = {
        "type": "SUBSCRIPTION_PAYMENT_SUCCESS",
        "data": {
            "payment_details": {"cf_payment_id": "cf_payment_attempt_42"},
            "subscription_details": {"subscription_id": "sub_1"},
        },
    }
    first = _cashfree_subscription_webhook_event_key(
        payload, "SUBSCRIPTION_PAYMENT_SUCCESS", b'{"attempt":42}'
    )
    retry = _cashfree_subscription_webhook_event_key(
        payload, "SUBSCRIPTION_PAYMENT_SUCCESS", b'{"different-format":true}'
    )
    assert first == retry


def test_cashfree_event_key_falls_back_to_exact_signed_body_digest():
    payload = {
        "type": "SUBSCRIPTION_STATUS_CHANGED",
        "data": {"subscription_details": {"subscription_id": "sub_1"}},
    }
    body = b'{"type":"SUBSCRIPTION_STATUS_CHANGED","data":{"subscription_id":"sub_1"}}'
    assert _cashfree_subscription_webhook_event_key(
        payload, "SUBSCRIPTION_STATUS_CHANGED", body
    ) == _cashfree_subscription_webhook_event_key(
        payload, "SUBSCRIPTION_STATUS_CHANGED", body
    )
    assert _cashfree_subscription_webhook_event_key(
        payload, "SUBSCRIPTION_STATUS_CHANGED", body
    ) != _cashfree_subscription_webhook_event_key(
        payload, "SUBSCRIPTION_STATUS_CHANGED", body + b" "
    )


def test_cashfree_webhook_does_not_use_untrusted_idempotency_header():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "subscription_billing.py").read_text()
    route = source[source.index('@router.post("/api/billing/cashfree/webhook")'):]
    assert 'request.headers.get("x-idempotency-key")' not in route
    assert "_cashfree_subscription_webhook_event_key(payload, event_type, raw)" in route
    assert "ON CONFLICT(event_key) DO NOTHING RETURNING id" in route



def test_cashfree_webhook_secret_prefers_override_and_falls_back_to_api_secret(monkeypatch):
    from subscription_billing import _cashfree_webhook_signing_secret

    monkeypatch.setenv("CASHFREE_SECRET_KEY", "merchant-api-secret")
    monkeypatch.delenv("CASHFREE_WEBHOOK_SECRET", raising=False)
    assert _cashfree_webhook_signing_secret() == "merchant-api-secret"

    monkeypatch.setenv("CASHFREE_WEBHOOK_SECRET", "dedicated-webhook-secret")
    assert _cashfree_webhook_signing_secret() == "dedicated-webhook-secret"

    monkeypatch.delenv("CASHFREE_SECRET_KEY", raising=False)
    monkeypatch.setenv("CASHFREE_WEBHOOK_SECRET", "  ")
    assert _cashfree_webhook_signing_secret() == ""
