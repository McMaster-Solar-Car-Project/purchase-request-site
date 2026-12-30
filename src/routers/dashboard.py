"""
Dashboard router for the /dashboard and /submit-all-requests endpoints.
"""

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from src.core.business_time import business_time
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
    is_user_profile_complete,
)
from src.routers.utils import Principal, current_member, templates
from src.services.invoice_forms import SubmissionError
from src.services.submission_tracking import submission_status
from src.services.submission_workflow import (
    SubmissionConflictError,
    accept_submission,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["dashboard"])


@router.get("/dashboard")
def dashboard(
    request: Request,
    error: str | None = None,
    db: Session = Depends(get_db),
    account: Principal = Depends(current_member),
):
    settings = get_settings()
    file_limit = format_upload_size(settings.max_upload_file_bytes)
    batch_limit = format_upload_size(settings.max_submission_upload_bytes)
    user = get_profile_summary(db, account.id)
    if not user:
        logger.error(f"User not found in database: {account.id}")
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
        "invalid_submission": "Check each invoice date, currency, receipt and proof of payment.",
        "invalid_file": "Upload a valid PDF, PNG, JPG, JPEG, or GIF document.",
        "file_too_large": f"Choose a smaller invoice or proof of payment. Each file can be up to {file_limit}.",
        "batch_too_large": f"The files in this batch exceed {batch_limit} in total. Replace one or more with smaller files.",
        "profile_documents_failed": "We couldn't attach your signature or void cheque. Your batch hasn't been sent. Try submitting again.",
        "processing_failed": "We couldn't confirm receipt. Reload to check your saved draft. "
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
            "today": business_time().date().isoformat(),
            "user": user,
            "error_message": error_message,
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
    account: Principal = Depends(current_member),
    db: Session = Depends(get_db),
):
    return JSONResponse(
        submission_status(db, account.id, str(draft_id)),
        headers={"Cache-Control": "no-store"},
    )


def _submission_redirect(
    status: str, draft_id: str, error_code: str | None = None
) -> RedirectResponse:
    if status == "succeeded":
        url = f"/success?submission_id={draft_id}"
    elif status == "rejected":
        if error_code == "user_not_found":
            raise HTTPException(status_code=404, detail="User not found")
        url = f"/dashboard?error={error_code}" if error_code else "/dashboard"
    elif status == "processing":
        url = "/dashboard?error=submission_processing"
    else:
        url = "/dashboard?error=submission_needs_review"
    return RedirectResponse(url, status_code=303)


@router.post("/submit-all-requests")
async def submit_all_requests(
    request: Request,
    db: Session = Depends(get_db),
    account: Principal = Depends(current_member),
):
    # The CSRF dependency owns the multipart limits and the upload lifetime.
    form_data = await request.form()
    if len(form_data.getlist("draft_id")) != 1:
        raise HTTPException(400, "Exactly one draft ID is required")
    try:
        key = UUID(str(form_data["draft_id"]))
    except ValueError as exc:
        raise HTTPException(400, "Invalid draft ID") from exc
    if form_data.getlist("draft_owner_id") != [str(account.id)]:
        raise HTTPException(409, "The signed-in account changed")
    db.close()  # Release the authentication read while preparing reports.
    try:
        result = await run_in_threadpool(accept_submission, account.id, key, form_data)
    except SubmissionConflictError as exc:
        raise HTTPException(
            409, "Different content was already accepted for this draft"
        ) from exc
    except SubmissionError as exc:
        return _submission_redirect("rejected", str(key), exc.error_code)
    except Exception as exc:
        logger.error("Submission interrupted (%s)", type(exc).__name__)
        return _submission_redirect("rejected", str(key), "processing_failed")

    if result.created:
        log_user_activity(PURCHASE_REQUEST_SUBMITTED, account.login_email)
    if result.reference:
        return RedirectResponse(
            f"/success?submission_id={key}",
            status_code=303,
            headers={"X-Reimbursement-Reference": result.reference},
        )
    return _submission_redirect(result.status, str(key))
