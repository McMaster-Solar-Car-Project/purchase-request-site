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
from src.services.claim_tracking import (
    accepted_claim,
    purchase_report,
    report_path,
)

router = APIRouter(tags=["success"])


@router.get("/success")
def success_page(
    request: Request,
    draft_id: UUID | None = None,
    submission_id: UUID | None = None,
    account: Principal = Depends(current_member),
    db: Session = Depends(get_db),
):
    draft_id = draft_id or submission_id
    if not draft_id:
        return RedirectResponse("/dashboard", status_code=303)
    claim = accepted_claim(db, account.id, str(draft_id))
    if not claim:
        return RedirectResponse("/dashboard", status_code=303)
    doc = purchase_report(db, claim.reference)
    return templates.TemplateResponse(
        request=request,
        name="success.html",
        context={
            "report": doc.filename if doc and report_path(doc) else None,
            "pending": doc is None and claim.status in ("received", "delivering"),
            "date": business_time(stored_utc(claim.accepted_at)).strftime("%b %d, %Y"),
            "total": money(claim.total_cad),
            "claim": claim,
        },
        headers={"Cache-Control": "private, no-store"},
    )
