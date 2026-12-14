"""Create seven-day owner trials and backfill existing unpaid owners."""
from alembic import op
import sqlalchemy as sa

revision = "070_seven_day_owner_trials"
down_revision = (
    "069_daily_report_fractional_top_product_qty",
    "e7a9054db41d",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "rm_shop_subscriptions",
        sa.Column("terms_accepted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "rm_shop_subscriptions",
        sa.Column("terms_version", sa.String(64), nullable=True),
    )

    op.create_table(
        "rm_shop_trials",
        sa.Column(
            "shop_id", sa.Integer(),
            sa.ForeignKey("user_details.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("day7_reminder_sent_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("ends_at > started_at", name="ck_rm_shop_trials_window"),
    )
    op.create_index("ix_rm_shop_trials_ends_at", "rm_shop_trials", ["ends_at"])

    # Existing owners without paid-subscription history receive one launch trial.
    bind = op.get_bind()
    bind.execute(sa.text("""
        INSERT INTO rm_shop_trials (shop_id, started_at, ends_at)
        SELECT u.id, NOW(), NOW() + INTERVAL '7 days'
        FROM user_details u
        WHERE UPPER(trim(u.user_type)) = 'OWNER'
          AND u.is_active = TRUE
          AND NOT EXISTS (
              SELECT 1 FROM rm_shop_subscriptions s WHERE s.shop_id = u.id
          )
        ON CONFLICT (shop_id) DO NOTHING
    """))


def downgrade() -> None:
    op.drop_index("ix_rm_shop_trials_ends_at", table_name="rm_shop_trials")
    op.drop_column("rm_shop_subscriptions", "terms_version")
    op.drop_column("rm_shop_subscriptions", "terms_accepted_at")
    op.drop_table("rm_shop_trials")
