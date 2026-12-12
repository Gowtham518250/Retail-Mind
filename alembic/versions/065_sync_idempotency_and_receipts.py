"""Add retry-safe sync fields and worker-linked leave requests.

Revision ID: 065_sync_idempotency_and_receipts
Revises: 064_agent_universal_drafts
"""
from alembic import op
import sqlalchemy as sa

revision = "065_sync_idempotency_and_receipts"
down_revision = "064_agent_universal_drafts"
branch_labels = None
depends_on = None


def _tables(bind):
    return set(sa.inspect(bind).get_table_names())


def _columns(bind, table):
    return {column["name"] for column in sa.inspect(bind).get_columns(table)}


def _indexes(bind, table):
    return {index["name"] for index in sa.inspect(bind).get_indexes(table)}


def upgrade() -> None:
    bind = op.get_bind()
    tables = _tables(bind)
    if "sales" in tables:
        if "idempotency_key" not in _columns(bind, "sales"):
            op.add_column("sales", sa.Column("idempotency_key", sa.String(length=128), nullable=True))
        if "uq_sales_shop_idempotency" not in _indexes(bind, "sales"):
            op.create_index(
                "uq_sales_shop_idempotency", "sales", ["shopkeeper_id", "idempotency_key"],
                unique=True,
                postgresql_where=sa.text("idempotency_key IS NOT NULL"),
                sqlite_where=sa.text("idempotency_key IS NOT NULL"),
            )
    if "payments" in tables and "idempotency_payload_hash" not in _columns(bind, "payments"):
        op.add_column("payments", sa.Column("idempotency_payload_hash", sa.String(length=64), nullable=True))
    if "leave_requests" in tables:
        if "worker_id" not in _columns(bind, "leave_requests"):
            op.add_column(
                "leave_requests",
                sa.Column("worker_id", sa.Integer(), sa.ForeignKey("workers.id", ondelete="SET NULL"), nullable=True),
            )
        if "ix_leave_requests_worker_id" not in _indexes(bind, "leave_requests"):
            op.create_index("ix_leave_requests_worker_id", "leave_requests", ["worker_id"])
    if "sync_chunk_receipts" not in _tables(bind):
        op.create_table(
            "sync_chunk_receipts",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("shop_id", sa.Integer(), sa.ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False),
            sa.Column("sync_id", sa.String(length=128), nullable=False),
            sa.Column("chunk_index", sa.Integer(), nullable=False),
            sa.Column("total_chunks", sa.Integer(), nullable=False),
            sa.Column("item_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("checksum", sa.String(length=64), nullable=False),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
            sa.UniqueConstraint("shop_id", "sync_id", "chunk_index", name="uq_sync_chunk_receipt"),
        )
        op.create_index("ix_sync_chunk_receipts_shop_id", "sync_chunk_receipts", ["shop_id"])


def downgrade() -> None:
    bind = op.get_bind()
    tables = _tables(bind)
    if "sync_chunk_receipts" in tables:
        if "ix_sync_chunk_receipts_shop_id" in _indexes(bind, "sync_chunk_receipts"):
            op.drop_index("ix_sync_chunk_receipts_shop_id", table_name="sync_chunk_receipts")
        op.drop_table("sync_chunk_receipts")
    if "leave_requests" in tables:
        if "ix_leave_requests_worker_id" in _indexes(bind, "leave_requests"):
            op.drop_index("ix_leave_requests_worker_id", table_name="leave_requests")
        if "worker_id" in _columns(bind, "leave_requests"):
            op.drop_column("leave_requests", "worker_id")
    if "payments" in tables and "idempotency_payload_hash" in _columns(bind, "payments"):
        op.drop_column("payments", "idempotency_payload_hash")
    if "sales" in tables:
        if "uq_sales_shop_idempotency" in _indexes(bind, "sales"):
            op.drop_index("uq_sales_shop_idempotency", table_name="sales")
        if "idempotency_key" in _columns(bind, "sales"):
            op.drop_column("sales", "idempotency_key")
