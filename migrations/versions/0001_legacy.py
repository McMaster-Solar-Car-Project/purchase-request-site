"""Create the original schema or verify it before recording the baseline."""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "0001_legacy"
down_revision = None
branch_labels = None
depends_on = None


def _create_tables(*, temporary: bool = False) -> None:
    prefixes = ["TEMPORARY"] if temporary else []
    op.create_table(
        "users",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("personal_email", sa.String(255), nullable=False),
        sa.Column("address", sa.Text, nullable=False),
        sa.Column("team", sa.String(100), nullable=False),
        sa.Column("password", sa.String(255), nullable=False),
        sa.Column("signature_data", sa.LargeBinary),
        sa.Column("void_cheque", sa.LargeBinary),
        prefixes=prefixes,
    )
    op.create_index("ix_users_id", "users", ["id"])
    op.create_index("ix_users_email", "users", ["email"], unique=True)
    op.create_table(
        "draft_submissions",
        sa.Column(
            "user_id",
            sa.Integer,
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("draft_id", sa.String(36), primary_key=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('processing', 'succeeded', 'rejected', 'needs_review')",
            name="draft_submission_status",
        ),
        prefixes=prefixes,
    )


# Compare PostgreSQL's own rendering on the same server. In particular, generic
# autogenerate misses changes to CHECK constraints, PKs and SERIAL defaults.
def _definitions(connection, schema_oid):
    rows = connection.execute(
        sa.text("""
        WITH tables AS (
            SELECT oid, relname, CASE WHEN relnamespace = pg_my_temp_schema() THEN 'pg_temp'
                   ELSE relnamespace::regnamespace::text END AS namespace
            FROM pg_class
            WHERE relnamespace = :schema AND relname IN ('users', 'draft_submissions')
        )
        SELECT t.relname, 'column', a.attname,
               json_build_array(
                   format_type(a.atttypid, a.atttypmod), a.attnotnull,
                   pg_get_expr(d.adbin, d.adrelid), a.attidentity, a.attgenerated,
                   a.attcollation, pg_get_serial_sequence(t.relname, a.attname) IS NOT NULL
               )::text
        FROM tables t JOIN pg_attribute a ON a.attrelid = t.oid
        LEFT JOIN pg_attrdef d ON d.adrelid = t.oid AND d.adnum = a.attnum
        WHERE a.attnum > 0 AND NOT a.attisdropped
        UNION ALL
        SELECT t.relname, 'constraint', c.conname,
               json_build_array(pg_get_constraintdef(c.oid), c.convalidated)::text
        FROM tables t JOIN pg_constraint c ON c.conrelid = t.oid
        UNION ALL
        SELECT t.relname, 'index', i.indexrelid::regclass::text,
               json_build_array(
                   replace(pg_get_indexdef(i.indexrelid), ' ON ' || t.namespace || '.', ' ON '),
                   i.indisvalid
               )::text
        FROM tables t JOIN pg_index i ON i.indrelid = t.oid
    """),
        {"schema": schema_oid},
    )
    return set(rows)


def upgrade() -> None:
    connection = op.get_bind()
    tables = set(sa.inspect(connection).get_table_names()) - {"alembic_version"}
    if not tables:
        _create_tables()
        return
    if tables != {"users", "draft_submissions"}:
        raise CommandError("Unexpected legacy tables. Refusing baseline adoption.")

    connection.exec_driver_sql("SET LOCAL lock_timeout = '10s'")
    connection.exec_driver_sql("LOCK TABLE users, draft_submissions IN SHARE MODE")
    schema = connection.scalar(sa.text("SELECT current_schema()::regnamespace::oid"))
    actual = _definitions(connection, schema)
    # Temporary tables shadow the originals only on this connection. Roll them
    # back before Alembic records the revision or runs a later migration.
    savepoint = connection.begin_nested()
    _create_tables(temporary=True)
    # The deployed database has three extra user columns.
    # Compare the complete variant, including defaults, before accepting it.
    if any(row[:3] == ("users", "column", "role") for row in actual):
        connection.exec_driver_sql("""
            ALTER TABLE pg_temp.users
                ADD role text NOT NULL DEFAULT 'member',
                ADD created_at timestamptz,
                ADD updated_at timestamptz
        """)
    temporary = connection.scalar(sa.text("SELECT pg_my_temp_schema()"))
    expected = _definitions(connection, temporary)
    differences = {row[:3] for row in actual ^ expected}
    if differences == {("draft_submissions", "constraint", "draft_submission_status")}:
        # Restoring pg_dump can move the varchar[] cast onto each status value.
        # Reparse only our own temporary CHECK, never SQL from the legacy table.
        check = connection.exec_driver_sql("""
            SELECT pg_get_constraintdef(oid) FROM pg_constraint
            WHERE conrelid = 'pg_temp.draft_submissions'::regclass
              AND conname = 'draft_submission_status'
        """).scalar_one()
        connection.exec_driver_sql(f"""
            ALTER TABLE pg_temp.draft_submissions
                DROP CONSTRAINT draft_submission_status,
                ADD CONSTRAINT draft_submission_status {check}
        """)
        expected = _definitions(connection, temporary)
    savepoint.rollback()
    if actual != expected:
        changes = sorted(
            {f"{table}.{name} ({kind})" for table, kind, name, *_ in actual ^ expected}
        )
        raise CommandError(
            "Legacy schema drift. Refusing baseline adoption: " + ", ".join(changes)
        )


def downgrade() -> None:
    raise CommandError("Refusing to drop legacy data. Restore the pre-release backup.")
