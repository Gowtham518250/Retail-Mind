"""Create a replay-safe ledger for cashier voice-alias confirmations.

Revision ID: 060_voice_alias_confirmation_events
Revises: 059_customer_auth_and_gift_card_redemptions
"""
from alembic import op
import sqlalchemy as sa


revision = "060_voice_alias_confirmation_events"
down_revision = "059_customer_auth_and_gift_card_redemptions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "product_voice_alias_confirmation_events" not in set(inspector.get_table_names()):
        op.create_table(
            "product_voice_alias_confirmation_events",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("alias_id", sa.Integer(), nullable=False),
            sa.Column("product_id", sa.Integer(), nullable=False),
            sa.Column("invoice_id", sa.Integer(), nullable=False),
            sa.Column("invoice_line_item_id", sa.Integer(), nullable=False),
            sa.Column("language_code", sa.String(length=16), nullable=False),
            sa.Column("normalized_alias", sa.String(length=120), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["user_id"], ["user_details.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["alias_id"], ["product_voice_aliases.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["product_id"], ["products.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["invoice_id"], ["invoices.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["invoice_line_item_id"], ["invoice_line_items.id"], ondelete="CASCADE"),
            sa.UniqueConstraint(
                "user_id", "invoice_line_item_id",
                name="uq_voice_alias_confirmation_shop_invoice_line",
            ),
        )
    indexes = {
        item["name"]
        for item in sa.inspect(bind).get_indexes("product_voice_alias_confirmation_events")
    }
    if "ix_voice_alias_confirmation_shop_alias_created" not in indexes:
        op.create_index(
            "ix_voice_alias_confirmation_shop_alias_created",
            "product_voice_alias_confirmation_events",
            ["user_id", "alias_id", "created_at"],
            unique=False,
        )

    # Historical counters have no event IDs, so they cannot be trusted to
    # represent three distinct saved sales. Keep phrases but require re-learning.
    op.execute(
        sa.text(
            "UPDATE product_voice_aliases "
            "SET confirmation_count = 0, is_active = FALSE"
        )
    )


def downgrade() -> None:
    # Retain the ledger so old invoice-line events cannot be replayed.
    pass
