"""Member dashboard."""

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from src.core.business_time import business_time
from src.core.settings import (
    MAX_LINE_ITEMS_PER_RECEIPT,
    MAX_RECEIPTS,
    format_upload_size,
    get_settings,
)
from src.db.schema import get_db
from src.routers.utils import Principal, current_member, templates
from src.services.profiles import (
    get_profile_summary,
    is_profile_complete,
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
    claim_limit = format_upload_size(settings.max_claim_upload_bytes)
    member = get_profile_summary(db, account.id)
    if not member:
        logger.error(f"Member not found in database: {account.id}")
        raise HTTPException(status_code=404, detail="Member not found")

    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "today": business_time().date().isoformat(),
            "member": member,
            "profile_is_complete": is_profile_complete(member),
            "max_line_items_per_receipt": MAX_LINE_ITEMS_PER_RECEIPT,
            "max_receipts": MAX_RECEIPTS,
            "max_file_bytes": settings.max_upload_file_bytes,
            "file_limit": file_limit,
            "claim_limit": claim_limit,
            "minimum_total_cad_amount": f"{settings.minimum_total_cad_amount:.2f}",
        },
        headers={"Cache-Control": "no-store"},
    )
