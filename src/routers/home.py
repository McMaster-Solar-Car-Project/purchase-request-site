"""Home router for the post-login main menu."""

import logging

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import HTTPException
from sqlalchemy.orm import Session

from src.db.schema import get_db
from src.models.user_service import get_profile_summary, is_user_profile_complete
from src.routers.utils import get_authenticated_user_email, templates

logger = logging.getLogger(__name__)

router = APIRouter(tags=["home"])


@router.get("/home")
def home(
    request: Request,
    updated: bool = False,
    db: Session = Depends(get_db),
    authenticated_email: str = Depends(get_authenticated_user_email),
):
    """Display the authenticated post-login main menu."""
    user = get_profile_summary(db, authenticated_email)
    if not user:
        logger.error(f"User not found in database: {authenticated_email}")
        raise HTTPException(status_code=404, detail="User not found")

    return templates.TemplateResponse(
        request=request,
        name="main_menu.html",
        context={
            "title": "Home - Purchase Request Site",
            "user": user,
            "profile_is_complete": is_user_profile_complete(user),
            "profile_updated": updated,
        },
    )
