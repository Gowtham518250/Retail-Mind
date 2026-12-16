"""Require unique four-digit attendance PINs within each shop.

Revision ID: 077_worker_attendance_pin_uniqueness
Revises: 076_worker_billing_auth

Older duplicate/invalid PINs are cleared deterministically before the unique
index is installed. Worker rows and historical attendance/sales are retained.
"""
from alembic import op
import sqlalchemy as sa


revision = "077_worker_attendance_pin_uniqueness"
down_revision = "076_worker_billing_auth"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if "workers" not in set(sa.inspect(bind).get_table_names()):
        raise RuntimeError("Required workers table is missing; refusing to add worker PIN uniqueness.")

    columns = {item["name"] for item in sa.inspect(bind).get_columns("workers")}
    required = {"id", "shopkeeper_id", "pin"}
    if not required.issubset(columns):
        missing = ", ".join(sorted(required - columns))
        raise RuntimeError(f"Workers table is missing required PIN columns: {missing}")

    # Old records may have blank, malformed, or duplicate attendance PINs.
    # Keep the lowest worker id for a duplicated shop/PIN pair and clear the
    # other values; owners can assign a fresh PIN from Worker Management.
    op.execute(
        """
        UPDATE workers
        SET pin = NULL
        WHERE pin IS NOT NULL
          AND pin !~ '^[0-9]{4}$'
        """
    )
    op.execute(
        """
        WITH ranked_pins AS (
            SELECT
                id,
                ROW_NUMBER() OVER (
                    PARTITION BY shopkeeper_id, pin
                    ORDER BY id ASC
                ) AS duplicate_rank
            FROM workers
            WHERE pin IS NOT NULL
        )
        UPDATE workers AS target
        SET pin = NULL
        FROM ranked_pins AS ranked
        WHERE target.id = ranked.id
          AND ranked.duplicate_rank > 1
        """
    )

    indexes = {
        item.get("name")
        for item in sa.inspect(bind).get_indexes("workers")
    }
    if "uq_workers_shopkeeper_pin" not in indexes:
        op.create_index(
            "uq_workers_shopkeeper_pin",
            "workers",
            ["shopkeeper_id", "pin"],
            unique=True,
            postgresql_where=sa.text("pin IS NOT NULL"),
        )


def downgrade():
    bind = op.get_bind()
    if "workers" in set(sa.inspect(bind).get_table_names()):
        indexes = {
            item.get("name")
            for item in sa.inspect(bind).get_indexes("workers")
        }
        if "uq_workers_shopkeeper_pin" in indexes:
            op.drop_index("uq_workers_shopkeeper_pin", table_name="workers")
