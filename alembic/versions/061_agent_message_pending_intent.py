"""Track unresolved agent clarifications and idempotent action outcomes."""
from alembic import op
import sqlalchemy as sa


revision = "061_agent_message_pending_intent"
down_revision = "060_voice_alias_confirmation_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "agent_messages" not in inspector.get_table_names():
        return

    columns = {col["name"] for col in inspector.get_columns("agent_messages")}
    if "pending_intent" not in columns:
        op.add_column(
            "agent_messages",
            sa.Column("pending_intent", sa.String(length=20), nullable=True),
        )
    if "action_id" not in columns:
        op.add_column(
            "agent_messages",
            sa.Column("action_id", sa.String(length=36), nullable=True),
        )

    unique_constraints = {
        item.get("name") for item in sa.inspect(bind).get_unique_constraints("agent_messages")
    }
    if "uq_agent_messages_action_id" not in unique_constraints:
        op.create_unique_constraint(
            "uq_agent_messages_action_id",
            "agent_messages",
            ["action_id"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "agent_messages" not in inspector.get_table_names():
        return

    unique_constraints = {
        item.get("name") for item in inspector.get_unique_constraints("agent_messages")
    }
    if "uq_agent_messages_action_id" in unique_constraints:
        op.drop_constraint(
            "uq_agent_messages_action_id",
            "agent_messages",
            type_="unique",
        )

    columns = {col["name"] for col in sa.inspect(bind).get_columns("agent_messages")}
    if "action_id" in columns:
        op.drop_column("agent_messages", "action_id")
    if "pending_intent" in columns:
        op.drop_column("agent_messages", "pending_intent")
