"""Capacity: last_swept_at, lease so one pod sweeps per interval

Revision ID: f3c9a1d4b7e2
Revises: e5b8c2f17a90
Create Date: 2026-12-08

"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "f3c9a1d4b7e2"
down_revision = "e5b8c2f17a90"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Nullable without default, so this is metadata-only. NULL = never swept.
    # The ACCESS EXCLUSIVE lock would queue every admission behind it while it
    # waits, so give up fast and let the deploy retry instead.
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.execute("ALTER TABLE mlpa_user_capacity ADD COLUMN last_swept_at TIMESTAMPTZ")


def downgrade() -> None:
    op.execute("ALTER TABLE mlpa_user_capacity DROP COLUMN last_swept_at")
