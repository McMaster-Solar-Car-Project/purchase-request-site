"""Preserve the original member columns and prevent generated ID collisions."""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "0006_member_ids"
down_revision = "0005_clerk"


def upgrade() -> None:
    db = op.get_bind()
    db.exec_driver_sql("SET LOCAL lock_timeout = '10s'")
    db.exec_driver_sql("LOCK TABLE users IN ACCESS EXCLUSIVE MODE")
    if "role" not in {c["name"] for c in sa.inspect(db).get_columns("users")}:
        db.exec_driver_sql("""
            ALTER TABLE users
                ADD role text NOT NULL DEFAULT 'member',
                ADD created_at timestamptz,
                ADD updated_at timestamptz
        """)

    # Earlier imports assigned IDs explicitly. Never rewind an advanced sequence.
    highest = db.scalar(sa.text("SELECT max(id) FROM users"))
    following = db.scalar(
        sa.text("SELECT last_value + is_called::int FROM users_id_seq")
    )
    if highest is not None and highest >= following:
        # RESTART rolls back with the migration, unlike setval().
        db.exec_driver_sql(f"ALTER SEQUENCE users_id_seq RESTART WITH {highest + 1}")


def downgrade() -> None:
    raise CommandError("Refusing to discard member history or reuse member IDs.")
