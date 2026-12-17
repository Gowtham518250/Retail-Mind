"""Require unique attendance PINs per shop.

Revision ID: 077_worker_pin_per_shop
Revises: 076_worker_billing_auth
"""
from alembic import op
import sqlalchemy as sa


revision = "077_worker_pin_per_shop"
down_revision = "076_worker_billing_auth"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if "workers" not in tables:
        raise RuntimeError("Required workers table is missing; cannot enforce unique attendance PINs.")

    columns = {item["name"] for item in sa.inspect(bind).get_columns("workers")}
    if not {"shopkeeper_id", "pin"} <= columns:
        raise RuntimeError("workers.shopkeeper_id and workers.pin are required for this migration.")

    # Keep the earliest record's PIN and clear duplicates on later records.
    # These workers can be assigned a new unique PIN by their shop owner.
    op.execute(sa.text("""
        UPDATE workers AS duplicate
        SET pin = NULL
        WHERE duplicate.pin IS NOT NULL
          AND trim(duplicate.pin) <> ''
          AND EXISTS (
              SELECT 1
              FROM workers AS keeper
              WHERE keeper.shopkeeper_id = duplicate.shopkeeper_id
                AND keeper.pin = duplicate.pin
                AND keeper.id < duplicate.id
          )
    """))

    indexes = {item.get("name") for item in sa.inspect(bind).get_indexes("workers")}
    if "uq_workers_shopkeeper_pin" not in indexes:
        op.create_index(
            "uq_workers_shopkeeper_pin",
            "workers",
            ["shopkeeper_id", "pin"],
            unique=True,
            postgresql_where=sa.text("pin IS NOT NULL AND trim(pin) <> ''"),
            sqlite_where=sa.text("pin IS NOT NULL AND trim(pin) <> ''"),
        )


def downgrade():
    indexes = {item.get("name") for item in sa.inspect(op.get_bind()).get_indexes("workers")}
    if "uq_workers_shopkeeper_pin" in indexes:
        op.drop_index("uq_workers_shopkeeper_pin", table_name="workers")
