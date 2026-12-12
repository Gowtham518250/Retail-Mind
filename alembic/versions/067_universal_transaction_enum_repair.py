"""Repair the PostgreSQL enum used by the universal transaction journal.

Revision ID: 067_universal_transaction_enum_repair
Revises: 066_online_order_idempotency_fingerprint
"""

from alembic import op
import sqlalchemy as sa


revision = "067_universal_transaction_enum_repair"
down_revision = "066_online_order_idempotency_fingerprint"
branch_labels = None
depends_on = None

_ENUM_NAME = "universal_transaction_type"
_REQUIRED_LABELS = {"INCOME", "EXPENSE"}


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "universal_transactions" not in tables:
        type_exists = bind.execute(sa.text("""
            SELECT EXISTS (
                SELECT 1
                FROM pg_type t
                JOIN pg_namespace n ON n.oid = t.typnamespace
                WHERE t.typname = :type_name
                  AND n.nspname = current_schema()
            )
        """), {"type_name": _ENUM_NAME}).scalar()
        if not type_exists:
            bind.execute(sa.text(
                "CREATE TYPE universal_transaction_type AS ENUM ('INCOME', 'EXPENSE')"
            ))
        return

    columns = {
        column["name"]: column
        for column in inspector.get_columns("universal_transactions")
    }
    if "tx_type" not in columns:
        raise RuntimeError(
            "universal_transactions.tx_type is missing; refusing to mark the enum repair complete."
        )

    invalid_values = bind.execute(sa.text("""
        SELECT DISTINCT upper(tx_type::text)
        FROM universal_transactions
        WHERE tx_type IS NOT NULL
          AND upper(tx_type::text) NOT IN ('INCOME', 'EXPENSE')
    """)).scalars().all()
    if invalid_values:
        raise RuntimeError(
            "universal_transactions.tx_type contains unsupported values: "
            + ", ".join(sorted(str(value) for value in invalid_values))
        )

    expected_type_exists = bind.execute(sa.text("""
        SELECT EXISTS (
            SELECT 1
            FROM pg_type t
            JOIN pg_namespace n ON n.oid = t.typnamespace
            WHERE t.typname = :type_name
              AND n.nspname = current_schema()
        )
    """), {"type_name": _ENUM_NAME}).scalar()

    if not expected_type_exists:
        bind.execute(sa.text(
            "CREATE TYPE universal_transaction_type AS ENUM ('INCOME', 'EXPENSE')"
        ))
    else:
        existing_labels = set(bind.execute(sa.text("""
            SELECT e.enumlabel
            FROM pg_type t
            JOIN pg_namespace n ON n.oid = t.typnamespace
            JOIN pg_enum e ON e.enumtypid = t.oid
            WHERE t.typname = :type_name
              AND n.nspname = current_schema()
        """), {"type_name": _ENUM_NAME}).scalars().all())
        missing_labels = _REQUIRED_LABELS - existing_labels
        if missing_labels:
            raise RuntimeError(
                "universal_transaction_type exists but is missing required labels: "
                + ", ".join(sorted(missing_labels))
            )

    current_type = columns["tx_type"]["type"]
    current_type_name = getattr(current_type, "name", None)
    if current_type_name != _ENUM_NAME:
        # Convert through text so existing journal entries remain intact.
        # Keep the old enum type in place if other legacy objects depend on it.
        bind.execute(sa.text("""
            ALTER TABLE universal_transactions
            ALTER COLUMN tx_type
            TYPE universal_transaction_type
            USING upper(tx_type::text)::universal_transaction_type
        """))

    final_column = next(
        column for column in sa.inspect(bind).get_columns("universal_transactions")
        if column["name"] == "tx_type"
    )
    if getattr(final_column["type"], "name", None) != _ENUM_NAME:
        raise RuntimeError(
            "universal_transactions.tx_type did not migrate to universal_transaction_type."
        )


def downgrade() -> None:
    # Keep the corrected type and data on downgrade. Removing or recasting a
    # financial journal enum during rollback could make historical rows unreadable.
    pass
