"""Give Firebase identities a separate namespace and retire previous sessions."""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "0007_firebase"
down_revision = "0006_member_ids"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column("users", sa.Column("firebase_uid", sa.String(255)))
    op.create_unique_constraint("users_firebase_uid_key", "users", ["firebase_uid"])
    op.execute("""
        UPDATE users SET enabled=false, session_version=session_version+1
        WHERE enabled OR clerk_user_id IS NOT NULL
    """)
    op.drop_column("users", "clerk_user_id")


def downgrade() -> None:
    raise CommandError("Provider identities cannot be converted. Restore the backup.")
