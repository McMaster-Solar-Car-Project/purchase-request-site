"""Read owner-scoped receipts, including the pre-queue ledger."""

import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.core.business_time import stored_utc
from src.core.settings import get_settings
from src.db.models import Document, DraftSubmission, Reimbursement


def accepted_batch(db: Session, user_id: int, key: str) -> Reimbursement | None:
    return db.scalar(
        select(Reimbursement).filter_by(user_id=user_id, idempotency_key=key)
    )


def purchase_report(db: Session, reference: str) -> Document | None:
    return db.scalars(
        select(Document).filter_by(reference=reference, kind="purchase")
    ).one_or_none()


def purchase_filename(name: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9-]+-PurchaseRequest-[A-Za-z0-9]+\.xlsx", name))


def verified_report(doc: Document | None) -> bytes | None:
    if not doc or doc.kind != "purchase" or not purchase_filename(doc.filename):
        return None
    folder = get_settings().sessions_root.resolve() / f"batch-{UUID(doc.reference)}"
    path = folder / doc.filename
    try:
        if (
            path.resolve().parent != folder
            or not path.is_file()
            or path.stat().st_size != doc.size
        ):
            return None
        content = path.read_bytes()
        return content if sha256(content).hexdigest() == doc.sha256 else None
    except OSError:
        return None


def submission_status(db: Session, user_id: int, draft_id: str) -> dict:
    batch = accepted_batch(db, user_id, draft_id)
    if batch:
        return {
            "user_id": user_id,
            "accepted": True,
            "reference": batch.reference,
            "status": batch.status,
            "accepted_at": stored_utc(batch.accepted_at).isoformat(),
        }
    receipt = db.get(DraftSubmission, (user_id, draft_id))
    if receipt is None:
        return {"user_id": user_id, "status": "not_submitted", "stale": False}
    updated_at = stored_utc(receipt.updated_at)
    return {
        "user_id": user_id,
        "status": receipt.status,
        "updated_at": updated_at.isoformat(),
        "stale": receipt.status == "processing"
        and datetime.now(UTC) - updated_at >= timedelta(minutes=15),
    }
