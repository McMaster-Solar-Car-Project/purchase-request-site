"""Remember the most recent editor write without copying draft contents."""

import sqlalchemy as sa
from alembic import op

revision = "0009_draft_retries"
down_revision = "0008_local_auth"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column("claim_drafts", sa.Column("last_write", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("claim_drafts", "last_write")
