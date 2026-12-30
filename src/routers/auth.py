"""Exchange a fresh Firebase sign-in for a CSRF-protected site session."""

import secrets

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from limits import RateLimitItemPerHour
from sqlalchemy import update
from sqlalchemy.orm import Session

from src.core.identity import normalize_email
from src.core.logging_utils import LOGIN_SUCCEEDED, log_user_activity
from src.core.settings import get_settings
from src.db.schema import User, get_db
from src.routers.utils import Principal, current_member, limiter, templates
from src.services import accounts
from src.services.reset_email import deliver_reset

router = APIRouter(tags=["auth"])


def page(request: Request, email: str = ""):
    settings = get_settings()
    return templates.TemplateResponse(
        request=request,
        name="account.html",
        context={
            "login_email": email,
            "project": settings.firebase_project_id,
            "api_key": settings.firebase_api_key,
            "club_email": settings.is_production and bool(settings.gmail_oauth),
            "emulator": settings.firebase_browser_emulator
            if settings.is_testing
            else "",
        },
    )


@router.get("/login")
def login_page(request: Request):
    return page(request)


@router.get("/account")
def account_page(request: Request, account: Principal = Depends(current_member)):
    return page(request, account.login_email)


@router.post("/password-reset")
@limiter.limit("10/minute")
def password_reset(
    request: Request, tasks: BackgroundTasks, email: str = Form(max_length=254)
):
    try:
        grant = get_settings().gmail_grant
    except ValueError:
        grant = None
    if not grant:
        return Response(status_code=503)
    address = normalize_email(email)
    if address:
        if not limiter.limiter.hit(RateLimitItemPerHour(3), "password-reset", address):
            return Response(status_code=429)
        tasks.add_task(deliver_reset, grant, address)
    return Response(status_code=202)


@router.post("/login")
@limiter.limit("30/minute")
def login(request: Request, db: Session = Depends(get_db)):
    try:
        identity = accounts.authenticate(request)
        user_id, version = accounts.authorize(db, identity)
    except HTTPException as exc:
        if "user_id" in request.session:
            request.session.clear()
        return JSONResponse({"error": "sign_in_failed"}, status_code=exc.status_code)
    request.session.clear()
    request.session.update(
        user_id=user_id,
        version=version,
        uid=identity.subject,
        auth_time=identity.auth_time,
        csrf=secrets.token_urlsafe(32),
    )
    log_user_activity(LOGIN_SUCCEEDED, identity.email)
    return Response(status_code=204)


@router.post("/logout")
def logout(request: Request, db: Session = Depends(get_db)):
    uid = request.session.get("uid")
    if uid:
        # Invalidate even copied site cookies when the provider is unreachable.
        changed = db.scalar(
            update(User)
            .where(
                User.id == request.session["user_id"],
                User.firebase_uid == uid,
                User.session_version == request.session["version"],
            )
            .values(session_version=User.session_version + 1)
            .returning(User.id)
        )
        db.commit()
        if changed is not None:
            try:
                with accounts.provider() as api:
                    api.revoke_refresh_tokens(uid)
            except HTTPException:
                # The browser uses in-memory Firebase auth and already signed out.
                pass
    request.session.clear()
    return RedirectResponse("/login", status_code=303)
