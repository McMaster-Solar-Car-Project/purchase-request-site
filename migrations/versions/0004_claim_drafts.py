"""drafts"""

import sqlalchemy as sa
from alembic import op

revision = "0004_claim_drafts"
down_revision = "0003_reimbursements"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "claim_drafts",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("invoices", sa.JSON(), nullable=False),
        sa.Column("attachments", sa.JSON(), nullable=False),
        sa.Column("import_hash", sa.String(length=64), nullable=True),
        sa.Column("review_hash", sa.String(length=64), nullable=True),
        sa.CheckConstraint(
            "state IN ('active','submitted','discarded')", name="claim_draft_state"
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
        ),
        sa.PrimaryKeyConstraint("user_id", "id"),
    )
    op.create_index(
        "one_active_draft_per_member",
        "claim_drafts",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("state = 'active'"),
        sqlite_where=sa.text("state = 'active'"),
    )


def downgrade() -> None:
    raise RuntimeError("Preserve running drafts and import receipts")
