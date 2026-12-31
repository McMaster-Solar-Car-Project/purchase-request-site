"""Profile router for the /edit-profile endpoints."""

import logging

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.exceptions import HTTPException
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from src.core.settings import format_upload_size, get_settings
from src.db.schema import get_db
from src.routers.utils import Principal, current_member, templates
from src.services.profile_updates import ProfileUploadSizeError, update_profile
from src.services.profiles import (
    get_member_by_id,
    signature_data_url,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["profile"])


@router.get("/edit-profile")
def edit_profile_get(
    request: Request,
    error: str | None = None,
    db: Session = Depends(get_db),
    account: Principal = Depends(current_member),
):
    member = get_member_by_id(db, account.id)
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    settings = get_settings()
    signature_limit = format_upload_size(settings.max_signature_upload_bytes)
    cheque_limit = format_upload_size(settings.max_void_cheque_upload_bytes)
    messages = {
        "update_failed": "We couldn't save your profile. Check your details, signature image and void cheque PDF.",
        "signature_too_large": f"Choose a signature image of {signature_limit} or less.",
        "void_cheque_too_large": f"Choose a void cheque PDF of {cheque_limit} or less.",
    }
    return templates.TemplateResponse(
        request=request,
        name="edit_profile.html",
        context={
            "title": "Edit Profile - Purchase Request Site",
            "member": member,
            "signature_data_url": signature_data_url(member),
            "has_void_cheque": member.has_valid_void_cheque,
            "max_signature_bytes": settings.max_signature_upload_bytes,
            "max_cheque_bytes": settings.max_void_cheque_upload_bytes,
            "signature_limit": signature_limit,
            "cheque_limit": cheque_limit,
            "upload_error": messages.get(error or ""),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/edit-profile")
def edit_profile_post(
    request: Request,
    name: str = Form(...),
    contact_email: str = Form(...),
    etransfer_email: str = Form(...),
    team: str = Form(...),
    address: str = Form(...),
    signature: UploadFile = File(None),
    void_cheque: UploadFile = File(None),
    db: Session = Depends(get_db),
    account: Principal = Depends(current_member),
):
    member = get_member_by_id(db, account.id)
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    try:
        update_profile(
            member,
            name=name,
            contact_email=contact_email,
            etransfer_email=etransfer_email,
            team=team,
            address=address,
            signature=signature,
            void_cheque=void_cheque,
        )

        db.commit()

        return RedirectResponse(url="/home?updated=true", status_code=303)

    except ProfileUploadSizeError as exc:
        error = f"{exc.field}_too_large"
    except ValueError as exc:
        logger.warning(f"Profile update rejected for {account.id}: {exc}")
        error = "update_failed"
    except Exception:
        logger.exception(f"Error updating profile for {account.id}")
        error = "update_failed"

    db.rollback()
    return RedirectResponse(f"/edit-profile?error={error}", status_code=303)
