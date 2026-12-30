"""One active, revisioned editor per account. Mutations replace whole JSON values."""

import hashlib
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError
from starlette.datastructures import FormData, UploadFile

from src.db.models import ClaimDraft, User
from src.models.drafts import FileSpec, ImportDraft, NewDraft, snapshot
from src.models.user_service import is_user_profile_complete
from src.services.draft_files import stage, verified_file
from src.services.submission_tracking import submission_status
from src.services.submission_workflow import _lock_reference

CONFLICT = (
    "This draft changed on another device. Check the saved version before continuing."
)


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
    draft.import_hash = None


def available(
    db: Session, owner: int, key: str, import_hash: str | None = None
) -> ClaimDraft | None:
    user = db.get(User, owner, with_for_update=True)
    if not user or not user.enabled or not is_user_profile_complete(user):
        raise HTTPException(422, "Complete your profile first.")
    if submission_status(db, owner, key)["status"] not in ("rejected", "not_submitted"):
        raise HTTPException(
            409, "This batch was submitted or needs review. Do not import it."
        )
    current = active(db, owner)
    if current:
        if (
            current.id == key
            and current.revision == 1
            and import_hash
            and current.import_hash == import_hash
        ):
            for doc in current.attachments:
                verified_file(current, doc)
            return current
        raise HTTPException(409, CONFLICT)
    if db.get(ClaimDraft, (owner, key)):
        raise HTTPException(409, "This draft was already closed.")
    return None


def create(
    db: Session,
    owner: int,
    body: NewDraft,
    attachments: list[dict],
    digest: str | None = None,
) -> dict:
    key = str(body.id)
    prior = available(db, owner, key, digest)
    if prior:
        return snapshot(prior)
    _lock_reference(db, key)
    draft = ClaimDraft(
        user_id=owner,
        id=key,
        revision=1,
        state="active",
        import_hash=digest,
        invoices=[p.model_dump(mode="json") for p in body.invoices],
        attachments=attachments,
    )
    db.add(draft)
    return save(db, draft, new=True)


def import_legacy(db: Session, owner: int, body: ImportDraft, form: FormData) -> dict:
    if body.owner_id != owner:
        raise HTTPException(403, "The saved draft belongs to another account.")
    key = str(body.id)
    slots = {(spec.invoice_id, spec.kind) for spec in body.files}
    if (
        not body.invoices
        or len(slots) != len(body.files)
        or not {i for i, _ in slots}.issubset({p.id for p in body.invoices})
    ):
        raise HTTPException(422, "Check the saved invoice and file list.")
    files = form.getlist("file")
    if len(files) != len(body.files) or any(
        not isinstance(f, UploadFile) for f in files
    ):
        raise HTTPException(422, "The import did not include every file.")
    digest = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
    saved = available(db, owner, key, digest)
    if saved:
        return snapshot(saved)
    db.rollback()
    pairs = [
        (spec, upload)
        for spec, upload in zip(body.files, files, strict=True)
        if isinstance(upload, UploadFile)
    ]
    with stage(owner, key, pairs) as documents:
        return create(db, owner, body, documents, digest)


def upload_file(
    db: Session, owner: int, key: str, revision: int, spec: FileSpec, upload: UploadFile
) -> dict:
    draft = locked(db, owner, key, revision)
    find(draft.invoices, str(spec.invoice_id))
    retained = without_attachment(draft, str(spec.invoice_id), spec.kind)
    used = sum(doc["size"] for doc in retained)
    db.rollback()
    with stage(owner, key, [(spec, upload)], used) as documents:
        draft = locked(db, owner, key, revision)
        _lock_reference(db, key)
        draft.attachments = retained + documents
        return save(db, draft)


def without_attachment(
    draft: ClaimDraft, invoice: str, kind: str | None = None
) -> list[dict]:
    return [
        doc
        for doc in draft.attachments
        if doc["invoice_id"] != invoice or (kind and doc["kind"] != kind)
    ]
