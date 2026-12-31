"""Owner-scoped history and verified purchase workbooks."""

from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.exceptions import HTTPException
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.core.business_time import business_time, stored_utc
from src.db.models import Claim, Document
from src.db.schema import get_db
from src.models.drafts import money
from src.routers.utils import Principal, current_member, templates
from src.services.claim_tracking import (
    purchase_report,
    report_path,
    verified_report,
)

router = APIRouter(tags=["download"])


@router.get("/submissions/{reference}/report", include_in_schema=False)
@router.get("/claims/{reference}/report")
def report_by_reference(
    reference: UUID,
    account: Principal = Depends(current_member),
    db: Session = Depends(get_db),
):
    claim = db.scalar(
        select(Claim).filter_by(member_id=account.id, reference=str(reference))
    )
    if not claim:
        raise HTTPException(404, "Report not found")
    report = purchase_report(db, claim.reference)
    if not report and claim.status in ("received", "delivering"):
        return Response(
            "Report pending. Check your history again later.",
            202,
            headers={"Cache-Control": "no-store", "Retry-After": "60"},
            media_type="text/plain",
        )
    content = verified_report(report)
    if not report or content is None:
        return Response(
            "Report unavailable.",
            503,
            headers={"Cache-Control": "no-store"},
            media_type="text/plain",
        )
    return Response(
        content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename={report.filename}",
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/submissions", include_in_schema=False)
@router.get("/claims")
def history(
    request: Request,
    page: int = Query(1, ge=1, le=1000000),
    account: Principal = Depends(current_member),
    db: Session = Depends(get_db),
):
    query = (
        select(Claim, Document)
        .outerjoin(
            Document,
            (Document.reference == Claim.reference) & (Document.kind == "purchase"),
        )
        .where(Claim.member_id == account.id)
        .order_by(Claim.accepted_at.desc(), Claim.reference)
        .offset((page - 1) * 20)
        .limit(21)
    )
    rows = db.execute(query).all()
    records = [
        {
            "reference": claim.reference,
            "date": business_time(stored_utc(claim.accepted_at)).strftime("%b %d, %Y"),
            "total": money(claim.total_cad),
            "status": claim.status,
            "available": report_path(doc) is not None,
            "pending": doc is None and claim.status in ("received", "delivering"),
        }
        for claim, doc in rows[:20]
    ]
    return templates.TemplateResponse(
        request=request,
        name="history.html",
        context={"records": records, "page": page, "more": len(rows) > 20},
    )
