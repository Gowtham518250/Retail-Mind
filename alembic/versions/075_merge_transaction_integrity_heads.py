"""Merge Retail Mind's backup-integrity and transaction-closeout migration heads.

Revision ID: 075_merge_transaction_integrity_heads
Revises: 069_transaction_integrity_closeout, 074_backup_integrity_checksums

This no-op merge revision preserves both additive migration histories:
- 069 adds invoice void metadata, payment provenance, and daily close fields.
- 074 adds checksums to tracked backup records.
"""
revision = "075_merge_transaction_integrity_heads"
down_revision = (
    "069_transaction_integrity_closeout",
    "074_backup_integrity_checksums",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    # This is a merge point only. The parent migrations own their schema changes.
    pass
