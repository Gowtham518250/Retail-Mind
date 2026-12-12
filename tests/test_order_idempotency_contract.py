def test_online_order_models_and_schemas_have_idempotency_key():
    from models import OnlineOrder
    from online_store import PlaceOrder, GuestOrder

    assert hasattr(OnlineOrder, "idempotency_key")
    assert "idempotency_key" in PlaceOrder.model_fields
    assert "idempotency_key" in GuestOrder.model_fields
    index_names = {index.name for index in OnlineOrder.__table__.indexes}
    assert "uq_online_order_request_idempotency" in index_names
    assert "uq_online_order_shop_payment_key" in index_names



def test_online_order_payment_state_and_request_contract():
    from models import OnlineOrder
    from online_store import GuestOrder, PlaceOrder, router

    assert hasattr(OnlineOrder, "payment_method")
    assert hasattr(OnlineOrder, "payment_status")
    assert hasattr(OnlineOrder, "payment_reference")
    assert hasattr(OnlineOrder, "payment_detection_key")
    assert PlaceOrder.model_fields["payment_method"].default == "COD"
    assert GuestOrder.model_fields["payment_method"].default == "COD"

    routes = {
        getattr(route, "path", "")
        for route in router.routes
    }
    assert "/store/owner/orders/match-notification-payment" in routes


def test_payment_notification_match_requires_reference_confidence_and_idempotency():
    import pytest
    from pydantic import ValidationError
    from online_store import PaymentNotificationMatch

    valid = PaymentNotificationMatch(
        amount=125.00,
        payment_reference="UTR12345",
        idempotency_key="payment-event-fingerprint",
        confidence_score=0.95,
        decision="CONFIRMED",
    )
    assert valid.amount == 125.00
    assert valid.confidence_score == 0.95

    with pytest.raises(ValidationError):
        PaymentNotificationMatch(
            amount=125.00,
            payment_reference="x",
            idempotency_key="short",
            confidence_score=0.95,
            decision="CONFIRMED",
        )



def test_cod_delivery_records_payment_in_the_delivery_transaction():
    import inspect
    from online_store import update_order_status

    source = inspect.getsource(update_order_status)
    assert 'payment_method="CASH"' in source
    assert "commit_transaction=False" in source
    assert "pending_payment_events.extend(payment_result.get(\"events\", []))" in source
    assert "cod_payment_key" in source


def test_payment_notification_match_serializes_shop_and_rejects_reused_reference():
    import inspect

    from online_store import match_online_order_payment_from_notification

    source = inspect.getsource(match_online_order_payment_from_notification)
    # Serialize owner-shop reconciliation so different orders cannot race a reused ref.
    assert "db.query(User.id)" in source
    assert ".with_for_update()" in source
    assert "OnlineOrder.payment_reference == reference" in source
    assert "OnlineOrder.id != order.id" in source
    assert "This transaction reference was already recorded on another order." in source
    assert '"requires_manual_review": True' in source


def test_notification_match_source_is_persisted_and_exposed():
    import inspect

    from models import OnlineOrder
    from online_store import match_online_order_payment_from_notification

    assert hasattr(OnlineOrder, "payment_confirmation_source")
    source = inspect.getsource(match_online_order_payment_from_notification)
    assert 'order.payment_confirmation_source = "OWNER_DEVICE_NOTIFICATION_MATCH"' in source
    assert '"payment_confirmation_source": order.payment_confirmation_source' in source


def test_online_order_request_fingerprint_rejects_changed_checkout_intent():
    from online_store import _online_order_request_fingerprint

    common = {
        "shop_id": 7,
        "customer_id": 42,
        "items": [{"product_id": 101, "quantity": 2}, {"product_id": 102, "quantity": 1}],
        "delivery_address": "12 Main Road",
        "fulfillment_method": "DELIVERY",
        "coupon_code": "SAVE10",
        "payment_method": "COD",
    }
    original = _online_order_request_fingerprint(**common)
    reordered = _online_order_request_fingerprint(**{**common, "items": list(reversed(common["items"]))})
    assert original == reordered
    assert original != _online_order_request_fingerprint(
        **{**common, "items": [{"product_id": 101, "quantity": 3}, {"product_id": 102, "quantity": 1}]}
    )
    assert original != _online_order_request_fingerprint(**{**common, "delivery_address": "13 Main Road"})
    assert original != _online_order_request_fingerprint(**{**common, "payment_method": "UPI"})
    assert original != _online_order_request_fingerprint(**{**common, "coupon_code": "SAVE20"})


def test_guest_order_fingerprint_is_bound_to_phone_and_customer_name():
    from online_store import _online_order_request_fingerprint

    common = {
        "shop_id": 7,
        "phone": "9876543210",
        "customer_name": "Ravi Kumar",
        "items": [{"product_id": 101, "quantity": 1}],
        "delivery_address": "12 Main Road",
        "fulfillment_method": "DELIVERY",
        "coupon_code": None,
        "payment_method": "COD",
    }
    original = _online_order_request_fingerprint(**common)
    assert original == _online_order_request_fingerprint(**{**common, "customer_name": "  RAVI   KUMAR "})
    assert original != _online_order_request_fingerprint(**{**common, "phone": "9876543211"})
    assert original != _online_order_request_fingerprint(**{**common, "customer_name": "Different Customer"})


def test_online_order_replay_guard_compares_fingerprint_and_legacy_snapshot():
    import inspect
    from online_store import place_order, place_guest_order

    authenticated = inspect.getsource(place_order)
    guest = inspect.getsource(place_guest_order)
    assert "_online_order_request_fingerprint(" in authenticated
    assert "_online_order_replay_matches(existing_order, request_fingerprint)" in authenticated
    assert "idempotency_payload_hash=request_fingerprint" in authenticated
    assert "_online_order_request_fingerprint(" in guest
    assert "_online_order_replay_matches(" in guest
    assert "idempotency_payload_hash=request_fingerprint" in guest
    assert "except IntegrityError as e:" in guest
