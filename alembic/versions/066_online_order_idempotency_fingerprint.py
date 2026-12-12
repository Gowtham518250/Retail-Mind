"""Add request fingerprints for online-order idempotency replays.

Revision ID: 066_online_order_idempotency_fingerprint
Revises: 065_sync_idempotency_and_receipts
"""
from alembic import op
import sqlalchemy as sa


revision = "066_online_order_idempotency_fingerprint"
down_revision = "065_sync_idempotency_and_receipts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "online_orders" not in set(inspector.get_table_names()):
        return
    columns = {column["name"] for column in inspector.get_columns("online_orders")}
    if "idempotency_payload_hash" not in columns:
        op.add_column("online_orders", sa.Column("idempotency_payload_hash", sa.String(length=64), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "online_orders" not in set(inspector.get_table_names()):
        return
    columns = {column["name"] for column in inspector.get_columns("online_orders")}
    if "idempotency_payload_hash" in columns:
        op.drop_column("online_orders", "idempotency_payload_hash")
