"""Add persistent agent_drafts and agent_draft_audits tables.

Revision ID: 064_agent_universal_drafts
Revises: 063_preproduction_integrity_hardening
"""
from alembic import op
import sqlalchemy as sa

revision = "064_agent_universal_drafts"
down_revision = "063_preproduction_integrity_hardening"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "agent_drafts" not in tables:
        op.create_table(
            "agent_drafts",
            sa.Column("id", sa.String(length=36), primary_key=True, nullable=False),
            sa.Column(
                "user_id",
                sa.Integer(),
                sa.ForeignKey("user_details.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "conversation_id",
                sa.String(length=36),
                sa.ForeignKey("agent_conversations.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("workflow", sa.String(length=60), nullable=False),
            sa.Column("draft_type", sa.String(length=60), nullable=False),
            sa.Column("title", sa.String(length=160), nullable=False),
            sa.Column("note", sa.Text(), nullable=True),
            sa.Column(
                "status",
                sa.String(length=24),
                nullable=False,
                server_default="needs_input",
            ),
            sa.Column("fields", sa.JSON(), nullable=False),
            sa.Column("items", sa.JSON(), nullable=True),
            sa.Column("steps", sa.JSON(), nullable=True),
            sa.Column("missing_fields", sa.JSON(), nullable=False),
            sa.Column("ambiguous_fields", sa.JSON(), nullable=False),
            sa.Column("validation_errors", sa.JSON(), nullable=False),
            sa.Column(
                "requires_confirmation",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("true"),
            ),
            sa.Column(
                "source_channel",
                sa.String(length=20),
                nullable=False,
                server_default="text",
            ),
            sa.Column("pending_action_id", sa.String(length=36), nullable=True),
            sa.Column("execution_idempotency_key", sa.String(length=128), nullable=True),
            sa.Column("execution_result", sa.JSON(), nullable=True),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("approved_at", sa.DateTime(), nullable=True),
            sa.Column("executed_at", sa.DateTime(), nullable=True),
            sa.Column("cancelled_at", sa.DateTime(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.UniqueConstraint(
                "user_id",
                "execution_idempotency_key",
                name="uq_agent_draft_user_exec_key",
            ),
        )
        op.create_index("ix_agent_drafts_user_id", "agent_drafts", ["user_id"])
        op.create_index(
            "ix_agent_drafts_conversation_id", "agent_drafts", ["conversation_id"]
        )
        op.create_index("ix_agent_drafts_workflow", "agent_drafts", ["workflow"])
        op.create_index(
            "ix_agent_drafts_pending_action_id", "agent_drafts", ["pending_action_id"]
        )
        op.create_index(
            "ix_agent_drafts_user_status", "agent_drafts", ["user_id", "status"]
        )
        op.create_index(
            "ix_agent_drafts_expiry", "agent_drafts", ["status", "expires_at"]
        )

    if "agent_draft_audits" not in tables:
        op.create_table(
            "agent_draft_audits",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "draft_id",
                sa.String(length=36),
                sa.ForeignKey("agent_drafts.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "user_id",
                sa.Integer(),
                sa.ForeignKey("user_details.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("event", sa.String(length=40), nullable=False),
            sa.Column("previous_status", sa.String(length=24), nullable=True),
            sa.Column("new_status", sa.String(length=24), nullable=False),
            sa.Column("details", sa.JSON(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.func.now(),
            ),
        )
        op.create_index(
            "ix_agent_draft_audits_draft_id", "agent_draft_audits", ["draft_id"]
        )
        op.create_index(
            "ix_agent_draft_audits_user_id", "agent_draft_audits", ["user_id"]
        )
        op.create_index(
            "ix_agent_draft_audits_draft_created",
            "agent_draft_audits",
            ["draft_id", "created_at", "id"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "agent_draft_audits" in tables:
        op.drop_table("agent_draft_audits")
    if "agent_drafts" in tables:
        op.drop_table("agent_drafts")
