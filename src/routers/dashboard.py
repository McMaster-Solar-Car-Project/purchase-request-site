"""Member dashboard."""

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from src.core.business_time import business_time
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
            "today": business_time().date().isoformat(),
            "user": user,
            "profile_is_complete": is_user_profile_complete(user),
            "max_items_per_form": MAX_ITEMS_PER_FORM,
            "max_forms": MAX_FORMS,
            "max_file_bytes": settings.max_upload_file_bytes,
            "file_limit": file_limit,
            "batch_limit": batch_limit,
            "minimum_total_cad_amount": f"{settings.minimum_total_cad_amount:.2f}",
        },
        headers={"Cache-Control": "no-store"},
    )
