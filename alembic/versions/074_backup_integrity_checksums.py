"""Add archive integrity checksums to tracked backups."""
from alembic import op
import sqlalchemy as sa


revision = "074_backup_integrity_checksums"
down_revision = "073_platform_admin_memberships"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "backup_records" not in set(inspector.get_table_names()):
        raise RuntimeError("Required backup_records table is missing.")
    columns = {column["name"] for column in inspector.get_columns("backup_records")}
    if "sha256_checksum" not in columns:
        op.add_column(
            "backup_records",
            sa.Column("sha256_checksum", sa.String(length=64), nullable=True),
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "backup_records" in set(inspector.get_table_names()):
        columns = {column["name"] for column in inspector.get_columns("backup_records")}
        if "sha256_checksum" in columns:
            op.drop_column("backup_records", "sha256_checksum")
