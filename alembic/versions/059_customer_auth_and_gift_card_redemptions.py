"""Add customer auth-version revocation and gift-card redemption ledger.

Revision ID: 059_customer_auth_and_gift_card_redemptions
Revises: 058_batch_operations
"""
from alembic import op
import sqlalchemy as sa


revision = "059_customer_auth_and_gift_card_redemptions"
down_revision = "058_batch_operations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if "online_customers" not in inspector.get_table_names():
        raise RuntimeError("online_customers must exist before customer auth-version migration")
    columns = {column["name"] for column in inspector.get_columns("online_customers")}
    if "auth_version" not in columns:
        op.add_column(
            "online_customers",
            sa.Column("auth_version", sa.Integer(), nullable=False, server_default="1"),
        )

    tables = set(sa.inspect(bind).get_table_names())
    if "gift_card_redemptions" not in tables:
        op.create_table(
            "gift_card_redemptions",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
            sa.Column("shop_id", sa.Integer(), nullable=False),
            sa.Column("gift_card_id", sa.Integer(), nullable=False),
            sa.Column("idempotency_key", sa.String(length=128), nullable=False),
            sa.Column("amount", sa.Numeric(10, 2), nullable=False),
            sa.Column("balance_before", sa.Numeric(10, 2), nullable=False),
            sa.Column("balance_after", sa.Numeric(10, 2), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["shop_id"], ["user_details.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["gift_card_id"], ["gift_cards.id"], ondelete="CASCADE"),
            sa.UniqueConstraint(
                "shop_id", "idempotency_key",
                name="uq_gift_card_redemption_shop_key",
            ),
        )
        op.create_index(
            "ix_gift_card_redemptions_gift_card_created",
            "gift_card_redemptions",
            ["gift_card_id", "created_at"],
        )


def downgrade() -> None:
    # Preserve customer revocation state and financial redemption audit history.
    pass
