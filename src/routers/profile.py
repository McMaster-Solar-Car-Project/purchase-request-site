"""Profile router for the /edit-profile endpoints."""

import logging

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.exceptions import HTTPException
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from src.core.settings import format_upload_size, get_settings
from src.db.schema import get_db
from src.models.user_service import (
    get_user_by_email,
    get_user_signature_as_data_url,
)
from src.routers.utils import get_authenticated_user_email, templates
from src.services.profile_updates import ProfileUploadSizeError, update_user_profile

logger = logging.getLogger(__name__)

router = APIRouter(tags=["profile"])


@router.get("/edit-profile")
def edit_profile_get(
    request: Request,
    error: str | None = None,
    db: Session = Depends(get_db),
    authenticated_email: str = Depends(get_authenticated_user_email),
):
    user = get_user_by_email(db, authenticated_email)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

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
            "user": user,
            "signature_data_url": get_user_signature_as_data_url(user),
            "has_void_cheque": user.has_valid_void_cheque,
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
    email: str = Form(...),
    personal_email: str = Form(...),
    team: str = Form(...),
    address: str = Form(...),
    signature: UploadFile = File(None),
    void_cheque: UploadFile = File(None),
    db: Session = Depends(get_db),
    authenticated_email: str = Depends(get_authenticated_user_email),
):
    user = get_user_by_email(db, authenticated_email)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    try:
        update_user_profile(
            user,
            name=name,
            email=email,
            personal_email=personal_email,
            team=team,
            address=address,
            signature=signature,
            void_cheque=void_cheque,
        )

        updated_email = user.email
        db.commit()
        request.session["user_email"] = updated_email

        return RedirectResponse(url="/home?updated=true", status_code=303)

    except ProfileUploadSizeError as exc:
        error = f"{exc.field}_too_large"
    except ValueError as exc:
        logger.warning(f"Profile update rejected for {authenticated_email}: {exc}")
        error = "update_failed"
    except Exception:
        logger.exception(f"Error updating profile for {authenticated_email}")
        error = "update_failed"

    db.rollback()
    return RedirectResponse(f"/edit-profile?error={error}", status_code=303)
