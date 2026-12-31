"""Replace Firebase identities with local Argon2id passwords and DB sessions."""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "0008_local_auth"
down_revision = "0007_firebase"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column("users", sa.Column("password_hash", sa.Text(), nullable=True))
    # A Firebase revocation may not be reflected locally. Review each retained
    # sign-in address before allowing recovery. Legacy roles never granted access.
    op.execute("UPDATE users SET enabled=false, session_version=session_version+1")
    op.execute("UPDATE users SET role='member' WHERE role='admin'")
    op.drop_constraint("users_firebase_uid_key", "users", type_="unique")
    op.drop_column("users", "firebase_uid")

    # Normalize retained login_email values and clear any duplicates before indexing.
    op.execute("""
        UPDATE users
        SET login_email = NULLIF(lower(btrim(login_email)), '')
        WHERE login_email IS NOT NULL
    """)
    op.execute("""
        UPDATE users
        SET login_email = NULL
        WHERE login_email IN (
            SELECT login_email
            FROM users
            WHERE login_email IS NOT NULL
            GROUP BY login_email
            HAVING count(*) > 1
        )
    """)
    op.create_unique_constraint("users_login_email_key", "users", ["login_email"])

    op.create_table(
        "user_sessions",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("csrf_token", sa.String(64), nullable=False),
        sa.Column("skipped_invites", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_user_sessions_user_id", "user_sessions", ["user_id"])

    op.create_table(
        "auth_tokens",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("purpose", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("purpose IN ('invite', 'reset')", name="auth_token_purpose"),
    )
    op.create_index("ix_auth_tokens_user_id", "auth_tokens", ["user_id"], unique=True)


def downgrade() -> None:
    raise CommandError(
        "Local auth credentials cannot be converted back to Firebase. Restore the backup."
    )
