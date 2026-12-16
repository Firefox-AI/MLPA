"""pgroll test: rename public_keys.counter -> sign_count

Breaking for code that still reads/writes `counter` when applied directly.
Under pgroll, v1 keeps using the physical `counter` column in `public` while
v2's version schema (public_a9d4c7e1b382) exposes `sign_count`, so both code
versions run side by side until `pgroll complete`.

Revision ID: a9d4c7e1b382
Revises: d7a3e91b5c20
Create Date: 2026-12-10

"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "a9d4c7e1b382"
down_revision = "d7a3e91b5c20"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("public_keys", "counter", new_column_name="sign_count")


def downgrade() -> None:
    op.alter_column("public_keys", "sign_count", new_column_name="counter")
