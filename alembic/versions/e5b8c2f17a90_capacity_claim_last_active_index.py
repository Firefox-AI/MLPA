"""Capacity claims: index for the inactive-claim sweep

Revision ID: e5b8c2f17a90
Revises: d7a3e91b5c20
Create Date: 2026-12-08

"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "e5b8c2f17a90"
down_revision = "d7a3e91b5c20"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The sweep deletes claims by last activity and recounts per capacity_id.
    # CONCURRENTLY so admissions keep writing claims during the build.
    with op.get_context().autocommit_block():
        op.execute(
            """
            CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_capacity_identities_last_active
            ON mlpa_user_capacity_identities (
                capacity_id, (COALESCE(last_seen_at, created_at))
            )
            """
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(
            "DROP INDEX CONCURRENTLY IF EXISTS ix_capacity_identities_last_active"
        )
