"""Owner-scoped running draft API. Every existing-draft write requires If-Match."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import ValidationError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from src.core.logging_utils import PURCHASE_REQUEST_SUBMITTED, log_member_activity
from src.db.models import ClaimDraft, Member
from src.db.schema import get_db
from src.models.claims import ClaimError
from src.models.drafts import (
    Attachment,
    DraftContents,
    Evidence,
    FileSpec,
    Review,
    snapshot,
    validated_claim,
)
from src.models.profiles import ClaimProfile
from src.routers.utils import Principal, current_member
from src.services import drafts
from src.services.claim_workflow import (
    ClaimConflictError,
    DraftNotFoundError,
    accept_claim,
    review_stamp,
)
from src.services.draft_files import verified_file
from src.services.profiles import is_profile_complete

router = APIRouter(prefix="/api/drafts", tags=["drafts"])
CurrentMember = Annotated[Principal, Depends(current_member)]
Database = Annotated[Session, Depends(get_db)]


def revision(if_match: Annotated[str | None, Header()] = None) -> int:
    if not if_match:
        raise HTTPException(428, "Send the saved revision with If-Match.")
    try:
        return int(if_match.strip('"'))
    except ValueError as exc:
        raise HTTPException(400, "Invalid revision.") from exc


Version = Annotated[int, Depends(revision)]


def write(
    draft_id: UUID,
    account: CurrentMember,
    version: Version,
    idempotency_key: Annotated[UUID, Header()],
) -> drafts.Write:
    return drafts.Write(account.id, str(draft_id), version, str(idempotency_key))


Edit = Annotated[drafts.Write, Depends(write)]


@router.get("/current")
def current(request: Request, db: Database, account: CurrentMember):
    return {
        "owner": account.id,
        "csrf": request.session["csrf"],
        **snapshot(drafts.active(db, account.id)),
    }


@router.put("/{draft_id}")
def save(body: DraftContents, db: Database, edit: Edit):
    return drafts.save(db, edit, body)


@router.delete("/{draft_id}")
def discard(db: Database, edit: Edit):
    return drafts.save(db, edit, None)


@router.put("/{draft_id}/receipts/{receipt_id}/attachments/{kind}")
async def upload(
    request: Request,
    receipt_id: UUID,
    kind: Evidence,
    db: Database,
    edit: Edit,
):
    async with request.form(max_files=1, max_fields=2) as form:
        file = form.get("file")
        if not isinstance(file, UploadFile):
            raise HTTPException(422, "Choose a file.")
        try:
            spec = FileSpec.model_validate(
                {
                    "kind": kind,
                    "receipt_id": receipt_id,
                    "size": form.get("size"),
                    "sha256": form.get("sha256"),
                }
            )
            return await run_in_threadpool(drafts.save, db, edit, spec, file)
        except ValidationError as exc:
            raise HTTPException(
                422, "Missing or invalid file size or checksum."
            ) from exc
        except ClaimError as exc:
            raise HTTPException(
                422,
                {
                    "invalid_file": "Choose a PDF, PNG, JPEG or GIF with matching contents.",
                    "file_too_large": "This file exceeds the per-file limit.",
                    "claim_too_large": "This file exceeds the draft upload limit.",
                }.get(exc.error_code, str(exc)),
            ) from exc


@router.delete("/{draft_id}/receipts/{receipt_id}/attachments/{kind}")
def remove_attachment(receipt_id: UUID, kind: Evidence, db: Database, edit: Edit):
    return drafts.save(db, edit, Attachment(receipt_id=receipt_id, kind=kind))


@router.get("/{draft_id}/files/{file_id}")
def download(draft_id: UUID, file_id: UUID, db: Database, account: CurrentMember):
    draft = db.get(ClaimDraft, (account.id, str(draft_id)))
    if not draft or draft.state != "active":
        raise HTTPException(404, "No active draft.")
    doc = drafts.find(draft.attachments, str(file_id))
    try:
        path = verified_file(draft, doc)
    except ClaimError as exc:
        raise HTTPException(410, str(exc)) from exc
    return FileResponse(
        path,
        filename=doc["name"],
        media_type="application/octet-stream",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.post("/{draft_id}/review")
def review(draft_id: UUID, db: Database, account: CurrentMember, version: Version):
    draft = drafts.locked(db, account.id, str(draft_id), version)
    member = db.get_one(Member, draft.member_id)
    if not is_profile_complete(member):
        raise HTTPException(422, "Complete your profile before submitting.")
    try:
        result, _ = validated_claim(draft)
        for doc in draft.attachments:
            verified_file(draft, doc)
        draft.review_hash = review_stamp(member, draft)
    except ClaimError as exc:
        raise HTTPException(422, str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(
            422, "Check the receipts and profile before reviewing."
        ) from exc
    result.update(
        token=draft.review_hash,
        profile=ClaimProfile.model_validate(member).model_dump(),
    )
    try:
        db.commit()
    except StaleDataError as exc:
        raise HTTPException(409, drafts.CONFLICT) from exc
    return result


@router.post("/{draft_id}/submit")
def submit(
    draft_id: UUID, body: Review, db: Database, account: CurrentMember, version: Version
):
    db.close()  # Release the authentication read before preparing workbooks.
    try:
        acceptance = accept_claim(
            account.id, draft_id, version, review_token=body.token
        )
    except DraftNotFoundError as exc:
        raise HTTPException(404, "Draft not found.") from exc
    except ClaimConflictError as exc:
        raise HTTPException(
            409, "Your profile or draft changed. Review it again."
        ) from exc
    except (ClaimError, ValidationError) as exc:
        raise HTTPException(
            422, "Check your files and profile, then review again."
        ) from exc
    if acceptance.created:
        log_member_activity(PURCHASE_REQUEST_SUBMITTED, account.login_email)
    return {"reference": acceptance.reference, "status": acceptance.status}
