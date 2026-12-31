"""Replace plaintext credentials and separate identity from Finance contacts."""

from collections import Counter

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError
from argon2 import PasswordHasher, Type

from src.core.identity import normalize_email

revision = "0002_accounts"
down_revision = "0001_legacy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    db.exec_driver_sql("SET LOCAL lock_timeout = '10s'")
    db.exec_driver_sql("LOCK TABLE users IN ACCESS EXCLUSIVE MODE")
    op.add_column("users", sa.Column("login_email", sa.String(255)))
    op.add_column("users", sa.Column("password_hash", sa.Text()))
    for name in ("email_verified", "enabled"):
        op.add_column(
            "users",
            sa.Column(name, sa.Boolean(), nullable=False, server_default="false"),
        )
    op.add_column(
        "users",
        sa.Column("session_version", sa.Integer(), nullable=False, server_default="1"),
    )

    # Never choose between case/whitespace variants. Shared passwords cannot
    # authorize self-enrollment. A club operator must verify those members.
    addresses = {
        row.id: normalize_email(row.email)
        for row in db.execute(sa.text("SELECT id, email FROM users"))
    }
    counts = Counter(addresses.values())
    hasher = PasswordHasher(type=Type.ID)
    credentials = sa.text("""
        SELECT id, password, count(*) OVER (PARTITION BY password) AS copies
        FROM users ORDER BY id
    """)
    update = sa.text("""
        UPDATE users SET password_hash=:encoded, login_email=:address, enabled=:enabled
        WHERE id=:user_id
    """)
    with db.execute(credentials.execution_options(stream_results=True)) as rows:
        for row in rows:
            address = addresses[row.id]
            if counts[address] != 1 or address == "default_email@gmail.com":
                address = None
            enabled = bool(address and row.password.strip() and row.copies == 1)
            db.execute(
                update,
                {
                    "user_id": row.id,
                    "encoded": hasher.hash(row.password),
                    "address": address,
                    "enabled": enabled,
                },
            )

    op.drop_column("users", "password")
    op.drop_index("ix_users_email", table_name="users")
    op.create_unique_constraint("users_login_email_key", "users", ["login_email"])
    op.create_table(
        "account_links",
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("purpose", sa.String(12), nullable=False),
        sa.Column("target", sa.String(255), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id", "purpose", name="uq_account_links_user_purpose"),
        sa.CheckConstraint(
            "purpose IN ('invite', 'enroll', 'email', 'reset')",
            name="account_link_purpose",
        ),
    )


def downgrade() -> None:
    raise CommandError(
        "Cannot recover plaintext passwords. Roll forward with a compatible image."
    )
