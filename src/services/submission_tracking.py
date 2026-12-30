"""Read owner-scoped receipts and verify the purchase workbook."""

import re
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.core.settings import get_settings
from src.db.models import Document, DraftSubmission, Reimbursement


def batch_folder(root: Path, reference: str) -> Path:
    return root.resolve() / f"batch-{UUID(reference)}"


def accepted_batch(db: Session, user_id: int, key: str) -> Reimbursement | None:
    return db.scalar(
        select(Reimbursement).filter_by(user_id=user_id, idempotency_key=key)
    )


def purchase_report(db: Session, reference: str) -> Document | None:
    return db.scalars(
        select(Document).filter_by(reference=reference, kind="purchase")
    ).one_or_none()


def report_path(doc: Document | None) -> Path | None:
    """Check availability for links without reading the workbook."""
    if (
        not doc
        or doc.kind != "purchase"
        or not re.fullmatch(
            r"[A-Za-z0-9-]+-PurchaseRequest-[A-Za-z0-9]+\.xlsx", doc.filename
        )
    ):
        return None
    folder = batch_folder(get_settings().sessions_root, doc.reference)
    path = folder / doc.filename
    try:
        if (
            path.resolve() != path
            or not path.is_file()
            or path.stat().st_size != doc.size
        ):
            return None
        return path
    except (OSError, RuntimeError):
        return None


def verified_report(doc: Document | None) -> bytes | None:
    path = report_path(doc)
    if not doc or not path:
        return None
    try:
        content = path.read_bytes()
        return content if sha256(content).hexdigest() == doc.sha256 else None
    except OSError:
        return None


def previously_submitted(db: Session, user_id: int, key: str) -> bool:
    """A previous or uncertain delivery must never be sent a second time."""
    receipt = db.get(DraftSubmission, (user_id, key))
    return receipt is not None and receipt.status != "rejected"
