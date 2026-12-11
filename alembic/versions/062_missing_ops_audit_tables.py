"""Create missing audit, telemetry, operations, notification, and backup tables.

Revision ID: 062_missing_ops_audit_tables
Revises: 061_agent_message_pending_intent
"""
from alembic import op
import sqlalchemy as sa

revision = "062_missing_ops_audit_tables"
down_revision = "061_agent_message_pending_intent"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "audit_logs" not in tables:
        op.create_table(
            "audit_logs",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("user_details.id"), nullable=True),
            sa.Column("action", sa.String(length=50), nullable=False),
            sa.Column("table_name", sa.String(length=100), nullable=False),
            sa.Column("record_id", sa.Integer(), nullable=True),
            sa.Column("old_values", sa.JSON(), nullable=True),
            sa.Column("new_values", sa.JSON(), nullable=True),
            sa.Column("ip_address", sa.String(length=50), nullable=True),
            sa.Column("user_agent", sa.Text(), nullable=True),
            sa.Column("status", sa.String(length=20), nullable=True, server_default="SUCCESS"),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("timestamp", sa.DateTime(), server_default=sa.func.now()),
            sa.Column("description", sa.Text(), nullable=True),
        )

    if "client_log_batches" not in tables:
        op.create_table(
            "client_log_batches",
            sa.Column("id", sa.Integer(), primary_key=True, index=True),
            sa.Column("session_id", sa.String(), nullable=True, index=True),
            sa.Column("user_id", sa.String(), nullable=True, index=True),
            sa.Column("app_version", sa.String(), nullable=True),
            sa.Column("platform", sa.String(), nullable=True),
            sa.Column("payload", sa.JSON(), nullable=True),
            sa.Column("client_timestamp", sa.String(), nullable=True),
            sa.Column("received_at", sa.DateTime(), server_default=sa.func.now()),
        )

    if "processed_operations" not in tables:
        op.create_table(
            "processed_operations",
            sa.Column("operation_id", sa.String(length=128), primary_key=True),
            sa.Column("operation_type", sa.String(length=100), nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=False, index=True),
            sa.Column("device_id", sa.String(length=128), nullable=True),
            sa.Column("processed_at", sa.DateTime(), server_default=sa.func.now()),
        )

    if "email_notifications" not in tables:
        op.create_table(
            "email_notifications",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("user_details.id"), nullable=False),
            sa.Column("recipient_email", sa.String(length=100), nullable=False),
            sa.Column("notification_type", sa.String(length=50), nullable=False),
            sa.Column("subject", sa.String(length=255), nullable=False),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("html_body", sa.Text(), nullable=True),
            sa.Column("is_sent", sa.Boolean(), nullable=True, server_default=sa.false()),
            sa.Column("send_attempts", sa.Integer(), nullable=True, server_default="0"),
            sa.Column("last_attempt", sa.DateTime(), nullable=True),
            sa.Column("sent_at", sa.DateTime(), nullable=True),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        )

    if "backup_records" not in tables:
        op.create_table(
            "backup_records",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("backup_name", sa.String(length=255), nullable=False, unique=True),
            sa.Column("backup_type", sa.String(length=50), nullable=True, server_default="FULL"),
            sa.Column("backup_path", sa.String(length=500), nullable=False),
            sa.Column("backup_size_mb", sa.Float(), nullable=True),
            sa.Column("total_records", sa.Integer(), nullable=True),
            sa.Column("is_compressed", sa.Boolean(), nullable=True, server_default=sa.true()),
            sa.Column("status", sa.String(length=50), nullable=True, server_default="COMPLETED"),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
            sa.Column("expires_at", sa.DateTime(), nullable=True),
        )

    if "online_order_delivery_otps" in tables:
        cols = {c["name"] for c in inspector.get_columns("online_order_delivery_otps")}
        if "otp_display" not in cols:
            op.add_column(
                "online_order_delivery_otps",
                sa.Column("otp_display", sa.String(length=16), nullable=True),
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "online_order_delivery_otps" in tables:
        cols = {c["name"] for c in inspector.get_columns("online_order_delivery_otps")}
        if "otp_display" in cols:
            op.drop_column("online_order_delivery_otps", "otp_display")
    for tbl in ("backup_records", "email_notifications", "processed_operations", "client_log_batches", "audit_logs"):
        if tbl in tables:
            op.drop_table(tbl)
