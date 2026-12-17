"""Focused contracts for Kafka domain events and owner notifications."""

import os

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql://postgres:postgres@localhost:5432/retail_mind_test",
)
os.environ.setdefault(
    "SECRET_KEY",
    "kafka-notification-test-secret-key-1234567890",
)

import pytest

from durable_sync import _safe_kafka_event_data, _KAFKA_NOTIFICATION_EVENT_TYPES
from notification_service import _notification_spec, _notification_key, process_domain_event
from notification_worker import _kafka_config, _retry_delay, _topics
from notification_worker import (
    _mark_outbox_consumed,
    _pending_outbox_query,
    _prune_outbox_history,
    _publish_outbox_batch,
)


def test_kafka_event_projection_excludes_personal_and_payment_reference_fields():
    event = {
        "event_id": "event-1",
        "type": "order.payment_confirmed",
        "shop_id": 44,
        "order_id": 123,
        "amount": 125.50,
        "payment_status": "PAID",
        "payment_method": "UPI",
        "payment_reference": "bank-ref-do-not-export",
        "customer_email": "private@example.com",
        "customer_phone": "9999999999",
        "source": "untrusted-free-form-source",
        "notes": "private notes",
        "reason": "free-form customer detail",
        "reference_id": "private-reference-42",
    }

    safe = _safe_kafka_event_data(event)

    assert safe == {
        "order_id": 123,
        "amount": 125.50,
        "payment_status": "PAID",
        "payment_method": "UPI",
    }
    assert "customer_email" not in safe
    assert "customer_phone" not in safe
    assert "payment_reference" not in safe
    assert "notes" not in safe
    assert "reason" not in safe
    assert "reference_id" not in safe


def test_inventory_projection_sanitizes_nested_product_changes():
    event = {
        "payload": {
            "product_id": 7,
            "current_stock": 2,
            "changes": [
                {
                    "product_id": 7,
                    "product_name": "Rice",
                    "new_stock": 2,
                    "quantity": 3,
                    "customer_phone": "9999999999",
                },
            ],
        },
        "email": "private@example.com",
    }

    safe = _safe_kafka_event_data(event)

    assert safe["product_id"] == 7
    assert safe["current_stock"] == 2
    assert safe["changes"] == [{
        "product_id": 7,
        "new_stock": 2,
        "quantity": 3,
    }]
    assert "email" not in safe
    assert "customer_phone" not in safe["changes"][0]


def test_only_explicit_notification_event_types_enter_kafka_outbox():
    assert {
        "order.created",
        "order.payment_confirmed",
        "invoice.created",
        "payment.updated",
        "inventory.changed",
    } <= _KAFKA_NOTIFICATION_EVENT_TYPES
    assert "customer.password_reset" not in _KAFKA_NOTIFICATION_EVENT_TYPES


def test_new_order_event_maps_to_owner_notification():
    specs = _notification_spec({
        "event_type": "order.created",
        "data": {
            "order_id": 123,
            "total_amount": 425.5,
            "status": "PENDING",
        },
    })

    assert len(specs) == 1
    assert specs[0]["notification_type"] == "NEW_ORDER"
    assert specs[0]["subject_type"] == "ORDER"
    assert specs[0]["subject_id"] == 123
    assert "123" in specs[0]["body"]
    assert "₹425.50" in specs[0]["body"]


def test_order_payment_event_maps_to_payment_notification():
    specs = _notification_spec({
        "event_type": "order.payment_confirmed",
        "data": {
            "order_id": 123,
            "amount": 90,
            "payment_method": "UPI",
        },
    })

    assert len(specs) == 1
    assert specs[0]["notification_type"] == "PAYMENT_RECEIVED"
    assert specs[0]["data"]["payment_method"] == "UPI"


def test_initial_invoice_payment_event_contains_notification_fields():
    from types import SimpleNamespace

    from invoices_billing import _initial_invoice_payment_sync_event

    invoice = SimpleNamespace(
        id=91,
        invoice_number="INV-91",
        paid_amount=125.0,
        payment_status="PARTIAL",
    )
    payment = SimpleNamespace(
        amount=125.0,
        payment_method="CASH",
        source="OWNER_RECORDED",
        verification_status="OWNER_RECORDED",
    )

    event = _initial_invoice_payment_sync_event(
        shop_id=12,
        invoice=invoice,
        payment=payment,
    )

    assert event["type"] == "payment.updated"
    assert event["shop_id"] == 12
    assert event["invoice_id"] == 91
    assert event["amount"] == 125.0
    assert event["paid_amount"] == 125.0
    assert event["payment_status"] == "PARTIAL"


def test_invoice_payment_event_requires_paid_or_partial_status():
    ignored = _notification_spec({
        "event_type": "payment.updated",
        "data": {"invoice_id": 55, "payment_status": "UNPAID", "amount": 0},
    })
    notified = _notification_spec({
        "event_type": "payment.updated",
        "data": {
            "invoice_id": 55,
            "invoice_number": "INV-55",
            "payment_status": "PARTIAL",
            "amount": 40,
            "paid_amount": 180,
        },
    })

    assert ignored == []
    assert notified[0]["notification_type"] == "INVOICE_PAYMENT"
    assert notified[0]["subject_id"] == 55
    assert "₹180.00" in notified[0]["body"]
    assert "₹40.00" not in notified[0]["body"]


def test_kafka_consumer_does_not_block_on_firebase_delivery():
    import inspect

    from notification_worker import (
        _process_message,
        run_consumer,
        run_push_dispatcher,
    )

    assert "_dispatch_pending_pushes" not in inspect.getsource(_process_message)
    assert "_dispatch_pending_pushes" not in inspect.getsource(run_consumer)
    assert "_dispatch_pending_pushes" in inspect.getsource(run_push_dispatcher)


def test_in_app_notification_model_has_durable_push_retry_state():
    from models import InAppNotification

    columns = set(InAppNotification.__table__.columns.keys())
    assert {
        "dedupe_key",
        "push_attempts",
        "push_next_attempt_at",
        "push_sent_at",
        "push_dead_lettered_at",
        "push_last_error",
        "read_at",
        "is_resolved",
    } <= columns


def _notification_session():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from db import Base
    from models import InAppNotification, Product, User

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(
        bind=engine,
        tables=[User.__table__, Product.__table__, InAppNotification.__table__],
    )
    session = sessionmaker(bind=engine)()
    owner = User(
        user_name="notification-test-owner",
        email="notification-test-owner@example.com",
        password="hashed",
        user_type="OWNER",
        is_active=True,
    )
    session.add(owner)
    session.commit()
    session.refresh(owner)
    return engine, session, owner


def test_notification_consumer_rejects_unsupported_event_versions():
    from datetime import datetime, timezone

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from db import Base
    from models import InAppNotification, User

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(
        bind=engine,
        tables=[User.__table__, InAppNotification.__table__],
    )
    db = sessionmaker(bind=engine)()
    owner = User(
        user_name="version-test-owner",
        email="version-test-owner@example.com",
        password="hashed",
        user_type="OWNER",
        is_active=True,
    )
    db.add(owner)
    db.commit()
    db.refresh(owner)
    try:
        with pytest.raises(ValueError, match="Unsupported Kafka notification event version"):
            process_domain_event(db, {
                "event_id": "future-event",
                "event_type": "order.created",
                "shop_id": owner.id,
                "version": 2,
                "data": {"order_id": 5},
            })
    finally:
        db.close()
        engine.dispose()


def test_notification_consumer_is_idempotent_and_shop_scoped():
    from models import InAppNotification

    engine, db, owner = _notification_session()
    event = {
        "event_id": "order-event-0001",
        "event_type": "order.created",
        "shop_id": owner.id,
        "data": {"order_id": 123, "total_amount": 250, "status": "PENDING"},
    }
    try:
        first = process_domain_event(db, event)
        db.commit()
        replay = process_domain_event(db, event)
        db.commit()

        assert len(first) == 1
        assert replay == []
        assert db.query(InAppNotification).filter(
            InAppNotification.shop_id == owner.id
        ).count() == 1

        foreign_event = {
            "event_id": "foreign-event-0001",
            "event_type": "order.created",
            "shop_id": owner.id + 999,
            "data": {"order_id": 999, "total_amount": 1, "status": "PENDING"},
        }
        assert process_domain_event(db, foreign_event) == []
        db.commit()
        assert db.query(InAppNotification).filter(
            InAppNotification.shop_id == owner.id
        ).count() == 1
    finally:
        db.close()
        engine.dispose()


def test_low_stock_notification_dedupes_and_resolves_after_restock():
    from models import InAppNotification, Product

    engine, db, owner = _notification_session()
    product = Product(
        user_id=owner.id,
        product_name="Milk",
        sku="MILK-1",
        current_stock=1,
        min_stock=2,
        unit_price=10,
    )
    db.add(product)
    db.commit()
    db.refresh(product)

    def event(event_id):
        return {
            "event_id": event_id,
            "event_type": "inventory.changed",
            "shop_id": owner.id,
            "data": {"product_id": product.id},
        }

    try:
        first = process_domain_event(db, event("stock-event-0001"))
        db.commit()
        repeated = process_domain_event(db, event("stock-event-0002"))
        db.commit()

        assert len(first) == 1
        assert first[0].notification_type == "LOW_STOCK"
        assert repeated == []
        alert = db.query(InAppNotification).filter(
            InAppNotification.shop_id == owner.id,
            InAppNotification.notification_type == "LOW_STOCK",
        ).one()
        assert alert.is_resolved is False

        product.current_stock = 5
        db.commit()
        resolved_events = process_domain_event(db, event("stock-event-0003"))
        db.commit()

        assert resolved_events == []
        db.refresh(alert)
        assert alert.is_resolved is True
        assert db.query(InAppNotification).filter(
            InAppNotification.shop_id == owner.id,
            InAppNotification.notification_type == "LOW_STOCK",
        ).count() == 1
    finally:
        db.close()
        engine.dispose()


def test_notification_dedupe_key_distinguishes_products_in_one_inventory_event():
    first = _notification_key("event-1", "LOW_STOCK", 7)
    second = _notification_key("event-1", "LOW_STOCK", 8)
    assert first != second
    assert len(first) <= 190


def test_kafka_config_requires_bootstrap_servers(monkeypatch):
    monkeypatch.delenv("KAFKA_BOOTSTRAP_SERVERS", raising=False)
    with pytest.raises(RuntimeError, match="KAFKA_BOOTSTRAP_SERVERS"):
        _kafka_config()


def test_kafka_config_supports_sasl_ssl_scram(monkeypatch):
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "broker.example:9092")
    monkeypatch.setenv("KAFKA_SECURITY_PROTOCOL", "SASL_SSL")
    monkeypatch.setenv("KAFKA_SASL_MECHANISM", "SCRAM-SHA-512")
    monkeypatch.setenv("KAFKA_SASL_USERNAME", "retailmind")
    monkeypatch.setenv("KAFKA_SASL_PASSWORD", "test-only-password")

    config = _kafka_config(consumer_group="test-group")

    assert config["bootstrap.servers"] == "broker.example:9092"
    assert config["security.protocol"] == "SASL_SSL"
    assert config["sasl.mechanism"] == "SCRAM-SHA-512"
    assert config["enable.auto.commit"] is False
    assert config["enable.auto.offset.store"] is False
    assert config["group.id"] == "test-group"


def test_kafka_aws_runtime_does_not_default_to_plaintext(monkeypatch):
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "broker.example:9092")
    monkeypatch.setenv("AWS_EXECUTION_ENV", "AWS_ECS_FARGATE")
    monkeypatch.delenv("KAFKA_SECURITY_PROTOCOL", raising=False)
    monkeypatch.delenv("KAFKA_SASL_USERNAME", raising=False)
    monkeypatch.delenv("KAFKA_SASL_PASSWORD", raising=False)

    with pytest.raises(RuntimeError, match="username and password"):
        _kafka_config()


def test_kafka_aws_runtime_rejects_explicit_plaintext(monkeypatch):
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "broker.example:9092")
    monkeypatch.setenv("AWS_EXECUTION_ENV", "AWS_ECS_FARGATE")
    monkeypatch.setenv("KAFKA_SECURITY_PROTOCOL", "PLAINTEXT")
    monkeypatch.delenv("KAFKA_ALLOW_INSECURE", raising=False)

    with pytest.raises(RuntimeError, match="Unencrypted Kafka"):
        _kafka_config()


def test_kafka_config_rejects_sasl_without_both_credentials(monkeypatch):
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "broker.example:9092")
    monkeypatch.setenv("KAFKA_SECURITY_PROTOCOL", "SASL_SSL")
    monkeypatch.setenv("KAFKA_SASL_USERNAME", "retailmind")
    monkeypatch.delenv("KAFKA_SASL_PASSWORD", raising=False)

    with pytest.raises(RuntimeError, match="username and password"):
        _kafka_config()


def test_relay_republishes_only_stale_unconsumed_events(monkeypatch):
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from db import Base
    from models import DomainEventOutbox

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine, tables=[DomainEventOutbox.__table__])
    db = sessionmaker(bind=engine)()
    now = datetime.now(timezone.utc)
    monkeypatch.setenv("KAFKA_OUTBOX_UNCONSUMED_REPUBLISH_SECONDS", "900")

    db.add_all([
        DomainEventOutbox(
            event_id="recently-published",
            shop_id=1,
            event_type="order.created",
            payload={},
            available_at=now - timedelta(hours=1),
            published_at=now - timedelta(minutes=5),
        ),
        DomainEventOutbox(
            event_id="later-same-shop",
            shop_id=1,
            event_type="payment.updated",
            payload={},
            available_at=now,
        ),
        DomainEventOutbox(
            event_id="stale-published",
            shop_id=2,
            event_type="invoice.created",
            payload={},
            available_at=now - timedelta(hours=1),
            published_at=now - timedelta(minutes=30),
        ),
        DomainEventOutbox(
            event_id="never-published",
            shop_id=3,
            event_type="order.created",
            payload={},
            available_at=now,
        ),
    ])
    db.commit()

    try:
        eligible = _pending_outbox_query(db, now).order_by(
            DomainEventOutbox.id
        ).all()
        assert [row.event_id for row in eligible] == [
            "stale-published",
            "never-published",
        ]
    finally:
        db.close()
        engine.dispose()


def test_malformed_kafka_event_can_be_matched_to_outbox_by_header():
    from notification_worker import _message_event_id

    class FakeMessage:
        def value(self):
            return b"{not-valid-json"

        def headers(self):
            return [("event_id", b"stable-event-123")]

    assert _message_event_id(FakeMessage()) == "stable-event-123"


def test_event_id_from_valid_json_takes_precedence_over_header():
    from notification_worker import _message_event_id

    class FakeMessage:
        def value(self):
            return b'{"event_id":"json-event-123"}'

        def headers(self):
            return [("event_id", b"header-event-456")]

    assert _message_event_id(FakeMessage()) == "json-event-123"


def test_consumer_ack_is_persisted_and_idempotent():
    from datetime import datetime, timezone

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from db import Base
    from models import DomainEventOutbox

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine, tables=[DomainEventOutbox.__table__])
    db = sessionmaker(bind=engine)()
    db.add(DomainEventOutbox(
        event_id="consumer-ack-event",
        shop_id=17,
        event_type="order.created",
        payload={},
    ))
    db.commit()

    try:
        assert _mark_outbox_consumed(db, "consumer-ack-event") is True
        first_ack = db.query(DomainEventOutbox).filter_by(
            event_id="consumer-ack-event"
        ).one().consumed_at
        db.commit()

        assert first_ack is not None
        assert _mark_outbox_consumed(db, "consumer-ack-event") is True
        db.commit()
        second_ack = db.query(DomainEventOutbox).filter_by(
            event_id="consumer-ack-event"
        ).one().consumed_at

        assert second_ack == first_ack
        assert _mark_outbox_consumed(db, "missing-event") is False
    finally:
        db.close()
        engine.dispose()


def test_outbox_retention_keeps_published_events_until_consumed(monkeypatch):
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from db import Base
    from models import DomainEventOutbox, InAppNotification, User

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(
        bind=engine,
        tables=[User.__table__, DomainEventOutbox.__table__, InAppNotification.__table__],
    )
    db = sessionmaker(bind=engine)()
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=60)
    monkeypatch.setattr("notification_worker._NEXT_OUTBOX_PRUNE_AT", 0.0)
    monkeypatch.setenv("KAFKA_OUTBOX_CONSUMED_RETENTION_DAYS", "30")
    monkeypatch.setenv("KAFKA_OUTBOX_DLQ_RETENTION_DAYS", "30")

    unconsumed = DomainEventOutbox(
        event_id="published-not-consumed",
        shop_id=1,
        event_type="order.created",
        payload={},
        available_at=old,
        published_at=old,
        consumed_at=None,
    )
    consumed = DomainEventOutbox(
        event_id="consumed-old-event",
        shop_id=1,
        event_type="invoice.created",
        payload={},
        available_at=old,
        published_at=old,
        consumed_at=old,
    )
    dead_lettered = DomainEventOutbox(
        event_id="dead-letter-old-event",
        shop_id=1,
        event_type="payment.updated",
        payload={},
        available_at=old,
        dead_lettered_at=old,
    )
    db.add_all([unconsumed, consumed, dead_lettered])
    db.commit()

    try:
        _prune_outbox_history(db, now)
        db.commit()
        remaining = {
            row.event_id for row in db.query(DomainEventOutbox).all()
        }
        assert remaining == {"published-not-consumed"}
    finally:
        db.close()
        engine.dispose()


def test_outbox_publisher_flushes_batch_once_and_checks_each_ack():
    class FakeProducer:
        def __init__(self):
            self.messages = []
            self.flush_calls = 0

        def produce(self, topic, key, value, on_delivery, headers=None):
            self.messages.append((topic, key, value, headers, on_delivery))

        def flush(self, timeout):
            self.flush_calls += 1
            for _topic, _key, _value, _headers, callback in self.messages:
                callback(None, object())
            return 0

    class Event:
        def __init__(self, event_id, shop_id):
            self.event_id = event_id
            self.shop_id = shop_id
            self.payload = {"event_id": event_id}

    producer = FakeProducer()
    results = _publish_outbox_batch(
        producer,
        topic="domain-events",
        rows=[Event("event-1", 11), Event("event-2", 12)],
    )

    assert producer.flush_calls == 1
    assert [message[0] for message in producer.messages] == [
        "domain-events",
        "domain-events",
    ]
    assert [message[1] for message in producer.messages] == ["11", "12"]
    assert [message[3] for message in producer.messages] == [
        [("event_id", b"event-1")],
        [("event_id", b"event-2")],
    ]
    assert results == {"event-1": None, "event-2": None}


def test_parallel_relay_claims_only_oldest_pending_event_per_shop():
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from db import Base
    from models import DomainEventOutbox

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine, tables=[DomainEventOutbox.__table__])
    db = sessionmaker(bind=engine)()
    now = datetime.now(timezone.utc)

    db.add_all([
        DomainEventOutbox(
            event_id="shop-1-event-1",
            shop_id=1,
            event_type="invoice.created",
            payload={},
            available_at=now,
        ),
        DomainEventOutbox(
            event_id="shop-1-event-2",
            shop_id=1,
            event_type="payment.updated",
            payload={},
            available_at=now,
        ),
        DomainEventOutbox(
            event_id="shop-2-event-1",
            shop_id=2,
            event_type="order.created",
            payload={},
            available_at=now,
        ),
    ])
    db.commit()

    try:
        claimed = _pending_outbox_query(db, now).order_by(DomainEventOutbox.id).all()
        assert [row.event_id for row in claimed] == [
            "shop-1-event-1",
            "shop-2-event-1",
        ]
    finally:
        db.close()
        engine.dispose()


def test_kafka_backoff_is_bounded_and_topics_are_distinct(monkeypatch):
    assert _retry_delay(1) == 5
    assert _retry_delay(2) == 10
    assert _retry_delay(100) == 3600

    monkeypatch.setenv("KAFKA_NOTIFICATION_TOPIC", "events-v1")
    monkeypatch.setenv("KAFKA_NOTIFICATION_DLQ_TOPIC", "events-dlq-v1")
    assert _topics() == ("events-v1", "events-dlq-v1")
    monkeypatch.setenv("KAFKA_NOTIFICATION_DLQ_TOPIC", "events-v1")
    with pytest.raises(RuntimeError, match="distinct"):
        _topics()

def test_manual_invoice_initial_payment_reaches_notification_projection():
    """The create_invoice payment event must survive the Kafka allowlist."""
    from types import SimpleNamespace

    import inspect
    from invoices_billing import create_invoice, _initial_invoice_payment_sync_event

    # Guard the real manual-invoice route, not only the event helper in isolation.
    assert "_initial_invoice_payment_sync_event(" in inspect.getsource(create_invoice)

    invoice = SimpleNamespace(
        id=92,
        invoice_number="INV-92",
        paid_amount=125.0,
        payment_status="PARTIAL",
    )
    payment = SimpleNamespace(
        amount=125.0,
        payment_method="CASH",
        source="MANUAL_ENTRY",
        verification_status="OWNER_RECORDED",
    )

    event = _initial_invoice_payment_sync_event(
        shop_id=12,
        invoice=invoice,
        payment=payment,
    )
    projected = _safe_kafka_event_data(event)
    specs = _notification_spec({
        "event_type": event["type"],
        "data": projected,
    })

    assert projected["payment_status"] == "PARTIAL"
    assert len(specs) == 1
    assert specs[0]["notification_type"] == "INVOICE_PAYMENT"
    assert specs[0]["data"]["payment_status"] == "PARTIAL"
    assert "₹125.00" in specs[0]["body"]


def test_guest_checkout_does_not_send_firebase_push_inline():
    """Guest pushes must come only from the durable notification push worker."""
    import ast
    from pathlib import Path

    source_path = Path(__file__).resolve().parents[1] / "online_store.py"
    module = ast.parse(source_path.read_text(encoding="utf-8"))
    handler = next(
        node for node in module.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "place_guest_order"
    )

    def dotted_name(node):
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            parent = dotted_name(node.value)
            return f"{parent}.{node.attr}" if parent else node.attr
        return ""

    direct_push_calls = [
        dotted_name(node.func)
        for node in ast.walk(handler)
        if isinstance(node, ast.Call)
        and dotted_name(node.func).rsplit(".", 1)[-1]
        in {"send", "send_multicast", "send_each_for_multicast"}
    ]

    assert direct_push_calls == []
    assert any(
        isinstance(node, ast.Call) and dotted_name(node.func) == "append_sync_event"
        for node in ast.walk(handler)
    )
    assert any(
        isinstance(node, ast.Call) and dotted_name(node.func) == "publish_realtime_event"
        for node in ast.walk(handler)
    )
