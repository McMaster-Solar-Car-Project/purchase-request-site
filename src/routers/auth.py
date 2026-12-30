"""Exchange a verified Clerk session for the site's CSRF-protected cookie."""

import secrets

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import update
from sqlalchemy.orm import Session

from src.core.logging_utils import LOGIN_SUCCEEDED, log_user_activity
from src.core.settings import get_settings
from src.db.schema import User, get_db
from src.routers.utils import Principal, current_member, limiter, templates
from src.services import accounts

router = APIRouter(tags=["auth"])


def page(request: Request, screen: str):
    settings = get_settings()
    return templates.TemplateResponse(
        request=request,
        name="account.html",
        context={
            "screen": screen,
            "clerk_issuer": settings.clerk_issuer,
            "publishable_key": settings.clerk_publishable_key,
        },
    )


@router.get("/login")
def login_page(request: Request):
    return page(request, "login")


@router.get("/account")
def account_page(request: Request, account: Principal = Depends(current_member)):
    return page(request, "account")


@router.post("/login")
@limiter.limit("30/minute")
def login(request: Request, db: Session = Depends(get_db)):
    try:
        identity = accounts.authenticate(request)
        user_id, version = accounts.authorize(db, identity)
    except HTTPException as exc:
        # Clear an old member on a failed switch. Leave an anonymous CSRF
        # cookie alone when Clerk is winding down a revoked session.
        if "user_id" in request.session:
            request.session.clear()
        return JSONResponse({"error": "sign_in_failed"}, status_code=exc.status_code)
    request.session.clear()
    request.session.update(
        user_id=user_id,
        version=version,
        clerk_session=identity.session_id,
        csrf=secrets.token_urlsafe(32),
    )
    log_user_activity(LOGIN_SUCCEEDED, identity.email)
    return Response(status_code=204)


@router.post("/logout")
def logout(request: Request, db: Session = Depends(get_db)):
    sid = request.session.get("clerk_session")
    if sid:
        try:
            with accounts.provider() as api:
                api.sessions.revoke(session_id=sid)
        except HTTPException as exc:
            if exc.status_code != 401:
                # Invalidate even copied site cookies during a Clerk outage.
                db.execute(
                    update(User)
                    .where(
                        User.id == request.session["user_id"],
                        User.session_version == request.session["version"],
                    )
                    .values(session_version=User.session_version + 1)
                )
                db.commit()
                request.session.clear()
                return page(request, "logout_failed")
    request.session.clear()
    return RedirectResponse("/login", status_code=303)
