"""Create the PostgreSQL schema deployed in #343 for new databases."""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

# Keep the deployed revision ID so existing databases skip this baseline.
revision = "0010_draft_fields"
down_revision = None


def upgrade() -> None:
    if set(sa.inspect(op.get_bind()).get_table_names()) - {"alembic_version"}:
        raise CommandError(
            "The baseline requires an empty database. For an older backup, "
            "upgrade to 0010_draft_fields with commit e2bd140 first."
        )

    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("personal_email", sa.String(255), nullable=False),
        sa.Column("address", sa.Text(), nullable=False),
        sa.Column("team", sa.String(100), nullable=False),
        sa.Column("signature_data", sa.LargeBinary()),
        sa.Column("void_cheque", sa.LargeBinary()),
        sa.Column("login_email", sa.String(255), unique=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("session_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("role", sa.Text(), nullable=False, server_default="member"),
        sa.Column("created_at", sa.DateTime(timezone=True)),
        sa.Column("updated_at", sa.DateTime(timezone=True)),
        sa.Column("password_hash", sa.Text()),
    )
    op.create_index("ix_users_id", "users", ["id"])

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
        sa.Column("skipped_invites", sa.JSON()),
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
        sa.Column("sent_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("purpose IN ('invite', 'reset')", name="auth_token_purpose"),
    )
    op.create_index("ix_auth_tokens_user_id", "auth_tokens", ["user_id"], unique=True)

    op.create_table(
        "draft_submissions",
        sa.Column(
            "user_id",
            sa.Integer(),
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
    )

    op.create_table(
        "reimbursements",
        sa.Column("reference", sa.String(36), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("idempotency_key", sa.String(36), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("profile", sa.JSON(), nullable=False),
        sa.Column("total_cad", sa.Numeric(20, 8), nullable=False),
        sa.Column("drive_parent", sa.String(), nullable=False),
        sa.Column("sheet_id", sa.String(), nullable=False),
        sa.Column("sheet_tab", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease", sa.String()),
        sa.Column("last_error", sa.String()),
        sa.CheckConstraint(
            "status IN ('received','delivering','delivered','needs_review')",
            name="delivery_status",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("reference"),
        sa.UniqueConstraint("user_id", "idempotency_key", name="uq_owner_submission"),
    )
    op.create_index(
        "pending_reimbursements",
        "reimbursements",
        ["status", "available_at"],
    )

    op.create_table(
        "delivery_audit",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("reference", sa.String(36), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("detail", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["reference"], ["reimbursements.reference"]),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "delivery_steps",
        sa.Column("reference", sa.String(36), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("external_id", sa.String()),
        sa.Column("month_key", sa.String()),
        sa.ForeignKeyConstraint(["reference"], ["reimbursements.reference"]),
        sa.PrimaryKeyConstraint("reference", "name"),
        sa.UniqueConstraint("month_key"),
    )

    op.create_table(
        "documents",
        sa.Column("reference", sa.String(36), nullable=False),
        sa.Column("filename", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("number", sa.Integer()),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["reference"], ["reimbursements.reference"]),
        sa.PrimaryKeyConstraint("reference", "filename"),
    )

    op.create_table(
        "invoices",
        sa.Column("reference", sa.String(36), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("form_number", sa.Integer(), nullable=False),
        sa.Column("vendor_name", sa.String(), nullable=False),
        sa.Column("purchase_date", sa.Date(), nullable=False),
        sa.Column("is_usd", sa.Boolean(), nullable=False),
        sa.Column("discount_amount", sa.Numeric(16, 8), nullable=False),
        sa.Column("hst_gst_amount", sa.Numeric(16, 8), nullable=False),
        sa.Column("shipping_amount", sa.Numeric(16, 8), nullable=False),
        sa.Column("us_additional_fees", sa.Numeric(16, 8), nullable=False),
        sa.Column("paid_cad", sa.Numeric(16, 8), nullable=False),
        sa.Column("total_cad", sa.Numeric(20, 8), nullable=False),
        sa.ForeignKeyConstraint(["reference"], ["reimbursements.reference"]),
        sa.PrimaryKeyConstraint("reference", "number"),
    )

    op.create_table(
        "invoice_items",
        sa.Column("reference", sa.String(36), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("usage", sa.String(), nullable=False),
        sa.Column("quantity", sa.Numeric(), nullable=False),
        sa.Column("unit_price", sa.Numeric(16, 8), nullable=False),
        sa.ForeignKeyConstraint(
            ["reference", "number"], ["invoices.reference", "invoices.number"]
        ),
        sa.PrimaryKeyConstraint("reference", "number", "position"),
    )

    op.create_table(
        "claim_drafts",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("invoices", sa.JSON(), nullable=False),
        sa.Column("attachments", sa.JSON(), nullable=False),
        sa.Column("review_hash", sa.String(64)),
        sa.Column("last_write", sa.JSON()),
        sa.CheckConstraint(
            "state IN ('active','submitted','discarded')", name="claim_draft_state"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("user_id", "id"),
    )
    op.create_index(
        "one_active_draft_per_member",
        "claim_drafts",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("state = 'active'"),
    )


def downgrade() -> None:
    raise CommandError("Refusing to drop the baseline. Restore a backup instead.")
