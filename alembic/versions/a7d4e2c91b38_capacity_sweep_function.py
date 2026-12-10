"""Capacity: sweep as a SQL function, so a k8s CronJob runs it

Revision ID: a7d4e2c91b38
Revises: e5b8c2f17a90
Create Date: 2026-12-09

"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "a7d4e2c91b38"
down_revision = "e5b8c2f17a90"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Nullable without default, so this is metadata-only. NULL last_swept_at =
    # never swept, sweep_window_seconds is seeded by MLPA on startup.
    # The ACCESS EXCLUSIVE lock would queue every admission behind it while it
    # waits, so give up fast and let the deploy retry instead.
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.execute(
        "ALTER TABLE mlpa_user_capacity"
        " ADD COLUMN last_swept_at TIMESTAMPTZ,"
        " ADD COLUMN sweep_window_seconds INTEGER"
    )
    # Locks the capacity row before any claim row (same order as admission, so
    # no deadlock). The DELETE and the decrement are one transaction, and
    # count(*) only has the rows this DELETE removed, so the counter can't drift.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION mlpa_expire_inactive_claims(p_capacity_id integer)
        RETURNS bigint LANGUAGE plpgsql AS $$
        DECLARE
            window_s integer;
            expired bigint;
        BEGIN
            UPDATE mlpa_user_capacity SET last_swept_at = NOW()
            WHERE id = p_capacity_id
            RETURNING sweep_window_seconds INTO window_s;
            IF window_s IS NULL THEN
                RAISE EXCEPTION 'capacity row % missing or not seeded', p_capacity_id;
            END IF;

            WITH expired_rows AS (
                DELETE FROM mlpa_user_capacity_identities
                WHERE capacity_id = p_capacity_id
                  AND COALESCE(last_seen_at, created_at)
                      < NOW() - make_interval(secs => window_s)
                RETURNING 1
            )
            SELECT count(*) INTO expired FROM expired_rows;

            UPDATE mlpa_user_capacity
            SET current_identities = GREATEST(current_identities - expired, 0),
                updated_at = NOW()
            WHERE id = p_capacity_id;
            RETURN expired;
        END $$
        """
    )


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS mlpa_expire_inactive_claims(integer)")
    op.execute(
        "ALTER TABLE mlpa_user_capacity"
        " DROP COLUMN last_swept_at, DROP COLUMN sweep_window_seconds"
    )
