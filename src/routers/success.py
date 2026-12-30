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
    purchase_filename,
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
    """Display success page after purchase request submission"""
    download_info = None
    receipt = {}
    generated = business_time()
    draft_owner_id = None
    if submission_id is not None:
        draft_owner_id = account.id
        receipt = submission_status(db, draft_owner_id, str(submission_id))
        if receipt.get("accepted"):
            generated = business_time(datetime.fromisoformat(receipt["accepted_at"]))
            doc = purchase_report(db, receipt["reference"])
            if doc and verified_report(doc):
                download_info = {
                    "excel_file": doc.filename,
                    "download_url": f"/submissions/{receipt['reference']}/report",
                }
            else:
                receipt["pending"] = doc is None and receipt["status"] in (
                    "received",
                    "delivering",
                )
        elif receipt["status"] != "succeeded":
            return RedirectResponse("/dashboard", status_code=303)

    session_download_info = request.session.get("download_info")
    if submission_id is None and not session_download_info:
        return RedirectResponse("/dashboard", status_code=303)
    if (
        not receipt.get("accepted")
        and not download_info
        and isinstance(session_download_info, dict)
    ):
        excel_file = session_download_info.get("excel_file")
        report_id = session_download_info.get("submission_id")
        matches_report = submission_id is None or str(submission_id) == report_id
        if (
            matches_report
            and isinstance(excel_file, str)
            and purchase_filename(excel_file)
            and isinstance(session_download_info.get("drive_folder_id"), str)
        ):
            download_info = {
                "excel_file": excel_file,
                "download_url": f"/download-excel?submission_id={report_id}"
                if report_id
                else "/download-excel",
            }

    return templates.TemplateResponse(
        request=request,
        name="success.html",
        context={
            "download_info": download_info,
            "current_time": generated,
            "receipt": receipt,
            "submitted_draft_id": str(submission_id) if submission_id else None,
            "draft_owner_id": draft_owner_id,
        },
        headers={"Cache-Control": "no-store"},
    )
