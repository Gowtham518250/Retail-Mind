"""Add invoice void metadata, payment provenance, and daily close totals.

Revision ID: 069_transaction_integrity_closeout
Revises: 068_legacy_postgres_enum_name_repair

The migration is additive. Existing payment rows are classified conservatively:
only records carrying the server-generated signed-webhook note are considered
provider-verified; all other historical rows remain owner-reported.
"""
from alembic import op
import sqlalchemy as sa


revision = "069_transaction_integrity_closeout"
down_revision = "068_legacy_postgres_enum_name_repair"
branch_labels = None
depends_on = None


def _add_missing_columns(bind, table_name, columns):
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if table_name not in tables:
        return

    existing = {
        item["name"] for item in sa.inspect(bind).get_columns(table_name)
    }
    for column in columns:
        if column.name not in existing:
            op.add_column(table_name, column)
            existing.add(column.name)


def upgrade():
    bind = op.get_bind()

    _add_missing_columns(bind, "invoices", [
        sa.Column("voided_at", sa.DateTime(), nullable=True),
        sa.Column("voided_by_user_id", sa.Integer(), nullable=True),
        sa.Column("void_reason", sa.String(length=255), nullable=True),
    ])

    _add_missing_columns(bind, "payments", [
        sa.Column("source", sa.String(length=50), nullable=True),
        sa.Column("verification_status", sa.String(length=24), nullable=True),
    ])

    if "payments" in set(sa.inspect(bind).get_table_names()):
        # Backfill only from the signed callback's server-authored note shape.
        # Never infer bank confirmation from a client-provided source/reference.
        bind.execute(sa.text("""
            UPDATE payments
            SET verification_status = CASE
                WHEN lower(coalesce(notes, '')) LIKE 'signed % confirmation; event %'
                    THEN 'PROVIDER_VERIFIED'
                ELSE 'OWNER_RECORDED'
            END
            WHERE verification_status IS NULL OR trim(verification_status) = ''
        """))
        bind.execute(sa.text("""
            UPDATE payments
            SET source = CASE
                WHEN verification_status = 'PROVIDER_VERIFIED'
                    THEN 'VERIFIED_PROVIDER_WEBHOOK'
                ELSE 'LEGACY'
            END
            WHERE source IS NULL OR trim(source) = ''
        """))
        op.alter_column(
            "payments",
            "verification_status",
            existing_type=sa.String(length=24),
            nullable=False,
            server_default=sa.text("'OWNER_RECORDED'"),
        )

    _add_missing_columns(bind, "daily_reports", [
        sa.Column("transfer_collected", sa.Numeric(12, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("cheque_collected", sa.Numeric(12, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("upi_verified_collected", sa.Numeric(12, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("upi_unverified_collected", sa.Numeric(12, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("credit_outstanding", sa.Numeric(12, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("unmatched_receipts", sa.Numeric(12, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("payment_ledger_overage", sa.Numeric(12, 2), nullable=False, server_default=sa.text("0")),
    ])


def downgrade():
    # These columns contain payment provenance and void/audit evidence.
    # Keep them on downgrade rather than silently discarding financial history.
    pass
