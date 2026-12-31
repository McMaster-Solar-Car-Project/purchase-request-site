"""Use the editor's JSON field names in active drafts."""

import sqlalchemy as sa
from alembic import op

revision = "0010_draft_fields"
down_revision = "0009_draft_retries"


def _rename_fields(
    old_items: str, new_items: str, old_parent: str, new_parent: str
) -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    db = op.get_bind()
    drafts = sa.Table("claim_drafts", sa.MetaData(), autoload_with=db)
    active = sa.select(drafts).where(drafts.c.state == "active").with_for_update()
    for draft in db.execute(active.execution_options(yield_per=1)):
        for receipt in draft.invoices:
            if old_items in receipt:
                receipt[new_items] = receipt.pop(old_items)
        for attachment in draft.attachments:
            if old_parent in attachment:
                attachment[new_parent] = attachment.pop(old_parent)
        # Reject writes from open tabs until they reload the migrated draft.
        db.execute(
            drafts.update()
            .where(drafts.c.user_id == draft.user_id, drafts.c.id == draft.id)
            .values(
                invoices=draft.invoices,
                attachments=draft.attachments,
                revision=draft.revision + 1,
                review_hash=None,
                last_write=sa.null(),
            )
        )


def upgrade() -> None:
    _rename_fields("items", "line_items", "invoice_id", "receipt_id")


def downgrade() -> None:
    _rename_fields("line_items", "items", "receipt_id", "invoice_id")
