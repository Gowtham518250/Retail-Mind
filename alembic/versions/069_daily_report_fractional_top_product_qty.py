"""Preserve fractional quantities in daily top-product reports.

Revision ID: 069_daily_report_fractional_top_product_qty
Revises: 068_legacy_postgres_enum_name_repair
"""
from alembic import op
import sqlalchemy as sa


revision = "069_daily_report_fractional_top_product_qty"
down_revision = "068_legacy_postgres_enum_name_repair"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    inspector = sa.inspect(bind)
    if "daily_reports" not in set(inspector.get_table_names()):
        raise RuntimeError("daily_reports table is missing; cannot enable fractional report quantities.")

    columns = {
        column["name"]: column
        for column in inspector.get_columns("daily_reports")
    }
    if "top_product_qty" not in columns:
        raise RuntimeError("daily_reports.top_product_qty is missing.")

    current_type = columns["top_product_qty"]["type"]
    already_fractional = (
        isinstance(current_type, sa.Numeric)
        and getattr(current_type, "precision", None) == 12
        and getattr(current_type, "scale", None) == 3
    )
    if not already_fractional:
        op.alter_column(
            "daily_reports",
            "top_product_qty",
            existing_type=current_type,
            type_=sa.Numeric(12, 3),
            existing_nullable=columns["top_product_qty"].get("nullable", True),
        )

    final_column = next(
        column for column in sa.inspect(bind).get_columns("daily_reports")
        if column["name"] == "top_product_qty"
    )
    final_type = final_column["type"]
    if not (
        getattr(final_type, "precision", None) == 12
        and getattr(final_type, "scale", None) == 3
    ):
        raise RuntimeError("daily_reports.top_product_qty did not migrate to NUMERIC(12, 3).")


def downgrade() -> None:
    # Preserve fractional reporting history rather than truncating it back to INTEGER.
    pass
