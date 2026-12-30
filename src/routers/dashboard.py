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
from src.services.submission_workflow import (
    SubmissionConflictError,
    accept_submission,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["dashboard"])


@router.get("/dashboard")
def dashboard(
    request: Request,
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

    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "title": "Purchase Request Site",
            "today": business_time().date().isoformat(),
            "user": user,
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
        raise HTTPException(409, "Check this batch before submitting again.") from exc
    except SubmissionError as exc:
        return JSONResponse({"error": exc.error_code}, status_code=422)
    except Exception as exc:
        logger.error("Submission interrupted (%s)", type(exc).__name__)
        return JSONResponse({"error": "processing_failed"}, status_code=500)

    if result.created:
        log_user_activity(PURCHASE_REQUEST_SUBMITTED, account.login_email)
    return RedirectResponse(
        f"/success?submission_id={key}",
        status_code=303,
        headers={"X-Reimbursement-Reference": result.reference},
    )
