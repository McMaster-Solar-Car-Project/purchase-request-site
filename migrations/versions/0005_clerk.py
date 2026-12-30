"""Retire local credentials. No contact address proves ownership of a claim."""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "0005_clerk"
down_revision = "0004_claim_drafts"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column("users", sa.Column("clerk_user_id", sa.String(255)))
    op.create_unique_constraint("users_clerk_user_id_key", "users", ["clerk_user_id"])
    # Preserve previous login addresses for operator lookup only. Recycled
    # addresses must never select an owner or block a different Clerk identity.
    op.drop_constraint("users_login_email_key", "users", type_="unique")
    op.execute("UPDATE users SET enabled=false, session_version=session_version+1")
    op.drop_table("account_links")
    op.drop_column("users", "password_hash")
    op.drop_column("users", "email_verified")


def downgrade() -> None:
    raise CommandError("Local passwords and recovery links cannot be restored.")
