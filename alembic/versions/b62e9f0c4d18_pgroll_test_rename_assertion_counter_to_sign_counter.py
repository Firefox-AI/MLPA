"""pgroll test: rename public_keys.assertion_counter -> sign_counter

Breaking for code that still reads/writes `assertion_counter` when applied
directly. Under pgroll, the previous version keeps seeing `assertion_counter`
while public_b62e9f0c4d18 exposes `sign_counter`, so both code versions run
side by side until `pgroll complete`.

Revision ID: b62e9f0c4d18
Revises: f3c81e6d2a47
Create Date: 2026-12-10

"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "b62e9f0c4d18"
down_revision = "f3c81e6d2a47"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("public_keys", "assertion_counter", new_column_name="sign_counter")


def downgrade() -> None:
    op.alter_column("public_keys", "sign_counter", new_column_name="assertion_counter")
