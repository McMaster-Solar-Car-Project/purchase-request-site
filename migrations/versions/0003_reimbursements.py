"""reimbursements"""

import sqlalchemy as sa
from alembic import op

revision = "0003_reimbursements"
down_revision = "0002_accounts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "reimbursements",
        sa.Column("reference", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=36), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("profile", sa.JSON(), nullable=False),
        sa.Column("total_cad", sa.Numeric(precision=20, scale=8), nullable=False),
        sa.Column("drive_parent", sa.String(), nullable=False),
        sa.Column("sheet_id", sa.String(), nullable=False),
        sa.Column("sheet_tab", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease", sa.String(), nullable=True),
        sa.Column("last_error", sa.String(), nullable=True),
        sa.CheckConstraint(
            "status IN ('received','delivering','delivered','needs_review')",
            name="delivery_status",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
        ),
        sa.PrimaryKeyConstraint("reference"),
        sa.UniqueConstraint("user_id", "idempotency_key", name="uq_owner_submission"),
    )
    op.create_index(
        "pending_reimbursements",
        "reimbursements",
        ["status", "available_at"],
        unique=False,
    )
    op.create_table(
        "delivery_audit",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("reference", sa.String(length=36), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("detail", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(
            ["reference"],
            ["reimbursements.reference"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "delivery_steps",
        sa.Column("reference", sa.String(length=36), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("external_id", sa.String(), nullable=True),
        sa.Column("month_key", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(
            ["reference"],
            ["reimbursements.reference"],
        ),
        sa.PrimaryKeyConstraint("reference", "name"),
        sa.UniqueConstraint("month_key"),
    )
    op.create_table(
        "documents",
        sa.Column("reference", sa.String(length=36), nullable=False),
        sa.Column("filename", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=True),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["reference"],
            ["reimbursements.reference"],
        ),
        sa.PrimaryKeyConstraint("reference", "filename"),
    )
    op.create_table(
        "invoices",
        sa.Column("reference", sa.String(length=36), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("form_number", sa.Integer(), nullable=False),
        sa.Column("vendor_name", sa.String(), nullable=False),
        sa.Column("purchase_date", sa.Date(), nullable=False),
        sa.Column("is_usd", sa.Boolean(), nullable=False),
        sa.Column("discount_amount", sa.Numeric(precision=16, scale=8), nullable=False),
        sa.Column("hst_gst_amount", sa.Numeric(precision=16, scale=8), nullable=False),
        sa.Column("shipping_amount", sa.Numeric(precision=16, scale=8), nullable=False),
        sa.Column(
            "us_additional_fees", sa.Numeric(precision=16, scale=8), nullable=False
        ),
        sa.Column("paid_cad", sa.Numeric(precision=16, scale=8), nullable=False),
        sa.Column("total_cad", sa.Numeric(precision=20, scale=8), nullable=False),
        sa.ForeignKeyConstraint(
            ["reference"],
            ["reimbursements.reference"],
        ),
        sa.PrimaryKeyConstraint("reference", "number"),
    )
    op.create_table(
        "invoice_items",
        sa.Column("reference", sa.String(length=36), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("usage", sa.String(), nullable=False),
        sa.Column("quantity", sa.Numeric(), nullable=False),
        sa.Column("unit_price", sa.Numeric(precision=16, scale=8), nullable=False),
        sa.ForeignKeyConstraint(
            ["reference", "number"],
            ["invoices.reference", "invoices.number"],
        ),
        sa.PrimaryKeyConstraint("reference", "number", "position"),
    )


def downgrade() -> None:
    raise RuntimeError("Preserve accepted reimbursements and delivery evidence")
