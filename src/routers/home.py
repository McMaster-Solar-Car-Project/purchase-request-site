"""Home router for the post-login main menu."""

import logging

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import HTTPException
from sqlalchemy.orm import Session

from src.db.schema import get_db
from src.routers.utils import Principal, current_member, templates
from src.services.profiles import get_profile_summary, is_profile_complete

logger = logging.getLogger(__name__)

router = APIRouter(tags=["home"])


@router.get("/home")
def home(
    request: Request,
    updated: bool = False,
    db: Session = Depends(get_db),
    account: Principal = Depends(current_member),
):
    """Display the authenticated post-login main menu."""
    member = get_profile_summary(db, account.id)
    if not member:
        logger.error(f"Member not found in database: {account.id}")
        raise HTTPException(status_code=404, detail="Member not found")

    return templates.TemplateResponse(
        request=request,
        name="main_menu.html",
        context={
            "title": "Home - Purchase Request Site",
            "member": member,
            "login_email": account.login_email,
            "profile_is_complete": is_profile_complete(member),
            "profile_updated": updated,
        },
    )
