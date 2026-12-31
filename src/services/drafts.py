"""One revision covers all receipt fields and server-owned attachment pointers."""

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError
from starlette.datastructures import UploadFile

from src.db.models import ClaimDraft, User
from src.models.drafts import Attachment, DraftContents, FileSpec, snapshot
from src.models.user_service import is_user_profile_complete
from src.services.draft_files import _lock_reference, stage
from src.services.submission_tracking import accepted_batch, previously_submitted

CONFLICT = "This draft changed. Check the saved version before continuing."


@dataclass(frozen=True)
class Write:
    owner: int
    key: str
    revision: int
    operation_id: str


def active(db: Session, owner: int) -> ClaimDraft | None:
    return db.scalar(select(ClaimDraft).filter_by(user_id=owner, state="active"))


def find(values: list[dict], ident: str) -> dict:
    for value in values:
        if value["id"] == ident:
            return value
    raise HTTPException(404, "Entry not found.")


def _load(db: Session, owner: int, key: str) -> ClaimDraft | None:
    return db.get(
        ClaimDraft, (owner, key), with_for_update=True, populate_existing=True
    )


def _check_revision(draft: ClaimDraft | None, revision: int) -> ClaimDraft:
    if not draft:
        raise HTTPException(404, "Draft not found.")
    if draft.state != "active" or draft.revision != revision:
        raise HTTPException(409, CONFLICT)
    return draft


def locked(db: Session, owner: int, key: str, revision: int) -> ClaimDraft:
    return _check_revision(_load(db, owner, key), revision)


def _create(db: Session, owner: int, key: str, user: User | None) -> ClaimDraft:
    if not user or not user.enabled or not is_user_profile_complete(user):
        raise HTTPException(422, "Complete your profile first.")
    if accepted_batch(db, owner, key) or previously_submitted(db, owner, key):
        raise HTTPException(409, "This batch was submitted or needs review.")
    if active(db, owner):
        raise HTTPException(409, CONFLICT)
    _lock_reference(db, key)
    draft = ClaimDraft(
        user_id=owner, id=key, revision=0, state="active", attachments=[]
    )
    db.add(draft)
    return draft


def _commit(db: Session, draft: ClaimDraft, operation: dict[str, str]) -> dict:
    draft.revision += 1
    draft.review_hash = None
    draft.last_write = operation
    draft.updated_at = datetime.now(UTC)
    result = snapshot(draft if draft.state == "active" else None)
    try:
        db.commit()
    except (IntegrityError, StaleDataError) as exc:
        db.rollback()
        raise HTTPException(409, CONFLICT) from exc
    return result


def _replay(
    db: Session, draft: ClaimDraft | None, write: Write, operation: dict[str, str]
) -> dict | None:
    if (
        not draft
        or not draft.last_write
        or draft.last_write["id"] != write.operation_id
    ):
        return None
    if draft.last_write != operation or draft.revision != write.revision + 1:
        raise HTTPException(409, CONFLICT)
    if draft.state == "active":
        return snapshot(draft)
    if draft.state == "discarded" and active(db, write.owner) is None:
        return snapshot(None)
    raise HTTPException(409, CONFLICT)


def _save_attachment(
    db: Session,
    draft: ClaimDraft,
    write: Write,
    operation: dict[str, str],
    change: Attachment,
    upload: UploadFile | None,
) -> dict:
    invoice = str(change.invoice_id)
    find(draft.invoices, invoice)
    files = [
        doc
        for doc in draft.attachments
        if doc["invoice_id"] != invoice or doc["kind"] != change.kind
    ]
    if not isinstance(change, FileSpec):
        if len(files) == len(draft.attachments):
            raise HTTPException(404, "File not found.")
        draft.attachments = files
        return _commit(db, draft, operation)

    assert upload is not None
    used = sum(doc["size"] for doc in files)
    db.rollback()  # Release the row lock during file I/O.
    with stage(write.owner, write.key, change, upload, used) as document:
        # A retry or a different edit may have committed while staging.
        current = _load(db, write.owner, write.key)
        if replay := _replay(db, current, write, operation):
            return replay
        draft = _check_revision(current, write.revision)
        _lock_reference(db, write.key)
        draft.attachments = [*files, document]
        return _commit(db, draft, operation)


def save(
    db: Session,
    write: Write,
    change: DraftContents | Attachment | None,
    upload: UploadFile | None = None,
) -> dict:
    """Apply one edit or confirm an exact retry of the latest committed revision."""
    owner, key = write.owner, write.key
    payload = change.model_dump(mode="json") if change else None
    # FileSpec includes the size and checksum verified by stage().
    identity = [payload, upload.filename, upload.content_type] if upload else payload
    operation = {
        "id": write.operation_id,
        "digest": hashlib.sha256(
            json.dumps(identity, sort_keys=True).encode()
        ).hexdigest(),
    }

    creating = write.revision == 0 and isinstance(change, DraftContents)
    # Serialize first saves for a member before checking for a concurrent creation.
    user = db.get(User, owner, with_for_update=True) if creating else None
    draft = _load(db, owner, key)
    if replay := _replay(db, draft, write, operation):
        return replay

    if creating and draft is None:
        draft = _create(db, owner, key, user)
    else:
        draft = _check_revision(draft, write.revision)

    if change is None:
        draft.state = "discarded"
        draft.invoices = []
        draft.attachments = []
    elif isinstance(change, DraftContents):
        assert payload is not None
        draft.invoices = payload["invoices"]
        retained = {p["id"] for p in draft.invoices}
        draft.attachments = [
            doc for doc in draft.attachments if doc["invoice_id"] in retained
        ]
    else:
        return _save_attachment(db, draft, write, operation, change, upload)
    return _commit(db, draft, operation)
