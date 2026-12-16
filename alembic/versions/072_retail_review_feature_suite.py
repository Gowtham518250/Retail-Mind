"""Add landed-cost, returns, purchase OCR and staff permission profile records.

Revision ID: 072_retail_review_feature_suite
Revises: 071_worker_account_shop_mapping
"""
from alembic import op
import sqlalchemy as sa

revision = "072_retail_review_feature_suite"
down_revision = "071_worker_account_shop_mapping"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS wholesale_price NUMERIC(10,2) NOT NULL DEFAULT 0")
    op.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS hsn_code VARCHAR(16)")
    op.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS barcode VARCHAR(50)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_products_hsn_code ON products (hsn_code)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_products_barcode ON products (barcode)")

    op.create_table(
        "purchase_cost_allocations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("shop_id", sa.Integer(), sa.ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False),
        sa.Column("purchase_order_id", sa.Integer(), sa.ForeignKey("purchase_orders.id", ondelete="CASCADE"), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("freight_cost", sa.Numeric(12, 2), nullable=False, server_default="0"),
        sa.Column("other_costs", sa.Numeric(12, 2), nullable=False, server_default="0"),
        sa.Column("allocation_method", sa.String(24), nullable=False),
        sa.Column("allocations_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("shop_id", "idempotency_key", name="uq_purchase_cost_shop_idempotency"),
    )
    op.create_index("ix_purchase_cost_allocations_shop_id", "purchase_cost_allocations", ["shop_id"])
    op.create_index("ix_purchase_cost_allocations_purchase_order_id", "purchase_cost_allocations", ["purchase_order_id"])

    op.create_table(
        "sales_returns",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("shop_id", sa.Integer(), sa.ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False),
        sa.Column("invoice_id", sa.Integer(), sa.ForeignKey("invoices.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("credit_note_number", sa.String(80), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="ISSUED"),
        sa.Column("reason", sa.String(200), nullable=False),
        sa.Column("total_amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("refund_status", sa.String(24), nullable=False, server_default="NOT_REFUNDED"),
        sa.Column("refund_amount", sa.Numeric(12, 2), nullable=False, server_default="0"),
        sa.Column("refund_method", sa.String(40)),
        sa.Column("refund_reference", sa.String(120)),
        sa.Column("refund_recorded_at", sa.DateTime()),
        sa.Column("refunds_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("lines_json", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("shop_id", "idempotency_key", name="uq_sales_return_shop_idempotency"),
        sa.UniqueConstraint("shop_id", "credit_note_number", name="uq_sales_return_shop_credit_note"),
    )
    op.create_index("ix_sales_returns_shop_id", "sales_returns", ["shop_id"])
    op.create_index("ix_sales_returns_invoice_id", "sales_returns", ["invoice_id"])

    op.create_table(
        "purchase_invoice_imports",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("shop_id", sa.Integer(), sa.ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False),
        sa.Column("supplier_name", sa.String(100)),
        sa.Column("invoice_number", sa.String(80)),
        sa.Column("status", sa.String(20), nullable=False, server_default="PREVIEW"),
        sa.Column("extracted_json", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.String(128)),
        sa.Column("purchase_order_id", sa.Integer(), sa.ForeignKey("purchase_orders.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("shop_id", "idempotency_key", name="uq_purchase_invoice_import_shop_idempotency"),
    )
    op.create_index("ix_purchase_invoice_imports_shop_id", "purchase_invoice_imports", ["shop_id"])

    op.create_table(
        "worker_role_policies",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("shop_id", sa.Integer(), sa.ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False),
        sa.Column("worker_id", sa.Integer(), sa.ForeignKey("workers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("role_code", sa.String(32), nullable=False),
        sa.Column("permissions_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("shop_id", "worker_id", name="uq_worker_role_policy_shop_worker"),
    )
    op.create_index("ix_worker_role_policies_shop_id", "worker_role_policies", ["shop_id"])
    op.create_index("ix_worker_role_policies_worker_id", "worker_role_policies", ["worker_id"])


def downgrade() -> None:
    op.drop_index("ix_worker_role_policies_worker_id", table_name="worker_role_policies")
    op.drop_index("ix_worker_role_policies_shop_id", table_name="worker_role_policies")
    op.drop_table("worker_role_policies")
    op.drop_index("ix_purchase_invoice_imports_shop_id", table_name="purchase_invoice_imports")
    op.drop_table("purchase_invoice_imports")
    op.drop_index("ix_sales_returns_invoice_id", table_name="sales_returns")
    op.drop_index("ix_sales_returns_shop_id", table_name="sales_returns")
    op.drop_table("sales_returns")
    op.drop_index("ix_purchase_cost_allocations_purchase_order_id", table_name="purchase_cost_allocations")
    op.drop_index("ix_purchase_cost_allocations_shop_id", table_name="purchase_cost_allocations")
    op.drop_table("purchase_cost_allocations")
    op.execute("DROP INDEX IF EXISTS ix_products_barcode")
    op.execute("DROP INDEX IF EXISTS ix_products_hsn_code")
    op.execute("ALTER TABLE products DROP COLUMN IF EXISTS barcode")
    op.execute("ALTER TABLE products DROP COLUMN IF EXISTS hsn_code")
    op.execute("ALTER TABLE products DROP COLUMN IF EXISTS wholesale_price")
