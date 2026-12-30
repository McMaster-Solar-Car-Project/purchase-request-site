"""
Success router for the /success endpoint.
"""

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from src.core.business_time import business_time
from src.db.schema import get_db
from src.routers.utils import Principal, current_member, templates
from src.services.submission_tracking import (
    purchase_report,
    submission_status,
    verified_report,
)

router = APIRouter(tags=["success"])


@router.get("/success")
def success_page(
    request: Request,
    submission_id: UUID | None = None,
    account: Principal = Depends(current_member),
    db: Session = Depends(get_db),
):
    if not submission_id:
        return RedirectResponse("/dashboard", status_code=303)
    receipt = submission_status(db, account.id, str(submission_id))
    if not receipt.get("accepted") and receipt["status"] != "succeeded":
        return RedirectResponse("/dashboard", status_code=303)

    report = None
    generated = None
    if receipt.get("accepted"):
        generated = business_time(datetime.fromisoformat(receipt["accepted_at"]))
        doc = purchase_report(db, receipt["reference"])
        if doc and verified_report(doc):
            report = doc.filename
        receipt["pending"] = doc is None and receipt["status"] in (
            "received",
            "delivering",
        )

    return templates.TemplateResponse(
        request=request,
        name="success.html",
        context={
            "report": report,
            "current_time": generated,
            "receipt": receipt,
            "submitted_draft_id": str(submission_id),
            "draft_owner_id": account.id,
        },
    )
