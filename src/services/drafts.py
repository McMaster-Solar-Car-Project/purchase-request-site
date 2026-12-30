"""One active, revisioned editor per account. Mutations replace whole JSON values."""

from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError
from starlette.datastructures import UploadFile

from src.db.models import ClaimDraft, User
from src.models.drafts import FileSpec, NewDraft, snapshot
from src.models.user_service import is_user_profile_complete
from src.services.draft_files import stage
from src.services.submission_tracking import accepted_batch, previously_submitted
from src.services.submission_workflow import _lock_reference

CONFLICT = "This draft changed. Check the saved version before continuing."


def active(db: Session, owner: int) -> ClaimDraft | None:
    return db.scalar(select(ClaimDraft).filter_by(user_id=owner, state="active"))


def find(values: list[dict], ident: str) -> dict:
    for value in values:
        if value["id"] == ident:
            return value
    raise HTTPException(404, "Entry not found.")


def locked(db: Session, owner: int, key: str, revision: int) -> ClaimDraft:
    draft = db.get(
        ClaimDraft, (owner, key), with_for_update=True, populate_existing=True
    )
    if not draft:
        raise HTTPException(404, "Draft not found.")
    if draft.state != "active" or draft.revision != revision:
        raise HTTPException(409, CONFLICT)
    return draft


def save(db: Session, draft: ClaimDraft, *, new: bool = False) -> dict:
    if not new:
        draft.revision += 1
        draft.review_hash = None
    draft.updated_at = datetime.now(UTC)
    result = snapshot(draft if draft.state == "active" else None)
    try:
        db.commit()
    except (IntegrityError, StaleDataError) as exc:
        db.rollback()
        raise HTTPException(409, CONFLICT) from exc
    return result


def close(draft: ClaimDraft):
    draft.state = "discarded"
    draft.invoices = []
    draft.attachments = []


def create(db: Session, owner: int, body: NewDraft) -> dict:
    key = str(body.id)
    user = db.get(User, owner, with_for_update=True)
    if not user or not user.enabled or not is_user_profile_complete(user):
        raise HTTPException(422, "Complete your profile first.")
    if accepted_batch(db, owner, key) or previously_submitted(db, owner, key):
        raise HTTPException(409, "This batch was submitted or needs review.")
    if active(db, owner) or db.get(ClaimDraft, (owner, key)):
        raise HTTPException(409, CONFLICT)
    _lock_reference(db, key)
    draft = ClaimDraft(
        user_id=owner,
        id=key,
        revision=1,
        state="active",
        invoices=[p.model_dump(mode="json") for p in body.invoices],
        attachments=[],
    )
    db.add(draft)
    return save(db, draft, new=True)


def upload_file(
    db: Session, owner: int, key: str, revision: int, spec: FileSpec, upload: UploadFile
) -> dict:
    draft = locked(db, owner, key, revision)
    find(draft.invoices, str(spec.invoice_id))
    retained = without_attachment(draft, str(spec.invoice_id), spec.kind)
    used = sum(doc["size"] for doc in retained)
    db.rollback()
    with stage(owner, key, spec, upload, used) as document:
        draft = locked(db, owner, key, revision)
        _lock_reference(db, key)
        draft.attachments = [*retained, document]
        return save(db, draft)


def without_attachment(
    draft: ClaimDraft, invoice: str, kind: str | None = None
) -> list[dict]:
    return [
        doc
        for doc in draft.attachments
        if doc["invoice_id"] != invoice or (kind and doc["kind"] != kind)
    ]
