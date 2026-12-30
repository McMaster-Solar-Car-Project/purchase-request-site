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

from src.core.logging_utils import PURCHASE_REQUEST_SUBMITTED, log_user_activity
from src.core.settings import MAX_FORMS, get_settings
from src.db.models import ClaimDraft, User
from src.db.schema import get_db
from src.models.drafts import (
    Evidence,
    FileSpec,
    ImportDraft,
    Item,
    NewDraft,
    Purchase,
    Review,
    snapshot,
)
from src.models.user_service import is_user_profile_complete
from src.routers.utils import Principal, current_member
from src.services import drafts
from src.services.draft_files import submission_data, verified_file
from src.services.invoice_forms import SubmissionError, parse_invoices
from src.services.submission_tracking import accepted_batch
from src.services.submission_workflow import (
    SubmissionConflictError,
    accept_submission,
    review_stamp,
)

router = APIRouter(prefix="/api/drafts", tags=["drafts"])
Member = Annotated[Principal, Depends(current_member)]
Database = Annotated[Session, Depends(get_db)]


def revision(if_match: Annotated[str | None, Header()] = None) -> int:
    if not if_match:
        raise HTTPException(428, "Send the saved revision with If-Match.")
    try:
        return int(if_match.strip('"'))
    except ValueError as exc:
        raise HTTPException(400, "Invalid revision.") from exc


Version = Annotated[int, Depends(revision)]


def editable(
    draft_id: UUID, db: Database, member: Member, version: Version
) -> ClaimDraft:
    return drafts.locked(db, member.id, str(draft_id), version)


Editable = Annotated[ClaimDraft, Depends(editable)]


@router.get("/current")
def current(request: Request, db: Database, member: Member):
    return {
        "owner": member.id,
        "csrf": request.session["csrf"],
        **snapshot(drafts.active(db, member.id)),
    }


@router.post("")
def create(body: NewDraft, db: Database, member: Member):
    return drafts.create(db, member.id, body, [])


@router.post("/import")
async def import_draft(request: Request, db: Database, member: Member):
    async with request.form(
        max_files=MAX_FORMS * 2, max_fields=1, max_part_size=8 * 1024 * 1024
    ) as form:
        try:
            payload = ImportDraft.model_validate_json(str(form.get("manifest", "")))
            return await run_in_threadpool(
                drafts.import_legacy, db, member.id, payload, form
            )
        except ValidationError as exc:
            raise HTTPException(
                422, "Unsupported local draft. Your original is still on this device."
            ) from exc
        except SubmissionError as exc:
            raise HTTPException(422, str(exc)) from exc


@router.delete("/{draft_id}")
def discard(db: Database, draft: Editable):
    drafts.close(draft)
    return drafts.save(db, draft)


@router.post("/{draft_id}/invoices")
def add_invoice(body: Purchase, db: Database, draft: Editable):
    if len(draft.invoices) >= MAX_FORMS or any(
        p["id"] == str(body.id) for p in draft.invoices
    ):
        raise HTTPException(422, f"Use up to {MAX_FORMS} distinct receipts.")
    draft.invoices = [*draft.invoices, body.model_dump(mode="json")]
    return drafts.save(db, draft)


def replace(draft: ClaimDraft, invoice_id: UUID, new: dict) -> None:
    key = str(invoice_id)
    drafts.find(draft.invoices, key)
    if new["id"] != key:
        raise HTTPException(422, "The purchase ID cannot change.")
    draft.invoices = [new if p["id"] == key else p for p in draft.invoices]


@router.put("/{draft_id}/invoices/{invoice_id}")
def edit_invoice(invoice_id: UUID, body: Purchase, db: Database, draft: Editable):
    replace(draft, invoice_id, body.model_dump(mode="json"))
    return drafts.save(db, draft)


@router.delete("/{draft_id}/invoices/{invoice_id}")
def remove_invoice(invoice_id: UUID, db: Database, draft: Editable):
    key = str(invoice_id)
    drafts.find(draft.invoices, key)
    draft.invoices = [p for p in draft.invoices if p["id"] != key]
    draft.attachments = drafts.without_attachment(draft, key)
    return drafts.save(db, draft)


@router.post("/{draft_id}/invoices/{invoice_id}/items")
@router.put("/{draft_id}/invoices/{invoice_id}/items/{item_id}")
@router.delete("/{draft_id}/invoices/{invoice_id}/items/{item_id}")
def item(
    request: Request,
    invoice_id: UUID,
    db: Database,
    draft: Editable,
    body: Item | None = None,
    item_id: UUID | None = None,
):
    purchase = drafts.find(draft.invoices, str(invoice_id))
    rows = purchase["items"].copy()
    if request.method == "POST":
        if not body:
            raise HTTPException(422, "Provide the new item.")
        rows.append(body.model_dump(mode="json"))
    else:
        index = rows.index(drafts.find(rows, str(item_id)))
        if request.method == "DELETE":
            rows.pop(index)
        elif body and body.id == item_id:
            rows[index] = body.model_dump(mode="json")
        else:
            raise HTTPException(422, "The item ID cannot change.")
    try:
        updated = Purchase.model_validate({**purchase, "items": rows})
    except ValidationError as exc:
        raise HTTPException(422, "Check the item count and IDs.") from exc
    replace(draft, invoice_id, updated.model_dump(mode="json"))
    return drafts.save(db, draft)


@router.put("/{draft_id}/invoices/{invoice_id}/attachments/{kind}")
async def upload(
    request: Request,
    draft_id: UUID,
    invoice_id: UUID,
    kind: Evidence,
    db: Database,
    member: Member,
    version: Version,
):
    async with request.form(max_files=1, max_fields=2) as form:
        file = form.get("file")
        if not isinstance(file, UploadFile):
            raise HTTPException(422, "Choose a file.")
        try:
            spec = FileSpec.model_validate(
                {
                    "kind": kind,
                    "invoice_id": invoice_id,
                    "size": form.get("size"),
                    "sha256": form.get("sha256"),
                }
            )
            return await run_in_threadpool(
                drafts.upload_file, db, member.id, str(draft_id), version, spec, file
            )
        except ValidationError as exc:
            raise HTTPException(
                422, "Missing or invalid file size or checksum."
            ) from exc
        except SubmissionError as exc:
            raise HTTPException(
                422,
                {
                    "invalid_file": "Choose a PDF, PNG, JPEG or GIF with matching contents.",
                    "file_too_large": "This file exceeds the per-file limit.",
                    "batch_too_large": "This file exceeds the draft upload limit.",
                }.get(exc.error_code, str(exc)),
            ) from exc


@router.delete("/{draft_id}/invoices/{invoice_id}/attachments/{kind}")
def remove_attachment(invoice_id: UUID, kind: Evidence, db: Database, draft: Editable):
    remaining = drafts.without_attachment(draft, str(invoice_id), kind)
    if len(remaining) == len(draft.attachments):
        raise HTTPException(404, "File not found.")
    draft.attachments = remaining
    return drafts.save(db, draft)


@router.get("/{draft_id}/files/{file_id}")
def download(draft_id: UUID, file_id: UUID, db: Database, member: Member):
    draft = db.get(ClaimDraft, (member.id, str(draft_id)))
    if not draft or draft.state != "active":
        raise HTTPException(404, "No active draft.")
    doc = drafts.find(draft.attachments, str(file_id))
    try:
        path = verified_file(draft, doc)
    except SubmissionError as exc:
        raise HTTPException(410, str(exc)) from exc
    return FileResponse(
        path,
        filename=doc["name"],
        media_type="application/octet-stream",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.post("/{draft_id}/review")
def review(db: Database, draft: Editable):
    user = db.get_one(User, draft.user_id)
    if not is_user_profile_complete(user):
        raise HTTPException(422, "Complete your profile before submitting.")
    result = snapshot(draft)
    if not result["ready"]:
        raise HTTPException(
            422, "Complete each receipt and reach the minimum before reviewing."
        )
    try:
        with submission_data(draft) as data:
            parse_invoices(data, get_settings().minimum_total_cad_amount)
        draft.review_hash = review_stamp(user, draft)
    except (SubmissionError, ValidationError) as exc:
        raise HTTPException(
            422, "Verify the purchases, files and profile before submitting."
        ) from exc
    result.update(
        token=draft.review_hash,
        profile={
            "name": user.name,
            "team": user.team,
            "email": user.email,
            "transfer": user.personal_email,
            "address": user.address,
        },
    )
    try:
        db.commit()
    except StaleDataError as exc:
        raise HTTPException(409, drafts.CONFLICT) from exc
    return result


@router.post("/{draft_id}/submit")
def submit(
    draft_id: UUID, body: Review, db: Database, member: Member, version: Version
):
    key = str(draft_id)
    draft = db.get(ClaimDraft, (member.id, key))
    if not draft:
        raise HTTPException(404, "Draft not found.")
    if draft.revision != version or body.token != draft.review_hash:
        raise HTTPException(409, "The draft changed. Review it again.")
    existing = accepted_batch(db, member.id, key)
    if existing and draft.state == "submitted":
        return {"reference": existing.reference, "status": existing.status}
    if draft.state != "active":
        raise HTTPException(409, drafts.CONFLICT)
    db.close()
    try:
        with submission_data(draft) as data:
            receipt = accept_submission(
                member.id, draft_id, data, review_token=body.token
            )
    except SubmissionConflictError as exc:
        raise HTTPException(
            409, "Your profile or draft changed. Review it again."
        ) from exc
    except (SubmissionError, ValidationError) as exc:
        raise HTTPException(
            422, "Check your files and profile, then review again."
        ) from exc
    if not receipt.reference:
        raise HTTPException(409, "Check the submission status before continuing.")
    if receipt.created:
        log_user_activity(PURCHASE_REQUEST_SUBMITTED, member.login_email)
    return {"reference": receipt.reference, "status": receipt.status}
