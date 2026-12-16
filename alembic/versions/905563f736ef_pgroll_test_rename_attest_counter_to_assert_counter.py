"""pgroll test: rename public_keys.attest_counter -> assert_counter

Breaking for code that still reads/writes `attest_counter` when applied directly.
Under pgroll, the previous version keeps seeing `attest_counter` while
public_905563f736ef exposes `assert_counter`, so both code versions run side
by side until `pgroll complete`.

Revision ID: 905563f736ef
Revises: c7d05a3e91f6
Create Date: 2026-12-15

"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "905563f736ef"
down_revision = "c7d05a3e91f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("public_keys", "attest_counter", new_column_name="assert_counter")


def downgrade() -> None:
    op.alter_column("public_keys", "assert_counter", new_column_name="attest_counter")
