"""
Success router for the /success endpoint.
"""

from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from src.core.business_time import business_time, stored_utc
from src.db.schema import get_db
from src.models.drafts import money
from src.routers.utils import Principal, current_member, templates
from src.services.submission_tracking import (
    accepted_batch,
    purchase_report,
    report_path,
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
    receipt = accepted_batch(db, account.id, str(submission_id))
    if not receipt:
        return RedirectResponse("/dashboard", status_code=303)
    doc = purchase_report(db, receipt.reference)
    return templates.TemplateResponse(
        request=request,
        name="success.html",
        context={
            "report": doc.filename if doc and report_path(doc) else None,
            "pending": doc is None and receipt.status in ("received", "delivering"),
            "date": business_time(stored_utc(receipt.accepted_at)).strftime(
                "%b %d, %Y"
            ),
            "total": money(receipt.total_cad),
            "receipt": receipt,
        },
        headers={"Cache-Control": "private, no-store"},
    )
