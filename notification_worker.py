"""Dedicated Kafka relay and notification-consumer process for Retail Mind.

Run as separate long-lived worker processes:
  python notification_worker.py relay
  python notification_worker.py consume

The API process only writes the transactional outbox. Kafka is never called in
the request transaction, so broker downtime cannot break checkout or billing.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import socket
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import or_
from sqlalchemy.orm import Session, aliased

from aws_runtime_config import load_aws_runtime_parameters

load_aws_runtime_parameters()

from db import SessionLocal
from models import DomainEventOutbox, InAppNotification, User
from notification_service import process_domain_event


logging.basicConfig(
    level=os.getenv("KAFKA_WORKER_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("retail_mind.kafka_notifications")

RUNNING = True
_NEXT_OUTBOX_PRUNE_AT = 0.0


def _prune_outbox_history(db: Session, now: datetime) -> None:
    """Bound outbox table growth while retaining a useful retry/DLQ audit window."""
    global _NEXT_OUTBOX_PRUNE_AT
    monotonic_now = time.monotonic()
    if monotonic_now < _NEXT_OUTBOX_PRUNE_AT:
        return
    _NEXT_OUTBOX_PRUNE_AT = monotonic_now + 3600

    consumed_cutoff = now - timedelta(days=_bounded_int(
        "KAFKA_OUTBOX_CONSUMED_RETENTION_DAYS", 30, 1, 365
    ))
    dead_letter_cutoff = now - timedelta(days=_bounded_int(
        "KAFKA_OUTBOX_DLQ_RETENTION_DAYS", 30, 7, 365
    ))

    # Keep every published-but-unconsumed event in PostgreSQL. Broker ACK does
    # not prove that the notification consumer committed its DB transaction.
    consumed_ids = [
        int(row[0]) for row in (
            db.query(DomainEventOutbox.id)
            .filter(DomainEventOutbox.consumed_at < consumed_cutoff)
            .order_by(DomainEventOutbox.id.asc())
            .limit(500)
            .all()
        )
    ]
    if consumed_ids:
        db.query(DomainEventOutbox).filter(
            DomainEventOutbox.id.in_(consumed_ids)
        ).delete(synchronize_session=False)

    dead_letter_ids = [
        int(row[0]) for row in (
            db.query(DomainEventOutbox.id)
            .filter(DomainEventOutbox.dead_lettered_at < dead_letter_cutoff)
            .order_by(DomainEventOutbox.id.asc())
            .limit(500)
            .all()
        )
    ]
    if dead_letter_ids:
        db.query(DomainEventOutbox).filter(
            DomainEventOutbox.id.in_(dead_letter_ids)
        ).delete(synchronize_session=False)

    # Keep unread notifications indefinitely. Read records older than the
    # retention window are removed in small batches to bound table growth.
    notification_cutoff = now - timedelta(days=_bounded_int(
        "NOTIFICATION_RETENTION_DAYS", 365, 30, 3650
    ))
    old_notification_ids = [
        int(row[0]) for row in (
            db.query(InAppNotification.id)
            .filter(
                InAppNotification.read_at.isnot(None),
                InAppNotification.created_at < notification_cutoff,
            )
            .order_by(InAppNotification.id.asc())
            .limit(500)
            .all()
        )
    ]
    if old_notification_ids:
        db.query(InAppNotification).filter(
            InAppNotification.id.in_(old_notification_ids)
        ).delete(synchronize_session=False)


def _stop(_signal_number, _frame):
    global RUNNING
    RUNNING = False


signal.signal(signal.SIGTERM, _stop)
signal.signal(signal.SIGINT, _stop)


def _bounded_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        logger.warning("Invalid %s; using the default value", name)
        value = default
    return max(minimum, min(maximum, value))


def _kafka_config(*, consumer_group: str | None = None) -> dict[str, Any]:
    bootstrap_servers = (os.getenv("KAFKA_BOOTSTRAP_SERVERS") or "").strip()
    if not bootstrap_servers:
        raise RuntimeError("KAFKA_BOOTSTRAP_SERVERS must be configured for the Kafka worker.")

    username = (os.getenv("KAFKA_SASL_USERNAME") or "").strip()
    password = (os.getenv("KAFKA_SASL_PASSWORD") or "").strip()
    aws_runtime = (
        Path("/opt/elasticbeanstalk").exists()
        or bool((os.getenv("AWS_EXECUTION_ENV") or "").strip())
        or (os.getenv("ENVIRONMENT") or "").strip().lower() in {"prod", "production"}
    )
    default_protocol = (
        "SASL_SSL" if username or password or aws_runtime else "PLAINTEXT"
    )
    security_protocol = (
        os.getenv("KAFKA_SECURITY_PROTOCOL", default_protocol).strip().upper()
    )

    if security_protocol not in {"PLAINTEXT", "SSL", "SASL_PLAINTEXT", "SASL_SSL"}:
        raise RuntimeError("KAFKA_SECURITY_PROTOCOL is not supported.")
    if (
        aws_runtime
        and security_protocol in {"PLAINTEXT", "SASL_PLAINTEXT"}
        and (os.getenv("KAFKA_ALLOW_INSECURE") or "").strip().lower() != "true"
    ):
        raise RuntimeError(
            "Unencrypted Kafka transport is disabled in AWS runtimes; use TLS/SASL_SSL."
        )

    config: dict[str, Any] = {
        "bootstrap.servers": bootstrap_servers,
        "client.id": f"retail-mind-{socket.gethostname()}",
        "security.protocol": security_protocol,
        "socket.timeout.ms": 30000,
        "request.timeout.ms": 30000,
    }

    if security_protocol.startswith("SASL_"):
        mechanism = (os.getenv("KAFKA_SASL_MECHANISM") or "PLAIN").strip().upper()
        if mechanism not in {"PLAIN", "SCRAM-SHA-256", "SCRAM-SHA-512"}:
            raise RuntimeError(
                "KAFKA_SASL_MECHANISM must be PLAIN, SCRAM-SHA-256, or SCRAM-SHA-512."
            )
        if not username or not password:
            raise RuntimeError("Kafka SASL username and password are both required.")
        config.update({
            "sasl.mechanism": mechanism,
            "sasl.username": username,
            "sasl.password": password,
        })

    ca_location = (os.getenv("KAFKA_CA_LOCATION") or "").strip()
    if ca_location:
        config["ssl.ca.location"] = ca_location

    if consumer_group:
        config.update({
            "group.id": consumer_group,
            "enable.auto.commit": False,
            "enable.auto.offset.store": False,
            "auto.offset.reset": os.getenv("KAFKA_AUTO_OFFSET_RESET", "earliest"),
            "max.poll.interval.ms": _bounded_int(
                "KAFKA_MAX_POLL_INTERVAL_MS", 300000, 60000, 1800000
            ),
            "session.timeout.ms": _bounded_int(
                "KAFKA_SESSION_TIMEOUT_MS", 45000, 10000, 120000
            ),
        })
    else:
        config.update({
            "enable.idempotence": True,
            "acks": "all",
            "compression.type": os.getenv("KAFKA_COMPRESSION", "zstd"),
            "linger.ms": _bounded_int("KAFKA_LINGER_MS", 10, 0, 1000),
            "message.timeout.ms": _bounded_int(
                "KAFKA_MESSAGE_TIMEOUT_MS", 120000, 10000, 300000
            ),
        })
    return config


def _topics() -> tuple[str, str]:
    main_topic = (
        os.getenv("KAFKA_NOTIFICATION_TOPIC") or "retailmind.domain-events.v1"
    ).strip()
    dead_letter_topic = (
        os.getenv("KAFKA_NOTIFICATION_DLQ_TOPIC") or "retailmind.domain-events.dlq.v1"
    ).strip()
    if not main_topic or not dead_letter_topic or main_topic == dead_letter_topic:
        raise RuntimeError("Kafka event and dead-letter topic names must be distinct and non-empty.")
    return main_topic, dead_letter_topic


def _producer():
    try:
        from confluent_kafka import Producer
    except ImportError as exc:
        raise RuntimeError(
            "Kafka worker dependency is missing. Install requirements.txt (confluent-kafka)."
        ) from exc
    return Producer(_kafka_config())


def _consumer(group_id: str):
    try:
        from confluent_kafka import Consumer
    except ImportError as exc:
        raise RuntimeError(
            "Kafka worker dependency is missing. Install requirements.txt (confluent-kafka)."
        ) from exc
    return Consumer(_kafka_config(consumer_group=group_id))


def _publish_json(producer, topic: str, key: str, payload: dict[str, Any]) -> None:
    delivered: list[Any] = []
    value = json.dumps(payload, separators=(",", ":"), ensure_ascii=False, default=str)

    try:
        producer.produce(
            topic,
            key=key,
            value=value,
            on_delivery=lambda error, _message: delivered.append(error),
        )
    except BufferError as exc:
        producer.poll(1.0)
        raise RuntimeError("Kafka producer queue is full.") from exc

    remaining = producer.flush(30.0)
    if remaining > 0 or not delivered:
        raise TimeoutError("Kafka delivery acknowledgement timed out.")
    if delivered[0] is not None:
        raise RuntimeError("Kafka broker rejected the event.")


def _publish_outbox_batch(
    producer,
    *,
    topic: str,
    rows: list[DomainEventOutbox],
) -> dict[str, Any]:
    """Enqueue a batch and flush once, returning one broker result per event."""
    results: dict[str, Any] = {}

    for row in rows:
        payload = row.payload if isinstance(row.payload, dict) else {}
        value = json.dumps(
            payload,
            separators=(",", ":"),
            ensure_ascii=False,
            default=str,
        )
        callback = lambda error, _message, event_id=row.event_id: results.__setitem__(
            event_id, error
        )

        try:
            producer.produce(
                topic,
                key=str(row.shop_id),
                value=value,
                headers=[("event_id", row.event_id.encode("utf-8"))],
                on_delivery=callback,
            )
        except BufferError:
            # Drain a delivery callback and retry enqueue exactly once. If the
            # local queue remains full, this event stays pending in PostgreSQL.
            producer.poll(1.0)
            try:
                producer.produce(
                    topic,
                    key=str(row.shop_id),
                    value=value,
                    headers=[("event_id", row.event_id.encode("utf-8"))],
                    on_delivery=callback,
                )
            except Exception as second_error:
                results[row.event_id] = second_error
        except Exception as error:
            results[row.event_id] = error

    outstanding = producer.flush(30.0)
    if outstanding:
        for row in rows:
            if row.event_id not in results:
                results[row.event_id] = TimeoutError(
                    "Kafka delivery acknowledgement timed out."
                )

    for row in rows:
        if row.event_id not in results:
            results[row.event_id] = TimeoutError(
                "Kafka delivery callback was not received."
            )

    return results


def _retry_delay(attempts: int) -> int:
    return min(3600, max(5, 5 * (2 ** min(max(attempts - 1, 0), 10))))


def _pending_outbox_query(db: Session, now: datetime):
    """Select the oldest pending event per shop, allowing safe horizontal relays.

    A later event for a shop remains blocked while any earlier event for that
    shop is pending or retry-delayed. Different shops can still be relayed in
    parallel by multiple worker replicas.
    """
    earlier = aliased(DomainEventOutbox)
    earlier_pending = (
        db.query(earlier.id)
        .filter(
            earlier.shop_id == DomainEventOutbox.shop_id,
            earlier.id < DomainEventOutbox.id,
            earlier.consumed_at.is_(None),
            earlier.dead_lettered_at.is_(None),
        )
        .exists()
    )
    republish_cutoff = now - timedelta(seconds=_bounded_int(
        "KAFKA_OUTBOX_UNCONSUMED_REPUBLISH_SECONDS", 900, 60, 86400
    ))
    return (
        db.query(DomainEventOutbox)
        .filter(
            DomainEventOutbox.consumed_at.is_(None),
            DomainEventOutbox.dead_lettered_at.is_(None),
            DomainEventOutbox.available_at <= now,
            or_(
                DomainEventOutbox.published_at.is_(None),
                DomainEventOutbox.published_at <= republish_cutoff,
            ),
            ~earlier_pending,
        )
        .order_by(DomainEventOutbox.id.asc())
        .with_for_update(skip_locked=True)
    )


def relay_once(producer, *, batch_size: int = 25) -> tuple[int, int, int]:
    """Publish one locked outbox batch. Rows are marked only after broker ACK."""
    main_topic, dlq_topic = _topics()
    db: Session = SessionLocal()
    published = 0
    retried = 0
    dead_lettered = 0
    try:
        now = datetime.now(timezone.utc)
        _prune_outbox_history(db, now)
        rows = (
            _pending_outbox_query(db, now)
            .limit(max(1, min(100, int(batch_size))))
            .all()
        )
        if not rows:
            db.commit()
            return 0, 0, 0

        delivery_results = _publish_outbox_batch(
            producer,
            topic=main_topic,
            rows=rows,
        )
        for row in rows:
            event_error = delivery_results.get(row.event_id)
            if event_error is None:
                row.published_at = datetime.now(timezone.utc)
                row.last_error = None
                published += 1
                continue

            row.attempts = int(row.attempts or 0) + 1
            error_type = type(event_error).__name__
            row.last_error = error_type[:500]

            if row.attempts >= _bounded_int(
                "KAFKA_OUTBOX_MAX_ATTEMPTS", 10, 1, 100
            ):
                event_payload = row.payload if isinstance(row.payload, dict) else {}
                dead_letter = {
                    "event_id": row.event_id,
                    "event_type": row.event_type,
                    "shop_id": row.shop_id,
                    "failed_at": datetime.now(timezone.utc).isoformat(),
                    "attempts": row.attempts,
                    "error_type": error_type,
                    "original_event": event_payload,
                }
                try:
                    _publish_json(producer, dlq_topic, str(row.shop_id), dead_letter)
                    row.dead_lettered_at = datetime.now(timezone.utc)
                    dead_lettered += 1
                except Exception:
                    row.available_at = datetime.now(timezone.utc) + timedelta(
                        seconds=_retry_delay(row.attempts)
                    )
                    retried += 1
            else:
                row.available_at = datetime.now(timezone.utc) + timedelta(
                    seconds=_retry_delay(row.attempts)
                )
                retried += 1

        db.commit()
        return published, retried, dead_lettered
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def run_relay(*, once: bool = False) -> None:
    producer = _producer()
    batch_size = _bounded_int("KAFKA_OUTBOX_BATCH_SIZE", 25, 1, 100)
    idle_seconds = _bounded_int("KAFKA_OUTBOX_IDLE_SECONDS", 2, 1, 30)
    logger.info("Kafka outbox relay started")
    try:
        while RUNNING:
            published, retried, dead_lettered = relay_once(
                producer,
                batch_size=batch_size,
            )
            if published or retried or dead_lettered:
                logger.info(
                    "Kafka outbox batch published=%s retried=%s dead_lettered=%s",
                    published,
                    retried,
                    dead_lettered,
                )
            elif once:
                return
            else:
                time.sleep(idle_seconds)
            if once:
                return
    finally:
        producer.flush(10.0)


def _publish_live_notifications(events: list[dict[str, Any]]) -> None:
    if not events:
        return
    from realtime import publish_realtime_event

    for event in events:
        publish_realtime_event(event)


_FIREBASE_INIT_ATTEMPTED = False
_FIREBASE_APP = None
_NEXT_PUSH_DISPATCH_AT = 0.0


def _firebase_app():
    """Initialize Firebase lazily in the worker, never in the HTTP request path."""
    global _FIREBASE_INIT_ATTEMPTED, _FIREBASE_APP
    if _FIREBASE_INIT_ATTEMPTED:
        return _FIREBASE_APP

    _FIREBASE_INIT_ATTEMPTED = True
    try:
        import firebase_admin
        from firebase_admin import credentials

        if firebase_admin._apps:
            _FIREBASE_APP = firebase_admin.get_app()
            return _FIREBASE_APP

        credentials_json = (os.getenv("FIREBASE_CREDENTIALS_JSON") or "").strip()
        credentials_file = (
            os.getenv("FIREBASE_CREDENTIALS_FILE") or "firebase-adminsdk.json"
        ).strip()

        if credentials_json:
            service_account = json.loads(credentials_json)
            credential = credentials.Certificate(service_account)
        elif os.path.isfile(credentials_file):
            credential = credentials.Certificate(credentials_file)
        else:
            logger.info("Firebase push is not configured; persistent inbox remains enabled")
            return None

        _FIREBASE_APP = firebase_admin.initialize_app(credential)
        logger.info("Firebase notification worker initialized")
        return _FIREBASE_APP
    except Exception as error:
        logger.warning(
            "Firebase notification initialization failed (error_type=%s)",
            type(error).__name__,
        )
        return None


def _dispatch_pending_pushes(*, batch_size: int = 25) -> int:
    """Deliver pending owner FCM pushes with database-backed retries and leases."""
    global _NEXT_PUSH_DISPATCH_AT
    now_monotonic = time.monotonic()
    if now_monotonic < _NEXT_PUSH_DISPATCH_AT:
        return 0
    _NEXT_PUSH_DISPATCH_AT = now_monotonic + _bounded_int(
        "FCM_DISPATCH_INTERVAL_SECONDS", 5, 1, 60
    )

    app = _firebase_app()
    if app is None:
        return 0

    try:
        from firebase_admin import messaging
    except ImportError:
        return 0

    db: Session = SessionLocal()
    delivered = 0
    try:
        now = datetime.now(timezone.utc)
        rows = (
            db.query(InAppNotification, User.fcm_token)
            .join(User, User.id == InAppNotification.recipient_user_id)
            .filter(
                User.id == InAppNotification.shop_id,
                User.user_type == "OWNER",
                User.is_active.is_(True),
                User.fcm_token.isnot(None),
                User.fcm_token != "",
                InAppNotification.read_at.is_(None),
                InAppNotification.push_sent_at.is_(None),
                InAppNotification.push_dead_lettered_at.is_(None),
                InAppNotification.push_next_attempt_at <= now,
            )
            .order_by(InAppNotification.id.asc())
            .with_for_update(of=InAppNotification, skip_locked=True)
            .limit(max(1, min(100, int(batch_size))))
            .all()
        )
        if not rows:
            db.commit()
            return 0

        for notification, token in rows:
            payload_data = notification.data if isinstance(notification.data, dict) else {}
            push_data = {
                "notification_id": str(notification.id),
                "event_id": str(notification.event_id),
                "notification_type": str(notification.notification_type),
                "shop_id": str(notification.shop_id),
            }
            for key in ("route", "order_id", "invoice_id", "invoice_number", "product_id"):
                value = payload_data.get(key)
                if value is not None and len(key) <= 64:
                    push_data[key] = str(value)[:500]

            try:
                messaging.send(
                    messaging.Message(
                        notification=messaging.Notification(
                            title=str(notification.title)[:140],
                            body=str(notification.body)[:1000],
                        ),
                        data=push_data,
                        token=str(token),
                        android=messaging.AndroidConfig(
                            priority="high",
                            notification=messaging.AndroidNotification(
                                channel_id="high_importance_channel",
                                tag=f"retailmind-{notification.id}",
                            ),
                        ),
                    ),
                    app=app,
                )
                notification.push_sent_at = datetime.now(timezone.utc)
                notification.push_last_error = None
                delivered += 1
            except Exception as error:
                notification.push_attempts = int(notification.push_attempts or 0) + 1
                notification.push_last_error = type(error).__name__[:120]
                maximum_attempts = _bounded_int("FCM_MAX_ATTEMPTS", 8, 1, 30)
                if notification.push_attempts >= maximum_attempts:
                    notification.push_dead_lettered_at = datetime.now(timezone.utc)
                else:
                    retry_seconds = min(
                        3600,
                        30 * (2 ** min(notification.push_attempts - 1, 7)),
                    )
                    notification.push_next_attempt_at = (
                        datetime.now(timezone.utc) + timedelta(seconds=retry_seconds)
                    )

        db.commit()
        if delivered:
            logger.info("Firebase notification pushes delivered=%s", delivered)
        return delivered
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _mark_outbox_consumed(db: Session, event_id: str) -> bool:
    """Acknowledge an outbox event in the same transaction as its projection."""
    row = db.query(DomainEventOutbox).filter(
        DomainEventOutbox.event_id == str(event_id)
    ).with_for_update().first()
    if row is None:
        return False
    if row.consumed_at is None:
        row.consumed_at = datetime.now(timezone.utc)
    return True


def _message_event_id(message) -> str:
    """Read the stable event ID from JSON or the Kafka header on malformed JSON."""
    raw = message.value()
    if raw:
        try:
            event = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, AttributeError):
            event = None
        if isinstance(event, dict):
            event_id = str(event.get("event_id") or "").strip()
            if event_id and len(event_id) <= 36:
                return event_id

    # The outbox relay attaches this header before serialization is consumed.
    # It lets poison JSON be DLQ'd without accidentally dead-lettering another
    # pending event that happens to share the same shop key.
    try:
        for key, value in (message.headers() or []):
            if key == "event_id" and value:
                event_id = value.decode("utf-8") if isinstance(value, bytes) else str(value)
                event_id = event_id.strip()
                if event_id and len(event_id) <= 36:
                    return event_id
    except Exception:
        return ""
    return ""


def _mark_outbox_dead_lettered(message) -> None:
    """Mark a matching outbox row failed after its poison event reached the DLQ."""
    event_id = _message_event_id(message)
    if not event_id:
        return

    db: Session = SessionLocal()
    try:
        row = db.query(DomainEventOutbox).filter(
            DomainEventOutbox.event_id == event_id
        ).with_for_update().first()
        if row is not None and row.consumed_at is None and row.dead_lettered_at is None:
            row.dead_lettered_at = datetime.now(timezone.utc)
            row.last_error = "InvalidNotificationEvent"
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _process_message(message) -> None:
    raw_value = message.value()
    if not raw_value:
        raise ValueError("Kafka notification event is missing a message body.")
    event = json.loads(raw_value.decode("utf-8"))
    if not isinstance(event, dict):
        raise ValueError("Kafka notification event payload must be a JSON object.")

    db: Session = SessionLocal()
    live_events: list[dict[str, Any]] = []
    try:
        notifications = process_domain_event(db, event)
        _mark_outbox_consumed(db, str(event.get("event_id") or ""))

        # Capture scalar data before commit/close expires ORM instances.
        for row in notifications:
            live_events.append({
                "event_id": f"notification:{int(row.id)}",
                "source_event_id": row.event_id,
                "type": "notification.created",
                "shop_id": int(row.shop_id),
                "notification_id": int(row.id),
                "notification_type": row.notification_type,
                "title": row.title,
                "body": row.body,
                "occurred_at": (
                    row.created_at.isoformat()
                    if row.created_at is not None
                    else datetime.now(timezone.utc).isoformat()
                ),
            })
        db.commit()
        logger.info(
            "Kafka notification event committed shop_id=%s event_type=%s event_id=%s notifications=%s",
            int(event.get("shop_id") or 0),
            str(event.get("event_type") or ""),
            str(event.get("event_id") or ""),
            len(notifications),
        )
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    # Live WebSocket delivery is best-effort. The durable inbox remains the
    # source of truth if Redis Pub/Sub is unavailable.
    _publish_live_notifications(live_events)


def run_push_dispatcher(*, once: bool = False) -> None:
    """Run Firebase delivery independently from Kafka consumer polling."""
    interval = _bounded_int("FCM_DISPATCH_INTERVAL_SECONDS", 5, 1, 60)
    logger.info("Firebase notification push worker started")
    while RUNNING:
        try:
            delivered = _dispatch_pending_pushes()
            if delivered:
                logger.info("Firebase notification push batch delivered=%s", delivered)
        except Exception as error:
            logger.exception(
                "Firebase notification push batch failed (error_type=%s)",
                type(error).__name__,
            )
        if once:
            return
        time.sleep(interval)


def run_consumer(*, once: bool = False) -> None:
    try:
        from confluent_kafka import KafkaException, TopicPartition
    except ImportError as exc:
        raise RuntimeError(
            "Kafka worker dependency is missing. Install requirements.txt (confluent-kafka)."
        ) from exc

    topic, _dead_letter_topic = _topics()
    group_id = (
        os.getenv("KAFKA_NOTIFICATION_CONSUMER_GROUP")
        or "retail-mind-notifications-v1"
    ).strip()
    if not group_id:
        raise RuntimeError("KAFKA_NOTIFICATION_CONSUMER_GROUP cannot be empty.")

    consumer = _consumer(group_id)
    consumer.subscribe([topic])
    logger.info("Kafka notification consumer started group=%s topic=%s", group_id, topic)
    processed = 0
    try:
        while RUNNING:
            message = consumer.poll(1.0)
            if message is None:
                if once:
                    return
                continue
            if message.error():
                logger.error("Kafka consumer returned an error")
                if once:
                    return
                continue

            try:
                _process_message(message)
                # Commit the offset only after the PostgreSQL notification
                # transaction succeeds. A replay is safe via dedupe_key.
                consumer.commit(message=message, asynchronous=False)
                processed += 1
            except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
                # Poison payloads are not retried forever. The DLQ envelope
                # deliberately omits the malformed body to avoid leaking PII.
                _, dlq_topic = _topics()
                producer = _producer()
                try:
                    _publish_json(producer, dlq_topic, str(message.key() or "unknown"), {
                        "source_topic": message.topic(),
                        "partition": message.partition(),
                        "offset": message.offset(),
                        "error_type": "InvalidNotificationEvent",
                        "failed_at": datetime.now(timezone.utc).isoformat(),
                    })
                    _mark_outbox_dead_lettered(message)
                    consumer.commit(message=message, asynchronous=False)
                    logger.error(
                        "Invalid Kafka notification event moved to DLQ partition=%s offset=%s",
                        message.partition(),
                        message.offset(),
                    )
                    processed += 1
                except Exception as dlq_error:
                    logger.warning(
                        "Could not move invalid Kafka event to DLQ (error_type=%s); retrying",
                        type(dlq_error).__name__,
                    )
                    try:
                        consumer.seek(
                            TopicPartition(
                                message.topic(),
                                message.partition(),
                                message.offset(),
                            )
                        )
                    except KafkaException:
                        logger.warning("Unable to seek invalid Kafka message after DLQ failure")
                    time.sleep(_bounded_int("KAFKA_CONSUMER_RETRY_SECONDS", 2, 1, 30))
                finally:
                    producer.flush(5.0)
            except Exception as error:
                logger.exception(
                    "Notification event processing failed event_offset=%s error_type=%s; "
                    "message will be retried",
                    message.offset(),
                    type(error).__name__,
                )
                try:
                    consumer.seek(
                        TopicPartition(
                            message.topic(),
                            message.partition(),
                            message.offset(),
                        )
                    )
                except KafkaException:
                    logger.warning("Unable to seek failed Kafka message; worker will replay after restart")
                time.sleep(_bounded_int("KAFKA_CONSUMER_RETRY_SECONDS", 2, 1, 30))

            if once and processed:
                return
    finally:
        consumer.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Retail Mind Kafka notification worker")
    parser.add_argument("mode", choices=("relay", "consume", "push"))
    parser.add_argument("--once", action="store_true", help="Process one batch/message and exit.")
    args = parser.parse_args()

    try:
        if args.mode == "relay":
            run_relay(once=args.once)
        elif args.mode == "consume":
            run_consumer(once=args.once)
        else:
            run_push_dispatcher(once=args.once)
    except KeyboardInterrupt:
        return 0
    except Exception as error:
        logger.error(
            "Kafka notification worker stopped (error_type=%s)",
            type(error).__name__,
            exc_info=True,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
