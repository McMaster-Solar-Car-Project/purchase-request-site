"""
Dashboard router for the /dashboard and /submit-all-requests endpoints.
"""

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from src.core.logging_utils import PURCHASE_REQUEST_SUBMITTED, log_user_activity
from src.core.settings import (
    MAX_FORMS,
    MAX_ITEMS_PER_FORM,
    format_upload_size,
    get_settings,
)
from src.db.schema import get_db
from src.models.user_service import (
    get_profile_summary,
    get_user_id_by_email,
    is_user_profile_complete,
)
from src.routers.utils import AuthRedirect, get_authenticated_user_email, templates
from src.services.submission_tracking import (
    claim_submission,
    finish_submission,
    submission_status,
)
from src.services.submission_workflow import process_submission_workflow

logger = logging.getLogger(__name__)

router = APIRouter(tags=["dashboard"])


@router.get("/dashboard")
def dashboard(
    request: Request,
    updated: bool = False,
    error: str | None = None,
    db: Session = Depends(get_db),
    authenticated_email: str = Depends(get_authenticated_user_email),
):
    settings = get_settings()
    file_limit = format_upload_size(settings.max_upload_file_bytes)
    batch_limit = format_upload_size(settings.max_submission_upload_bytes)
    user = get_profile_summary(db, authenticated_email)
    if not user:
        logger.error(f"User not found in database: {authenticated_email}")
        raise HTTPException(status_code=404, detail="User not found")

    errors = {
        "no_forms": "Please complete at least one invoice form before submitting. Make sure to fill in the vendor name, purchase date, upload an invoice file, and add at least one item.",
        "invalid_items": "Please fully complete each item row before submitting.",
        "missing_vendor": "Enter a vendor for each invoice you started, or clear that invoice.",
        "missing_cad_amount": "Enter the Canadian amount paid for each USD invoice.",
        "zero_usd_total": "Each USD invoice must total more than zero. Check the item prices and fees.",
        "too_many_items": f"Each invoice can include up to {MAX_ITEMS_PER_FORM} items.",
        "below_minimum": "Total Canadian amount must be at least "
        f"${settings.minimum_total_cad_amount:.2f} CAD.",
        "invalid_submission": "Please check the highlighted purchase request details and try again.",
        "invalid_file": "Upload a valid PDF, PNG, JPG, JPEG, or GIF document.",
        "file_too_large": f"Choose a smaller invoice or proof of payment. Each file can be up to {file_limit}.",
        "batch_too_large": f"The files in this batch exceed {batch_limit} in total. Replace one or more with smaller files.",
        "profile_documents_failed": "We couldn't attach your signature or void cheque. Your batch hasn't been sent. Try submitting again.",
        "processing_failed": "We couldn't generate the reports. Your batch hasn't been sent to finance. "
        "Try again or contact finance if this keeps happening.",
        "submission_needs_review": "Your submission needs attention. Check with finance before submitting again.",
        "submission_processing": "This batch is already being processed. Do not submit it again.",
    }
    error_message = errors.get(error) if error else None

    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "title": "Purchase Request Site",
            "user": user,
            "error_message": error_message,
            "profile_updated": updated and not error_message,
            "profile_is_complete": is_user_profile_complete(user),
            "max_items_per_form": MAX_ITEMS_PER_FORM,
            "max_forms": MAX_FORMS,
            "max_file_bytes": settings.max_upload_file_bytes,
            "max_batch_bytes": settings.max_submission_upload_bytes,
            "file_limit": file_limit,
            "batch_limit": batch_limit,
            "minimum_total_cad_amount": f"{settings.minimum_total_cad_amount:.2f}",
            "minimum_total_cad_cents": int(settings.minimum_total_cad_amount * 100),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/draft-submissions/{draft_id}")
def draft_submission_status(
    request: Request,
    draft_id: UUID,
    db: Session = Depends(get_db),
):
    try:
        user_id = get_user_id_by_email(db, get_authenticated_user_email(request))
    except AuthRedirect:
        user_id = None
    if user_id is None:
        return JSONResponse(
            {"error": "login_required"},
            status_code=401,
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(
        submission_status(db, user_id, str(draft_id)),
        headers={"Cache-Control": "no-store"},
    )


@router.post("/submit-all-requests")
async def submit_all_requests(
    request: Request,
    authenticated_email: str = Depends(get_authenticated_user_email),
):
    async with request.form(
        max_files=MAX_FORMS * 2,
        max_fields=MAX_FORMS * (MAX_ITEMS_PER_FORM * 5 + 10) + 2,  # draft ID and owner
    ) as form_data:
        raw_draft_id = form_data.get("draft_id")
        draft_id = None
        claim = None
        if raw_draft_id:
            try:
                draft_id = str(UUID(str(raw_draft_id)))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid draft ID") from exc
            claim = await run_in_threadpool(
                claim_submission,
                authenticated_email,
                draft_id,
                str(form_data.get("draft_owner_id", "")),
            )
            if not claim.claimed:
                redirect = {
                    "succeeded": f"/success?submission_id={draft_id}",
                    "processing": "/dashboard?error=submission_processing",
                }.get(claim.status, "/dashboard?error=submission_needs_review")
                return RedirectResponse(redirect, status_code=303)
        request.session.pop("download_info", None)
        try:
            result = await process_submission_workflow(form_data, authenticated_email)
        except Exception:
            if claim and draft_id:
                await run_in_threadpool(
                    finish_submission, claim.user_id, draft_id, "needs_review"
                )
            raise
        if claim and draft_id:
            await run_in_threadpool(
                finish_submission, claim.user_id, draft_id, result.submission_status
            )
        if result.submission_status == "succeeded":
            log_user_activity(PURCHASE_REQUEST_SUBMITTED, authenticated_email)
            if result.download_info is not None:
                request.session["download_info"] = {
                    **result.download_info,
                    "submission_id": draft_id,
                }
        url = result.redirect_url
        if draft_id:
            if result.submission_status == "succeeded":
                url = f"/success?submission_id={draft_id}"
            elif result.submission_status == "needs_review":
                url = "/dashboard?error=submission_needs_review"
        return RedirectResponse(url=url, status_code=303)
