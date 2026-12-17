# Kafka-backed event and notification pipeline

## Architecture

Retail Mind uses a transactional outbox rather than producing to Kafka from an HTTP request:

1. A business transaction writes its existing durable `SyncEvent` and a sanitized `DomainEventOutbox` row in the same PostgreSQL transaction.
2. The API commits. It does not wait for Kafka and does not fail checkout, billing, or stock updates when Kafka is unavailable.
3. A separate relay process locks pending outbox rows with `FOR UPDATE SKIP LOCKED`, publishes them to Kafka, and marks them published only after broker acknowledgement.
   If the consumer does not acknowledge a published event within the republish grace period (15 minutes by default), the relay publishes it again; downstream dedupe makes this safe.
4. A consumer group reads the domain-event topic, projects supported events into `InAppNotification` rows, commits PostgreSQL, and only then commits the Kafka offset.
   The same database transaction marks the matching outbox row `consumed_at`; a broker publish acknowledgement alone never makes the event eligible for outbox cleanup.
5. After persistence, the consumer best-effort publishes `notification.created` over the existing Redis/WebSocket channel. The authenticated REST inbox is the durable source of truth if Redis is unavailable.
6. A separate push worker dispatches FCM notifications from the persisted inbox. Push delivery state, retry attempts, next retry time, and terminal failure are stored on each notification; an FCM failure never deletes the in-app notification. The Kafka consumer never waits on Firebase.

This is **at-least-once delivery**, not an exactly-once claim. Kafka messages carry a stable `event_id`; notification writes use a unique `dedupe_key`, so consumer replays do not create duplicate inbox entries.

## Events and notifications

The outbox currently allows only these event types and projects them through a field allowlist:

- `order.created` → new online order notification.
- `order.payment_confirmed` → payment received notification.
- `invoice.created` → invoice created notification.
- `payment.updated` → invoice payment update notification.
- `inventory.changed` → low-stock notification when the product is at/below its configured minimum.

Low-stock alerts are deduplicated per product while unresolved. A later inventory event showing stock above minimum resolves the existing alert rather than creating more low-stock alerts. Customer contact details, payment references, free-form notes, and other unneeded fields are excluded from Kafka payloads.

The owner inbox API is:

- `GET /api/notifications?limit=50&unread_only=false`
- `PATCH /api/notifications/{notification_id}/read`
- `POST /api/notifications/read-all`

All routes are owner-authenticated and query by the authenticated owner ID.

Owners register the device token through the existing authenticated `POST /auth/fcm-token` endpoint (`{"fcm_token":"..."}`). The worker sends only to the registered owner token; a device without a registered token still receives the durable inbox notification when it next loads the app.

The worker sends Firebase Cloud Messaging pushes to the owner's registered `User.fcm_token` when Firebase service credentials are configured. Push data includes `notification_id`, `event_id`, `notification_type`, `shop_id`, and a safe route/subject reference. Flutter should use `notification_id` as a client-side dedupe key and fetch the full item from the authenticated inbox API.

## Kafka topics

Create these topics before starting the workers:

- `retailmind.domain-events.v1` — normal business events.
- `retailmind.domain-events.dlq.v1` — outbox events that exceed delivery retries and malformed consumer messages.

For a production cluster, choose partitions based on expected throughput and retain the shop ID as the Kafka message key. This preserves ordering for events within a shop. Replication factor must not exceed the number of available brokers; three replicas require at least three brokers.

The application does not create or provision a Kafka cluster or topics automatically.

## Configuration

Set these values in the worker environment. On AWS Elastic Beanstalk, the values below are loaded from the allowlisted SSM parameters under the configured Retail Mind prefix.

| Variable | Purpose |
|---|---|
| `KAFKA_BOOTSTRAP_SERVERS` | Broker host list, e.g. `broker-1:9092,broker-2:9092` |
| `KAFKA_SECURITY_PROTOCOL` | `SASL_SSL` for a hosted secured cluster; `PLAINTEXT` only for isolated local development |
| `KAFKA_SASL_MECHANISM` | `PLAIN`, `SCRAM-SHA-256`, or `SCRAM-SHA-512` |
| `KAFKA_SASL_USERNAME` | Secret username when SASL is enabled |
| `KAFKA_SASL_PASSWORD` | Secret password when SASL is enabled |
| `KAFKA_CA_LOCATION` | Optional CA certificate file path |
| `KAFKA_NOTIFICATION_TOPIC` | Default: `retailmind.domain-events.v1` |
| `KAFKA_NOTIFICATION_DLQ_TOPIC` | Default: `retailmind.domain-events.dlq.v1` |
| `KAFKA_NOTIFICATION_CONSUMER_GROUP` | Default: `retail-mind-notifications-v1` |
| `FIREBASE_CREDENTIALS_JSON` | Optional Firebase service account JSON for the worker; alternatively mount `FIREBASE_CREDENTIALS_FILE` (default `firebase-adminsdk.json`) |
| `FCM_MAX_ATTEMPTS` | Default: `8`; push retry limit before marking push delivery terminal |
| `FCM_DISPATCH_INTERVAL_SECONDS` | Default: `5`; maximum polling frequency for pending push deliveries |

Use a secret manager for credentials; never commit them to the repository or put them in application logs. The current adapter supports PLAIN and SCRAM SASL authentication. AWS MSK IAM/OAUTHBEARER authentication is not implemented by this change.

The relay also supports bounded operational tuning through `KAFKA_OUTBOX_BATCH_SIZE`, `KAFKA_OUTBOX_IDLE_SECONDS`, `KAFKA_OUTBOX_MAX_ATTEMPTS`, `KAFKA_MESSAGE_TIMEOUT_MS`, and `KAFKA_COMPRESSION`. Defaults are safe for a small initial deployment.
The outbox cleanup window is controlled by `KAFKA_OUTBOX_CONSUMED_RETENTION_DAYS` and `KAFKA_OUTBOX_DLQ_RETENTION_DAYS`; read-notification cleanup uses `NOTIFICATION_RETENTION_DAYS`. Unconsumed events and unread notifications are retained.
`KAFKA_OUTBOX_UNCONSUMED_REPUBLISH_SECONDS` controls the consumer-ack grace period (default: 900 seconds; bounded to 60–86,400 seconds). The relay keeps later events for the same shop blocked until the earlier event is consumed or dead-lettered.

In AWS runtimes the worker rejects unencrypted Kafka transport. Configure `SSL` or `SASL_SSL`; `PLAINTEXT` is intended for isolated local development only. `KAFKA_ALLOW_INSECURE=true` is an explicit test-only escape hatch and should not be set in production.

## Deployment

1. Apply the schema migration: `alembic upgrade head` (revision `079_kafka_notifications`).
2. Configure the secured Kafka broker connection and create both topics.
3. Run three independent long-lived worker processes, separate from the Gunicorn/FastAPI web process:
   - `python notification_worker.py relay`
   - `python notification_worker.py consume`
   - `python notification_worker.py push`
4. Configure the host/container supervisor to restart each worker on failure and collect its logs.
5. Verify that the outbox relay advances `published_at`, the consumer group has no growing lag, and notifications appear in `GET /api/notifications`.

Multiple relay instances may run concurrently: each claim selects only the oldest pending event per shop, while `SKIP LOCKED` lets different shops progress in parallel without reordering one shop's Kafka stream. Run consumer instances with the same consumer-group ID so Kafka distributes partitions across them. Run multiple push workers if needed; notification rows are claimed with `SKIP LOCKED`. Ensure the database, broker and Firebase network paths are reachable from the appropriate worker hosts.

## Failure handling and operations

- Kafka unavailable: business transactions still commit; outbox rows remain pending and are retried with exponential backoff.
- Outbox delivery exceeds configured attempts: the relay sends the envelope to the DLQ and marks it dead-lettered only after DLQ broker acknowledgement.
- Consumer/database failure: the Kafka offset is not committed; the message is sought back for retry.
- Firebase slowness: push delivery runs in its own process and cannot hold the Kafka consumer poll loop or delay business-event offset commits.
- Duplicate delivery: the notification unique dedupe key prevents duplicate in-app records.
- Outbox retention: published events remain in PostgreSQL until the consumer acknowledges its DB transaction; consumed rows are pruned after 30 days by default. Dead-lettered rows are retained for 30 days. Read inbox notifications older than 365 days are pruned in small batches; unread notifications are never automatically deleted.
- Redis unavailable: notification rows remain available through REST; only live WebSocket fanout is missed.
- FCM unavailable: push attempts are retried with bounded backoff (8 attempts by default), then marked terminal on the notification row. The in-app inbox remains available. A worker crash after FCM acceptance but before recording the acknowledgement can cause a push replay; the stable `notification_id` lets the client deduplicate display.
- Monitor pending outbox rows, oldest pending age, delivery attempts, dead-letter count, consumer lag, notification creation rate, and worker restarts.

The worker is opt-in: until Kafka is configured and both worker processes are running, committed outbox rows accumulate safely in PostgreSQL and no Kafka-backed notification fanout occurs.
