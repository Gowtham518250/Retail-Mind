"""Replace stored bearer credentials with one-way fingerprints.

Existing sessions remain usable: fingerprints are backfilled before plaintext
values are cleared. Session tokens are generated with cryptographically secure
randomness, so these digests are not vulnerable to short-code guessing.
"""
import hashlib

from alembic import op
import sqlalchemy as sa


revision = "072_jwt_token_fingerprints"
down_revision = "071_worker_account_shop_mapping"
branch_labels = None
depends_on = None


def _fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _migrate_token_column(table_name: str, raw_column: str, digest_column: str) -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if table_name not in set(inspector.get_table_names()):
        raise RuntimeError(f"Required session table {table_name} is missing.")

    columns = {item["name"] for item in inspector.get_columns(table_name)}
    if digest_column not in columns:
        op.add_column(table_name, sa.Column(digest_column, sa.String(length=64), nullable=True))
    if raw_column not in columns:
        raise RuntimeError(f"Required legacy column {table_name}.{raw_column} is missing.")

    # Make the legacy raw column nullable before clearing it. Updating a
    # NOT-NULL column to NULL first would fail on PostgreSQL.
    op.alter_column(
        table_name,
        raw_column,
        existing_type=sa.String(length=500),
        nullable=True,
    )

    table = sa.table(
        table_name,
        sa.column("id", sa.Integer),
        sa.column(raw_column, sa.String(length=500)),
        sa.column(digest_column, sa.String(length=64)),
    )
    rows = bind.execute(
        sa.select(table.c.id, table.c[raw_column]).where(table.c[digest_column].is_(None))
    ).fetchall()
    for row_id, raw_value in rows:
        if not raw_value:
            raise RuntimeError(
                f"Cannot fingerprint an empty {table_name}.{raw_column} for row {row_id}."
            )
        bind.execute(
            table.update()
            .where(table.c.id == row_id)
            .values({digest_column: _fingerprint(str(raw_value)), raw_column: None})
        )

    remaining = bind.execute(
        sa.select(sa.func.count()).select_from(table).where(table.c[digest_column].is_(None))
    ).scalar_one()
    if remaining:
        raise RuntimeError(f"{table_name}.{digest_column} backfill is incomplete.")

    # Clear every remaining raw credential too. This covers interrupted or
    # manually partially backfilled environments where a digest already exists.
    bind.execute(table.update().where(table.c[raw_column].is_not(None)).values({raw_column: None}))

    op.alter_column(
        table_name, raw_column,
        existing_type=sa.String(length=500),
        nullable=True,
    )
    op.alter_column(
        table_name, digest_column,
        existing_type=sa.String(length=64),
        nullable=False,
    )

    # A previous staged attempt may already have created the uniqueness
    # constraint/index. Avoid a duplicate DDL failure while keeping the digest
    # unique in all supported starting states.
    inspector = sa.inspect(bind)
    unique_column_sets = {
        tuple(item.get("column_names") or [])
        for item in inspector.get_unique_constraints(table_name)
    }
    unique_column_sets.update(
        tuple(item.get("column_names") or [])
        for item in inspector.get_indexes(table_name)
        if item.get("unique")
    )
    if (digest_column,) not in unique_column_sets:
        op.create_unique_constraint(
            f"uq_{table_name}_{digest_column}", table_name, [digest_column]
        )


def upgrade() -> None:
    _migrate_token_column("refresh_tokens", "token", "token_hash")
    _migrate_token_column("session_tokens", "access_token", "access_token_hash")


def downgrade() -> None:
    # Raw bearer credentials cannot be reconstructed from their fingerprints.
    raise RuntimeError("Irreversible security migration: plaintext credentials cannot be restored.")
