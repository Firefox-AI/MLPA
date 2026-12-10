"""pgroll test: rename public_keys.sign_count -> assertion_counter

Breaking for code that still reads/writes `sign_count` when applied directly.
Under pgroll, the previous version keeps seeing `sign_count` while
public_f3c81e6d2a47 exposes `assertion_counter`, so both code versions run side
by side until `pgroll complete`.

Revision ID: f3c81e6d2a47
Revises: a9d4c7e1b382
Create Date: 2026-12-10

"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "f3c81e6d2a47"
down_revision = "a9d4c7e1b382"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("public_keys", "sign_count", new_column_name="assertion_counter")


def downgrade() -> None:
    op.alter_column("public_keys", "assertion_counter", new_column_name="sign_count")
