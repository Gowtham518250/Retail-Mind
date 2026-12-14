"""Ensure the legacy worker-login-to-shop ownership map exists.

The plural workers table is the shop staff roster. The singular worker table
maps a worker's user_details account ID to its owning shop account ID.
"""
from alembic import op

revision = "071_worker_account_shop_mapping"
down_revision = "070_seven_day_owner_trials"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # This table existed in the original production SQL bootstrap but was not
    # part of the Alembic chain. Create it for fresh databases and safely repair
    # databases where the legacy table exists with only part of its columns.
    op.execute("""
        CREATE TABLE IF NOT EXISTS worker (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES user_details(id) ON DELETE CASCADE,
            shop_id INTEGER NOT NULL REFERENCES user_details(id) ON DELETE CASCADE,
            role VARCHAR(100),
            hourly_rate NUMERIC(10, 2),
            total_hours_worked FLOAT DEFAULT 0.0,
            is_active BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    op.execute("""
        ALTER TABLE worker
        ADD COLUMN IF NOT EXISTS user_id INTEGER REFERENCES user_details(id) ON DELETE CASCADE
    """)
    op.execute("""
        ALTER TABLE worker
        ADD COLUMN IF NOT EXISTS shop_id INTEGER REFERENCES user_details(id) ON DELETE CASCADE
    """)
    op.execute("""
        ALTER TABLE worker
        ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE
    """)
    op.execute("UPDATE worker SET is_active = TRUE WHERE is_active IS NULL")
    op.execute("ALTER TABLE worker ALTER COLUMN is_active SET DEFAULT TRUE")
    op.execute("ALTER TABLE worker ALTER COLUMN is_active SET NOT NULL")
    op.execute("CREATE INDEX IF NOT EXISTS idx_worker_user_id ON worker(user_id)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_worker_shop_id ON worker(shop_id)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_worker_user_active ON worker(user_id, is_active)")


def downgrade() -> None:
    # Keep this ownership map on downgrade: deleting it could orphan existing
    # worker accounts and break their tenant authorization.
    pass
