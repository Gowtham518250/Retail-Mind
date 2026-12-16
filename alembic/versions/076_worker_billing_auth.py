"""Add individual staff billing credentials and revocable cashier sessions.

Revision ID: 076_worker_billing_auth
Revises: 075_merge_transaction_integrity_heads

The existing attendance PIN remains unchanged. Billing credentials are separate
bcrypt hashes and are used only for a restricted cashier session.
"""
from alembic import op
import sqlalchemy as sa


revision = "076_worker_billing_auth"
down_revision = "075_merge_transaction_integrity_heads"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if "workers" not in tables:
        raise RuntimeError("Required workers table is missing; refusing to install billing authentication.")

    invoice_tables = set(sa.inspect(bind).get_table_names())
    if "invoices" not in invoice_tables:
        raise RuntimeError("Required invoices table is missing; refusing to add seller attribution.")

    invoice_columns = {
        item["name"] for item in sa.inspect(bind).get_columns("invoices")
    }
    if "seller_attribution_source" not in invoice_columns:
        op.add_column(
            "invoices",
            sa.Column("seller_attribution_source", sa.String(length=32), nullable=True),
        )

    columns = {
        item["name"] for item in sa.inspect(bind).get_columns("workers")
    }
    additions = (
        sa.Column("billing_pin_hash", sa.String(length=255), nullable=True),
        sa.Column("billing_auth_version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("billing_pin_failed_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("billing_pin_locked_until", sa.DateTime(), nullable=True),
    )
    for column in additions:
        if column.name not in columns:
            op.add_column("workers", column)
            columns.add(column.name)

    if "worker_billing_sessions" not in set(sa.inspect(bind).get_table_names()):
        op.create_table(
            "worker_billing_sessions",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "worker_id",
                sa.Integer(),
                sa.ForeignKey("workers.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "shop_id",
                sa.Integer(),
                sa.ForeignKey("user_details.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("token_hash", sa.String(length=64), nullable=False, unique=True),
            sa.Column("offline_attribution_hash", sa.String(length=64), nullable=True, unique=True),
            sa.Column("offline_attribution_expires_at", sa.DateTime(), nullable=True),
            sa.Column("device_id", sa.String(length=100), nullable=True),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("last_seen_at", sa.DateTime(), nullable=True),
        )

    session_columns = {
        item["name"] for item in sa.inspect(bind).get_columns("worker_billing_sessions")
    }
    if "offline_attribution_hash" not in session_columns:
        op.add_column(
            "worker_billing_sessions",
            sa.Column("offline_attribution_hash", sa.String(length=64), nullable=True, unique=True),
        )
    if "offline_attribution_expires_at" not in session_columns:
        op.add_column(
            "worker_billing_sessions",
            sa.Column("offline_attribution_expires_at", sa.DateTime(), nullable=True),
        )

    indexes = {
        item.get("name")
        for item in sa.inspect(bind).get_indexes("worker_billing_sessions")
    }
    if "ix_worker_billing_sessions_worker_id" not in indexes:
        op.create_index(
            "ix_worker_billing_sessions_worker_id",
            "worker_billing_sessions",
            ["worker_id"],
        )
    if "ix_worker_billing_sessions_shop_id" not in indexes:
        op.create_index(
            "ix_worker_billing_sessions_shop_id",
            "worker_billing_sessions",
            ["shop_id"],
        )
    if "ix_worker_billing_sessions_expires_at" not in indexes:
        op.create_index(
            "ix_worker_billing_sessions_expires_at",
            "worker_billing_sessions",
            ["expires_at"],
        )
    if "ix_worker_billing_sessions_offline_attribution_expires_at" not in indexes:
        op.create_index(
            "ix_worker_billing_sessions_offline_attribution_expires_at",
            "worker_billing_sessions",
            ["offline_attribution_expires_at"],
        )
    if "uq_worker_billing_sessions_offline_attribution_hash" not in indexes:
        op.create_index(
            "uq_worker_billing_sessions_offline_attribution_hash",
            "worker_billing_sessions",
            ["offline_attribution_hash"],
            unique=True,
        )
    if "ix_worker_billing_session_worker_active" not in indexes:
        op.create_index(
            "ix_worker_billing_session_worker_active",
            "worker_billing_sessions",
            ["worker_id", "revoked_at", "expires_at"],
        )
    if "ix_worker_billing_session_shop_active" not in indexes:
        op.create_index(
            "ix_worker_billing_session_shop_active",
            "worker_billing_sessions",
            ["shop_id", "revoked_at", "expires_at"],
        )


def downgrade():
    bind = op.get_bind()
    if "worker_billing_sessions" in set(sa.inspect(bind).get_table_names()):
        op.drop_table("worker_billing_sessions")

    if "workers" not in set(sa.inspect(bind).get_table_names()):
        return
    columns = {
        item["name"] for item in sa.inspect(bind).get_columns("workers")
    }
    for name in (
        "billing_pin_locked_until",
        "billing_pin_failed_attempts",
        "billing_auth_version",
        "billing_pin_hash",
    ):
        if name in columns:
            op.drop_column("workers", name)
