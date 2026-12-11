"""Add order fulfillment, encrypted delivery OTP, and invoice expense references.

Revision ID: 063_preproduction_integrity_hardening
Revises: 062_missing_ops_audit_tables
"""
from alembic import op
import sqlalchemy as sa

revision = "063_preproduction_integrity_hardening"
down_revision = "062_missing_ops_audit_tables"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "shop_expenses" in tables:
        columns = {c["name"] for c in inspector.get_columns("shop_expenses")}
        if "reference_id" not in columns:
            op.add_column(
                "shop_expenses",
                sa.Column("reference_id", sa.String(length=100), nullable=True),
            )
        indexes = {i["name"] for i in sa.inspect(bind).get_indexes("shop_expenses")}
        if "ix_shop_expenses_reference_id" not in indexes:
            op.create_index(
                "ix_shop_expenses_reference_id",
                "shop_expenses",
                ["reference_id"],
            )
        # Recover links for historical sale-loss rows. The expense description
        # format ends with the exact invoice identifier.
        op.execute(sa.text("""
            UPDATE shop_expenses
            SET reference_id = substring(description from 'invoice ([^;]+)$')
            WHERE reference_id IS NULL
              AND category = 'SALE_LOSS'
              AND description ~ 'invoice [^;]+$'
        """))

    if "email_notifications" in tables:
        columns = {c["name"] for c in inspector.get_columns("email_notifications")}
        if "customer_id" not in columns:
            op.add_column(
                "email_notifications",
                sa.Column(
                    "customer_id",
                    sa.Integer(),
                    sa.ForeignKey("online_customers.id", ondelete="CASCADE"),
                    nullable=True,
                ),
            )
        indexes = {i["name"] for i in sa.inspect(bind).get_indexes("email_notifications")}
        if "ix_email_notifications_customer_id" not in indexes:
            op.create_index(
                "ix_email_notifications_customer_id",
                "email_notifications",
                ["customer_id"],
            )
        email_columns = {
            column["name"]: column
            for column in sa.inspect(bind).get_columns("email_notifications")
        }
        user_id_column = email_columns.get("user_id")
        if user_id_column is not None and not user_id_column.get("nullable", False):
            op.alter_column(
                "email_notifications",
                "user_id",
                existing_type=sa.Integer(),
                nullable=True,
            )

    if "online_orders" in tables:
        columns = {c["name"] for c in inspector.get_columns("online_orders")}
        if "fulfillment_method" not in columns:
            op.add_column(
                "online_orders",
                sa.Column(
                    "fulfillment_method",
                    sa.String(length=16),
                    nullable=False,
                    server_default="DELIVERY",
                ),
            )

    if "online_order_delivery_otps" in tables:
        columns = {c["name"] for c in inspector.get_columns("online_order_delivery_otps")}
        if "otp_ciphertext" not in columns:
            op.add_column(
                "online_order_delivery_otps",
                sa.Column("otp_ciphertext", sa.String(length=255), nullable=True),
            )
        # Remove the plaintext column introduced by revision 062. Existing
        # challenges remain verifiable through otp_hash; they do not need the
        # display copy.
        if "otp_display" in columns:
            op.drop_column("online_order_delivery_otps", "otp_display")


def downgrade() -> None:
    # Deliberately non-destructive. These columns may now contain production
    # fulfillment, encrypted OTP, and invoice reconciliation metadata.
    # Keeping additive columns after a revision downgrade is safer than
    # deleting customer/security/accounting data.
    return
