"""Create the explicit platform administrator membership allowlist."""
from alembic import op
import sqlalchemy as sa


revision = "073_platform_admin_memberships"
down_revision = "072_jwt_token_fingerprints"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "platform_admins",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("user_details.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "is_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("user_id", name="uq_platform_admins_user_id"),
    )
    op.create_index(
        "ix_platform_admins_active",
        "platform_admins",
        ["is_active"],
    )


def downgrade() -> None:
    op.drop_index("ix_platform_admins_active", table_name="platform_admins")
    op.drop_table("platform_admins")
