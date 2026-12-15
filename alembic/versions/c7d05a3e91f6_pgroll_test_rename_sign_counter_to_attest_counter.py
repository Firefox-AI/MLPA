"""pgroll test: rename public_keys.sign_counter -> attest_counter

Breaking for code that still reads/writes `sign_counter` when applied directly.
Under pgroll, the previous version keeps seeing `sign_counter` while
public_c7d05a3e91f6 exposes `attest_counter`, so both code versions run side
by side until `pgroll complete`.

Revision ID: c7d05a3e91f6
Revises: b62e9f0c4d18
Create Date: 2026-12-11

"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "c7d05a3e91f6"
down_revision = "b62e9f0c4d18"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("public_keys", "sign_counter", new_column_name="attest_counter")


def downgrade() -> None:
    op.alter_column("public_keys", "attest_counter", new_column_name="sign_counter")
