"""
Success router for the /success endpoint.
"""

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from src.db.schema import get_db
from src.models.user_service import get_user_id_by_email
from src.routers.utils import get_authenticated_user_email, templates
from src.services.submission_tracking import submission_status

router = APIRouter(tags=["success"])


@router.get("/success")
def success_page(
    request: Request,
    submission_id: UUID | None = None,
    authenticated_email: str = Depends(get_authenticated_user_email),
    db: Session = Depends(get_db),
):
    """Display success page after purchase request submission"""
    download_info = None
    draft_owner_id = None
    if submission_id is not None:
        draft_owner_id = get_user_id_by_email(db, authenticated_email)
        if draft_owner_id is None:
            return RedirectResponse("/login", status_code=303)
        status = submission_status(db, draft_owner_id, str(submission_id))["status"]
        if status != "succeeded":
            return RedirectResponse("/dashboard", status_code=303)

    session_download_info = request.session.get("download_info")
    if submission_id is None and not session_download_info:
        return RedirectResponse("/dashboard", status_code=303)
    if isinstance(session_download_info, dict):
        excel_file = session_download_info.get("excel_file")
        report_id = session_download_info.get("submission_id")
        matches_report = submission_id is None or str(submission_id) == report_id
        if (
            matches_report
            and isinstance(excel_file, str)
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
            "current_time": datetime.now(),
            "submitted_draft_id": str(submission_id) if submission_id else None,
            "draft_owner_id": draft_owner_id,
        },
        headers={"Cache-Control": "no-store"},
    )
