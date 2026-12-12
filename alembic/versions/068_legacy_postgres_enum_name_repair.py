"""Repair legacy PostgreSQL enum type names used by mapped ORM columns.

Revision ID: 068_legacy_postgres_enum_name_repair
Revises: 067_universal_transaction_enum_repair
"""

from alembic import op
import sqlalchemy as sa


revision = "068_legacy_postgres_enum_name_repair"
down_revision = "067_universal_transaction_enum_repair"
branch_labels = None
depends_on = None


# Each tuple is (table, column, target enum type, labels, default).
# Identifiers and enum labels are application-owned constants, never derived
# from user input or database metadata.
_ENUM_COLUMNS = (
    ("agent_escalations", "priority", "task_priority",
     ("LOW", "MEDIUM", "HIGH", "CRITICAL"), "MEDIUM"),
    ("agent_escalations", "status", "task_status",
     ("PENDING", "IN_PROGRESS", "RESOLVED", "FAILED"), "PENDING"),
    ("bank_reconciliations", "status", "bank_reconciliation_status",
     ("MATCHED", "DISCREPANCY", "PENDING"), "PENDING"),
    ("customer_credit_scores", "score_badge", "score_badge",
     ("CAUTION", "REGULAR", "TRUSTED"), "REGULAR"),
    ("online_orders", "order_status", "online_order_status",
     ("PENDING", "ACCEPTED", "DISPATCHED", "DELIVERED",
      "CANCELLED", "RETURNED", "REJECTED"), "PENDING",
     ((
         "DROP INDEX IF EXISTS ix_online_orders_upi_pending_reservation",
         "CREATE INDEX IF NOT EXISTS ix_online_orders_upi_pending_reservation "
         "ON online_orders (created_at) "
         "WHERE payment_method = 'UPI' AND payment_status = 'PENDING' "
         "AND order_status IN ('PENDING', 'ACCEPTED')",
     ),)),
    ("purchase_orders", "status", "purchase_order_status",
     ("DRAFT", "ORDERED", "SENT", "PENDING",
      "PARTIALLY_RECEIVED", "RECEIVED", "DELIVERED", "CANCELLED"), "DRAFT"),
)


def _type_exists(bind, type_name: str) -> bool:
    return bool(bind.execute(sa.text("""
        SELECT EXISTS (
            SELECT 1
            FROM pg_type t
            JOIN pg_namespace n ON n.oid = t.typnamespace
            WHERE t.typname = :type_name
              AND n.nspname = current_schema()
              AND t.typtype = 'e'
        )
    """), {"type_name": type_name}).scalar())


def _ensure_enum_type(bind, type_name: str, labels: tuple[str, ...]) -> None:
    if not _type_exists(bind, type_name):
        quoted_labels = ", ".join("'" + label.replace("'", "''") + "'" for label in labels)
        bind.execute(sa.text(
            f"CREATE TYPE {type_name} AS ENUM ({quoted_labels})"
        ))
        return

    existing = set(bind.execute(sa.text("""
        SELECT e.enumlabel
        FROM pg_type t
        JOIN pg_namespace n ON n.oid = t.typnamespace
        JOIN pg_enum e ON e.enumtypid = t.oid
        WHERE t.typname = :type_name
          AND n.nspname = current_schema()
    """), {"type_name": type_name}).scalars().all())
    missing = set(labels) - existing
    if missing:
        raise RuntimeError(
            f"{type_name} is missing required labels: {', '.join(sorted(missing))}"
        )


def _repair_enum_column(
    bind,
    *,
    table: str,
    column: str,
    type_name: str,
    labels: tuple[str, ...],
    default: str,
    index_rebuild: tuple[tuple[str, str], ...] = (),
) -> None:
    inspector = sa.inspect(bind)
    if table not in set(inspector.get_table_names()):
        return

    columns = {
        item["name"]: item
        for item in inspector.get_columns(table)
    }
    if column not in columns:
        raise RuntimeError(
            f"{table}.{column} is missing; refusing to claim enum compatibility."
        )

    _ensure_enum_type(bind, type_name, labels)

    # Fail safely when legacy rows contain values the current ORM Enum cannot
    # deserialize. Never delete or silently rewrite historical business state.
    allowed_sql = ", ".join("'" + label.replace("'", "''") + "'" for label in labels)
    invalid = bind.execute(sa.text(
        f"SELECT DISTINCT upper({column}::text) FROM {table} "
        f"WHERE {column} IS NOT NULL AND upper({column}::text) NOT IN ({allowed_sql})"
    )).scalars().all()
    if invalid:
        raise RuntimeError(
            f"{table}.{column} contains unsupported enum values: "
            + ", ".join(sorted(str(value) for value in invalid))
        )

    current_type_name = getattr(columns[column]["type"], "name", None)
    if current_type_name != type_name:
        # Partial indexes can contain enum-typed constants and block ALTER TYPE
        # because their predicates remain bound to the legacy enum. Rebuild
        # known dependent indexes around this single-column conversion.
        for drop_sql, _create_sql in index_rebuild:
            bind.execute(sa.text(drop_sql))

        # Old enum defaults are typed against the legacy enum. Drop the default
        # during conversion and re-add a target-enum default afterward.
        bind.execute(sa.text(
            f"ALTER TABLE {table} ALTER COLUMN {column} DROP DEFAULT"
        ))
        bind.execute(sa.text(
            f"ALTER TABLE {table} ALTER COLUMN {column} "
            f"TYPE {type_name} USING upper({column}::text)::{type_name}"
        ))

    for _drop_sql, create_sql in index_rebuild:
        bind.execute(sa.text(create_sql))

    bind.execute(sa.text(
        f"ALTER TABLE {table} ALTER COLUMN {column} SET DEFAULT '{default}'"
    ))

    final_column = next(
        item for item in sa.inspect(bind).get_columns(table)
        if item["name"] == column
    )
    if getattr(final_column["type"], "name", None) != type_name:
        raise RuntimeError(
            f"{table}.{column} did not migrate to {type_name}."
        )


def _repair_gift_card_status(bind) -> None:
    table = "gift_cards"
    column = "status"
    type_name = "gift_card_status"
    labels = ("ACTIVE", "REDEEMED", "EXPIRED")

    inspector = sa.inspect(bind)
    if table not in set(inspector.get_table_names()):
        return

    columns = {
        item["name"]: item
        for item in inspector.get_columns(table)
    }
    _ensure_enum_type(bind, type_name, labels)

    if "issued_date" not in columns:
        # Preserve historical issue time as unknown. New cards get the model's
        # server-side timestamp default.
        bind.execute(sa.text(
            "ALTER TABLE gift_cards ADD COLUMN issued_date TIMESTAMP"
        ))
    bind.execute(sa.text(
        "ALTER TABLE gift_cards ALTER COLUMN issued_date SET DEFAULT CURRENT_TIMESTAMP"
    ))

    if column not in columns:
        # Preserve historical lifecycle state as unknown rather than guessing
        # from is_active/current_balance; new cards default to ACTIVE.
        bind.execute(sa.text(
            "ALTER TABLE gift_cards ADD COLUMN status gift_card_status"
        ))
        bind.execute(sa.text(
            "ALTER TABLE gift_cards ALTER COLUMN status SET DEFAULT 'ACTIVE'"
        ))
        return

    allowed_sql = ", ".join("'" + label + "'" for label in labels)
    invalid = bind.execute(sa.text(
        f"SELECT DISTINCT upper(status::text) FROM gift_cards "
        f"WHERE status IS NOT NULL AND upper(status::text) NOT IN ({allowed_sql})"
    )).scalars().all()
    if invalid:
        raise RuntimeError(
            "gift_cards.status contains unsupported values: "
            + ", ".join(sorted(str(value) for value in invalid))
        )

    current_type_name = getattr(columns[column]["type"], "name", None)
    if current_type_name != type_name:
        bind.execute(sa.text(
            "ALTER TABLE gift_cards ALTER COLUMN status DROP DEFAULT"
        ))
        bind.execute(sa.text("""
            ALTER TABLE gift_cards
            ALTER COLUMN status TYPE gift_card_status
            USING upper(status::text)::gift_card_status
        """))
    bind.execute(sa.text(
        "ALTER TABLE gift_cards ALTER COLUMN status SET DEFAULT 'ACTIVE'"
    ))

    final_column = next(
        item for item in sa.inspect(bind).get_columns(table)
        if item["name"] == column
    )
    if getattr(final_column["type"], "name", None) != type_name:
        raise RuntimeError("gift_cards.status did not migrate to gift_card_status.")


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    for entry in _ENUM_COLUMNS:
        table, column, type_name, labels, default, *extra = entry
        _repair_enum_column(
            bind,
            table=table,
            column=column,
            type_name=type_name,
            labels=labels,
            default=default,
            index_rebuild=extra[0] if extra else (),
        )

    _repair_gift_card_status(bind)


def downgrade() -> None:
    # Preserve the corrected ORM-compatible types and any new status values.
    # Legacy types are intentionally retained for any older database objects.
    pass
