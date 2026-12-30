"""
Download router for the /download-excel.
"""

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.exceptions import HTTPException
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.core.business_time import business_time, stored_utc
from src.db.models import Document, Reimbursement
from src.db.schema import get_db
from src.google_drive import download_file_from_drive
from src.models.drafts import money
from src.routers.utils import Principal, current_member, templates
from src.services.submission_tracking import (
    accepted_batch,
    purchase_filename,
    purchase_report,
    verified_report,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["download"])


@router.get("/download-excel")
def download_excel(
    request: Request,
    submission_id: UUID | None = None,
    account: Principal = Depends(current_member),
    db: Session = Depends(get_db),
):
    """Serve a frozen report to its owner. Older receipts used session downloads."""
    if submission_id:
        batch = accepted_batch(db, account.id, str(submission_id))
        if batch:
            return serve(db, batch)
        raise HTTPException(404, "Report not found")
    download_info = request.session.get("download_info")
    if not isinstance(download_info, dict):
        raise HTTPException(status_code=404, detail="Excel file not found")
    if download_info.get("submission_id") is not None:
        raise HTTPException(
            status_code=404, detail="This report is no longer available in this session"
        )

    drive_folder_id = download_info.get("drive_folder_id")
    excel_file = download_info.get("excel_file")
    if (
        not isinstance(drive_folder_id, str)
        or not isinstance(excel_file, str)
        or not purchase_filename(excel_file)
    ):
        raise HTTPException(status_code=404, detail="Excel file not found")

    try:
        db.close()
        file_content = download_file_from_drive(drive_folder_id, excel_file)
        return Response(
            content=file_content,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": f"attachment; filename={excel_file}",
                "Cache-Control": "no-store",
            },
        )

    except Exception:
        logger.exception(f"Failed to download {excel_file} from Google Drive")
        raise HTTPException(
            status_code=404, detail="Excel file not found in Google Drive"
        ) from None


def serve(db: Session, batch: Reimbursement) -> Response:
    report = purchase_report(db, batch.reference)
    if not report and batch.status in ("received", "delivering"):
        return Response(
            "Report pending. Check your history again later.",
            202,
            headers={"Cache-Control": "no-store", "Retry-After": "60"},
            media_type="text/plain",
        )
    content = verified_report(report)
    if not report or content is None:
        return Response(
            "Report unavailable. Give Finance your reference.",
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


@router.get("/submissions/{reference}/report")
def report_by_reference(
    reference: UUID,
    account: Principal = Depends(current_member),
    db: Session = Depends(get_db),
):
    batch = db.scalar(
        select(Reimbursement).filter_by(user_id=account.id, reference=str(reference))
    )
    if not batch:
        raise HTTPException(404, "Report not found")
    return serve(db, batch)


@router.get("/submissions")
def history(
    request: Request,
    page: int = Query(1, ge=1, le=1000000),
    account: Principal = Depends(current_member),
    db: Session = Depends(get_db),
):
    query = (
        select(Reimbursement, Document)
        .outerjoin(
            Document,
            (Document.reference == Reimbursement.reference)
            & (Document.kind == "purchase"),
        )
        .where(Reimbursement.user_id == account.id)
        .order_by(Reimbursement.accepted_at.desc(), Reimbursement.reference)
        .offset((page - 1) * 20)
        .limit(21)
    )
    rows = db.execute(query).all()
    records = [
        {
            "reference": batch.reference,
            "date": business_time(stored_utc(batch.accepted_at)).strftime("%b %d, %Y"),
            "total": money(batch.total_cad),
            "status": batch.status,
            "available": bool(verified_report(doc)),
            "pending": doc is None and batch.status in ("received", "delivering"),
        }
        for batch, doc in rows[:20]
    ]
    return templates.TemplateResponse(
        request=request,
        name="history.html",
        context={"records": records, "page": page, "more": len(rows) > 20},
    )
