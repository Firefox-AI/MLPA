"""pgroll test: rename public_keys.assert_counter -> key_counter

Breaking for code that still reads/writes `assert_counter` when applied directly.
Under pgroll, the previous version keeps seeing `assert_counter` while
public_85e2ecbadadf exposes `key_counter`, so both code versions run side
by side until `pgroll complete`.

Revision ID: 85e2ecbadadf
Revises: 905563f736ef
Create Date: 2026-12-15

"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "85e2ecbadadf"
down_revision = "905563f736ef"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("public_keys", "assert_counter", new_column_name="key_counter")


def downgrade() -> None:
    op.alter_column("public_keys", "key_counter", new_column_name="assert_counter")
