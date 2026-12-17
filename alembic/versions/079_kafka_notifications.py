"""Create transactional Kafka outbox and owner in-app notifications.

Revision ID: 079_kafka_notifications
Revises: 078_worker_hard_delete_history
"""
from alembic import op
import sqlalchemy as sa


revision = "079_kafka_notifications"
down_revision = "078_worker_hard_delete_history"
branch_labels = None
depends_on = None


def _tables(bind):
    return set(sa.inspect(bind).get_table_names())


def _indexes(bind, table):
    if table not in _tables(bind):
        return set()
    return {item.get("name") for item in sa.inspect(bind).get_indexes(table)}


def upgrade():
    bind = op.get_bind()
    tables = _tables(bind)

    if "domain_event_outbox" not in tables:
        op.create_table(
            "domain_event_outbox",
            sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
            sa.Column("event_id", sa.String(length=36), nullable=False, unique=True),
            sa.Column("shop_id", sa.Integer(), nullable=False),
            sa.Column("event_type", sa.String(length=80), nullable=False),
            sa.Column("payload", sa.JSON(), nullable=False),
            sa.Column(
                "available_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("dead_lettered_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_error", sa.String(length=500), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
        )

    outbox_columns = {
        item["name"] for item in sa.inspect(bind).get_columns("domain_event_outbox")
    }
    if "consumed_at" not in outbox_columns:
        op.add_column(
            "domain_event_outbox",
            sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        )

    if "ix_domain_event_outbox_consumed" not in _indexes(bind, "domain_event_outbox"):
        op.create_index(
            "ix_domain_event_outbox_consumed",
            "domain_event_outbox",
            ["consumed_at", "id"],
        )

    if "ix_domain_event_outbox_pending" not in _indexes(bind, "domain_event_outbox"):
        op.create_index(
            "ix_domain_event_outbox_pending",
            "domain_event_outbox",
            ["published_at", "dead_lettered_at", "available_at", "id"],
        )
    if "ix_domain_event_outbox_shop_sequence" not in _indexes(bind, "domain_event_outbox"):
        op.create_index(
            "ix_domain_event_outbox_shop_sequence",
            "domain_event_outbox",
            ["shop_id", "id"],
        )
    if "ix_domain_event_outbox_shop_created" not in _indexes(bind, "domain_event_outbox"):
        op.create_index(
            "ix_domain_event_outbox_shop_created",
            "domain_event_outbox",
            ["shop_id", "created_at"],
        )

    tables = _tables(bind)
    if "in_app_notifications" not in tables:
        op.create_table(
            "in_app_notifications",
            sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
            sa.Column(
                "recipient_user_id",
                sa.Integer(),
                sa.ForeignKey("user_details.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "shop_id",
                sa.Integer(),
                sa.ForeignKey("user_details.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("event_id", sa.String(length=36), nullable=False),
            sa.Column("dedupe_key", sa.String(length=190), nullable=False, unique=True),
            sa.Column("notification_type", sa.String(length=40), nullable=False),
            sa.Column("title", sa.String(length=140), nullable=False),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("data", sa.JSON(), nullable=False),
            sa.Column("subject_type", sa.String(length=40), nullable=True),
            sa.Column("subject_id", sa.BigInteger(), nullable=True),
            sa.Column("is_resolved", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("push_attempts", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("push_next_attempt_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("push_sent_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("push_dead_lettered_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("push_last_error", sa.String(length=120), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
        )

    existing_columns = {
        item["name"] for item in sa.inspect(bind).get_columns("in_app_notifications")
    }
    for column in (
        sa.Column("push_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("push_next_attempt_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("push_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("push_dead_lettered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("push_last_error", sa.String(length=120), nullable=True),
    ):
        if column.name not in existing_columns:
            op.add_column("in_app_notifications", column)

    if "ix_in_app_notifications_push_pending" not in _indexes(bind, "in_app_notifications"):
        op.create_index(
            "ix_in_app_notifications_push_pending",
            "in_app_notifications",
            ["push_sent_at", "push_dead_lettered_at", "push_next_attempt_at", "id"],
        )

    if "ix_in_app_notifications_read_retention" not in _indexes(bind, "in_app_notifications"):
        op.create_index(
            "ix_in_app_notifications_read_retention",
            "in_app_notifications",
            ["read_at", "created_at", "id"],
        )
    if "ix_in_app_notifications_recipient_created" not in _indexes(bind, "in_app_notifications"):
        op.create_index(
            "ix_in_app_notifications_recipient_created",
            "in_app_notifications",
            ["recipient_user_id", "id"],
        )
    if "ix_in_app_notifications_shop_unread" not in _indexes(bind, "in_app_notifications"):
        op.create_index(
            "ix_in_app_notifications_shop_unread",
            "in_app_notifications",
            ["shop_id", "read_at", "id"],
        )
    if "ix_in_app_notifications_subject_active" not in _indexes(bind, "in_app_notifications"):
        op.create_index(
            "ix_in_app_notifications_subject_active",
            "in_app_notifications",
            ["shop_id", "subject_type", "subject_id", "is_resolved"],
        )


def downgrade():
    bind = op.get_bind()
    tables = _tables(bind)
    if "in_app_notifications" in tables:
        for index_name in (
            "ix_in_app_notifications_push_pending",
            "ix_in_app_notifications_read_retention",
            "ix_in_app_notifications_subject_active",
            "ix_in_app_notifications_shop_unread",
            "ix_in_app_notifications_recipient_created",
        ):
            if index_name in _indexes(bind, "in_app_notifications"):
                op.drop_index(index_name, table_name="in_app_notifications")
        op.drop_table("in_app_notifications")

    if "domain_event_outbox" in tables:
        for index_name in (
            "ix_domain_event_outbox_consumed",
            "ix_domain_event_outbox_shop_sequence",
            "ix_domain_event_outbox_shop_created",
            "ix_domain_event_outbox_pending",
        ):
            if index_name in _indexes(bind, "domain_event_outbox"):
                op.drop_index(index_name, table_name="domain_event_outbox")
        op.drop_table("domain_event_outbox")
