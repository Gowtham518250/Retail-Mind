"""Preserve worker seller/history attribution after physical deletion.

Revision ID: 078_worker_hard_delete_history
Revises: 077_worker_pin_per_shop
"""
from alembic import op
import sqlalchemy as sa

revision = "078_worker_hard_delete_history"
down_revision = "077_worker_pin_per_shop"
branch_labels = None
depends_on = None


def _tables(bind):
    return set(sa.inspect(bind).get_table_names())


def _columns(bind, table):
    if table not in _tables(bind):
        return set()
    return {item["name"] for item in sa.inspect(bind).get_columns(table)}


def _add_column(bind, table, column):
    if column.name not in _columns(bind, table):
        op.add_column(table, column)


def _create_index(bind, name, table, columns, unique=False):
    indexes = {item.get("name") for item in sa.inspect(bind).get_indexes(table)}
    if name not in indexes:
        op.create_index(name, table, columns, unique=unique)


def upgrade():
    bind = op.get_bind()
    tables = _tables(bind)
    required = {"workers", "invoices", "sales", "attendance", "leave_requests", "user_details"}
    missing = required - tables
    if missing:
        raise RuntimeError("Required worker-history tables are missing: " + ", ".join(sorted(missing)))

    _add_column(bind, "invoices", sa.Column("sold_by_worker_id_snapshot", sa.Integer(), nullable=True))
    _add_column(bind, "invoices", sa.Column("sold_by_worker_name_snapshot", sa.String(100), nullable=True))
    _add_column(bind, "sales", sa.Column("seller_attribution_source", sa.String(32), nullable=False, server_default="OWNER"))
    _add_column(bind, "sales", sa.Column("sold_by_worker_id", sa.Integer(), nullable=True))
    _add_column(bind, "sales", sa.Column("sold_by_worker_id_snapshot", sa.Integer(), nullable=True))
    _add_column(bind, "sales", sa.Column("sold_by_worker_name_snapshot", sa.String(100), nullable=True))
    _add_column(bind, "attendance", sa.Column("worker_id_snapshot", sa.Integer(), nullable=True))
    _add_column(bind, "attendance", sa.Column("worker_name_snapshot", sa.String(100), nullable=True))
    _add_column(bind, "leave_requests", sa.Column("worker_id_snapshot", sa.Integer(), nullable=True))
    _add_column(bind, "leave_requests", sa.Column("worker_name_snapshot", sa.String(100), nullable=True))

    if "worker_identity_archive" not in tables:
        op.create_table(
            "worker_identity_archive",
            sa.Column("worker_id", sa.Integer(), primary_key=True),
            sa.Column("shop_id", sa.Integer(), sa.ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False),
            sa.Column("worker_name", sa.String(100), nullable=False),
            sa.Column("position", sa.String(100), nullable=True),
            sa.Column("salary", sa.Numeric(10, 2), nullable=True),
            sa.Column("join_date", sa.Date(), nullable=True),
            sa.Column("deleted_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        )
    if "worker_offline_attribution_proofs" not in tables:
        op.create_table(
            "worker_offline_attribution_proofs",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("worker_id", sa.Integer(), nullable=False),
            sa.Column("shop_id", sa.Integer(), sa.ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False),
            sa.Column("session_id", sa.Integer(), nullable=False),
            sa.Column("worker_name", sa.String(100), nullable=False),
            sa.Column("billing_auth_version", sa.Integer(), nullable=False),
            sa.Column("offline_attribution_hash", sa.String(64), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        )

    # Backfill current and historical worker identities before deletion can
    # trigger the existing SET NULL foreign keys.
    op.execute(sa.text("""
        UPDATE invoices AS i
        SET sold_by_worker_id_snapshot = i.sold_by_worker_id,
            sold_by_worker_name_snapshot = w.name
        FROM workers AS w
        WHERE i.sold_by_worker_id = w.id
          AND i.seller_attribution_source = 'AUTHENTICATED_WORKER'
    """))
    op.execute(sa.text("""
        UPDATE attendance AS a
        SET worker_id_snapshot = a.worker_id,
            worker_name_snapshot = w.name
        FROM workers AS w
        WHERE a.worker_id = w.id
    """))
    op.execute(sa.text("""
        UPDATE leave_requests AS l
        SET worker_id_snapshot = l.worker_id,
            worker_name_snapshot = w.name
        FROM workers AS w
        WHERE l.worker_id = w.id
    """))
    op.execute(sa.text("UPDATE sales SET seller_attribution_source = 'OWNER' WHERE seller_attribution_source IS NULL"))

    for name, table, columns, unique in [
        ("ix_invoices_sold_by_worker_id_snapshot", "invoices", ["sold_by_worker_id_snapshot"], False),
        ("ix_sales_sold_by_worker_id", "sales", ["sold_by_worker_id"], False),
        ("ix_sales_sold_by_worker_id_snapshot", "sales", ["sold_by_worker_id_snapshot"], False),
        ("ix_attendance_worker_id_snapshot", "attendance", ["worker_id_snapshot"], False),
        ("ix_leave_requests_worker_id_snapshot", "leave_requests", ["worker_id_snapshot"], False),
        ("ix_worker_identity_archive_shop_id", "worker_identity_archive", ["shop_id"], False),
        ("ix_worker_offline_attribution_proofs_worker_id", "worker_offline_attribution_proofs", ["worker_id"], False),
        ("ix_worker_offline_attribution_proofs_shop_id", "worker_offline_attribution_proofs", ["shop_id"], False),
        ("ix_worker_offline_attribution_proofs_session_id", "worker_offline_attribution_proofs", ["session_id"], False),
        ("ix_worker_offline_attribution_proofs_expires_at", "worker_offline_attribution_proofs", ["expires_at"], False),
        ("uq_worker_offline_proof_hash", "worker_offline_attribution_proofs", ["offline_attribution_hash"], True),
        ("ix_worker_offline_proof_lookup", "worker_offline_attribution_proofs", ["shop_id", "worker_id", "session_id", "expires_at"], False),
    ]:
        _create_index(bind, name, table, columns, unique)


def downgrade():
    bind = op.get_bind()
    tables = _tables(bind)
    for table, indexes in {
        "worker_offline_attribution_proofs": ["ix_worker_offline_proof_lookup", "uq_worker_offline_proof_hash", "ix_worker_offline_attribution_proofs_expires_at", "ix_worker_offline_attribution_proofs_session_id", "ix_worker_offline_attribution_proofs_shop_id", "ix_worker_offline_attribution_proofs_worker_id"],
        "worker_identity_archive": ["ix_worker_identity_archive_shop_id"],
        "leave_requests": ["ix_leave_requests_worker_id_snapshot"],
        "attendance": ["ix_attendance_worker_id_snapshot"],
        "sales": ["ix_sales_sold_by_worker_id_snapshot", "ix_sales_sold_by_worker_id"],
        "invoices": ["ix_invoices_sold_by_worker_id_snapshot"],
    }.items():
        if table in tables:
            existing = {item.get("name") for item in sa.inspect(bind).get_indexes(table)}
            for index in indexes:
                if index in existing:
                    op.drop_index(index, table_name=table)
    for table in ("worker_offline_attribution_proofs", "worker_identity_archive"):
        if table in tables:
            op.drop_table(table)
    for table, columns in {
        "invoices": ["sold_by_worker_id_snapshot", "sold_by_worker_name_snapshot"],
        "sales": ["seller_attribution_source", "sold_by_worker_id", "sold_by_worker_id_snapshot", "sold_by_worker_name_snapshot"],
        "attendance": ["worker_id_snapshot", "worker_name_snapshot"],
        "leave_requests": ["worker_id_snapshot", "worker_name_snapshot"],
    }.items():
        existing = _columns(bind, table)
        for column in reversed(columns):
            if column in existing:
                op.drop_column(table, column)
