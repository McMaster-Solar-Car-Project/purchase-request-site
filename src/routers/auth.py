"""Local email/password sign-in, password resets and account settings."""

from fastapi import APIRouter, BackgroundTasks, Depends, Form, Query, Request
from fastapi.responses import RedirectResponse
from limits import RateLimitItemPerHour
from sqlalchemy.orm import Session

from src.core.identity import normalize_email
from src.core.logging_utils import LOGIN_SUCCEEDED, log_member_activity
from src.db.schema import get_db
from src.routers.utils import Principal, current_member, limiter, templates
from src.services import accounts, reset_email

router = APIRouter(tags=["auth"])

NOTICES = {
    "password_updated": "Password updated. Sign in with your new password.",
}


def _account_page(
    request: Request,
    *,
    login_email: str = "",
    email_value: str = "",
    error: str = "",
    notice: str = "",
    status_code: int = 200,
):
    return templates.TemplateResponse(
        request=request,
        name="account.html",
        context={
            "login_email": login_email,
            "email_value": email_value or login_email,
            "error": error,
            "notice": notice,
        },
        status_code=status_code,
    )


@router.get("/login")
def login_page(request: Request, notice: str | None = None):
    return _account_page(request, notice=NOTICES.get(notice or "", ""))


@router.post("/login")
@limiter.limit("30/minute")
def login(
    request: Request,
    email: str = Form(default="", max_length=254),
    password: str = Form(default="", max_length=256),
    db: Session = Depends(get_db),
):
    member = accounts.authenticate_password(db, email, password)
    if member is None or not member.login_email:
        # Clear any existing session when a sign-in attempt fails.
        accounts.delete_session(db, request.session.get("sid"))
        db.commit()
        request.session.clear()
        return _account_page(
            request,
            email_value=email.strip(),
            error="Incorrect email or password.",
            status_code=401,
        )
    accounts.delete_session(db, request.session.get("sid"))
    raw_sid, session = accounts.create_session(db, member.id)
    db.commit()
    request.session.clear()
    request.session.update(sid=raw_sid, csrf=session.csrf_token)
    log_member_activity(LOGIN_SUCCEEDED, member.login_email)
    return RedirectResponse("/home", status_code=303)


@router.get("/account")
def account_page(request: Request, account: Principal = Depends(current_member)):
    return _account_page(request, login_email=account.login_email)


@router.post("/account")
@limiter.limit("15/minute")
def update_password(
    request: Request,
    tasks: BackgroundTasks,
    current_password: str = Form(default="", max_length=256),
    new_password: str = Form(default="", max_length=256),
    db: Session = Depends(get_db),
    account: Principal = Depends(current_member),
):
    try:
        updated = accounts.change_password(
            db, account.id, current_password, new_password
        )
    except accounts.AccountError as exc:
        return _account_page(
            request,
            login_email=account.login_email,
            error=str(exc),
            status_code=422,
        )
    if not updated:
        return _account_page(
            request,
            login_email=account.login_email,
            error="Incorrect current password.",
            status_code=401,
        )
    db.commit()
    request.session.clear()
    tasks.add_task(reset_email.notify_password_change, account.login_email)
    return RedirectResponse("/login?notice=password_updated", status_code=303)


@router.get("/forgot-password")
def forgot_password_page(request: Request, email: str = ""):
    return templates.TemplateResponse(
        request=request,
        name="forgot_password.html",
        context={
            "email_value": email.strip(),
            "mail_enabled": reset_email.mail_available(),
            "sent": False,
            "error": "",
        },
    )


@router.post("/password-reset")
@limiter.limit("10/minute")
def password_reset(
    request: Request,
    tasks: BackgroundTasks,
    email: str = Form(default="", max_length=254),
):
    address = normalize_email(email)
    if not reset_email.mail_available():
        return templates.TemplateResponse(
            request=request,
            name="forgot_password.html",
            context={
                "email_value": email.strip(),
                "mail_enabled": False,
                "sent": False,
                "error": "Email is unavailable. Please contact a club officer.",
            },
            status_code=503,
        )
    if address:
        if not limiter.limiter.hit(RateLimitItemPerHour(3), "password-reset", address):
            return templates.TemplateResponse(
                request=request,
                name="forgot_password.html",
                context={
                    "email_value": email.strip(),
                    "mail_enabled": True,
                    "sent": False,
                    "error": "Too many requests. Please wait and try again later.",
                },
                status_code=429,
            )
        tasks.add_task(reset_email.deliver_reset, address)
    return templates.TemplateResponse(
        request=request,
        name="forgot_password.html",
        context={
            "email_value": email.strip(),
            "mail_enabled": True,
            "sent": True,
            "error": "",
        },
        status_code=202,
    )


@router.get("/set-password")
def set_password_page(
    request: Request,
    token: str = Query(default="", max_length=128),
    db: Session = Depends(get_db),
):
    loaded = accounts.lookup_auth_token(db, token)
    if loaded is None:
        return templates.TemplateResponse(
            request=request,
            name="set_password.html",
            context={"valid": False, "error": ""},
            status_code=400,
        )
    token_row, member = loaded
    return templates.TemplateResponse(
        request=request,
        name="set_password.html",
        context={
            "valid": True,
            "token": token,
            "login_email": member.login_email,
            "purpose": token_row.purpose,
            "error": "",
        },
    )


@router.post("/set-password")
@limiter.limit("15/minute")
def set_password_submit(
    request: Request,
    tasks: BackgroundTasks,
    token: str = Form(default="", max_length=128),
    password: str = Form(default="", max_length=256),
    confirm_password: str = Form(default="", max_length=256),
    db: Session = Depends(get_db),
):
    loaded = accounts.lookup_auth_token(db, token)
    if loaded is None:
        return templates.TemplateResponse(
            request=request,
            name="set_password.html",
            context={"valid": False, "error": ""},
            status_code=400,
        )
    token_row, pending_user = loaded
    if password != confirm_password:
        return templates.TemplateResponse(
            request=request,
            name="set_password.html",
            context={
                "valid": True,
                "token": token,
                "login_email": pending_user.login_email,
                "purpose": token_row.purpose,
                "error": "Passwords do not match.",
            },
            status_code=422,
        )
    try:
        member = accounts.consume_auth_token_and_set_password(db, token, password)
    except accounts.AccountError as exc:
        return templates.TemplateResponse(
            request=request,
            name="set_password.html",
            context={
                "valid": True,
                "token": token,
                "login_email": pending_user.login_email,
                "purpose": token_row.purpose,
                "error": str(exc),
            },
            status_code=422,
        )
    if member is None or not member.login_email:
        return templates.TemplateResponse(
            request=request,
            name="set_password.html",
            context={"valid": False, "error": ""},
            status_code=400,
        )
    accounts.delete_session(db, request.session.get("sid"))
    request.session.clear()
    if token_row.purpose == "reset":
        address = member.login_email
        db.commit()
        tasks.add_task(reset_email.notify_password_change, address)
        return RedirectResponse("/login?notice=password_updated", status_code=303)
    raw_sid, session = accounts.create_session(db, member.id)
    db.commit()
    request.session.update(sid=raw_sid, csrf=session.csrf_token)
    log_member_activity(LOGIN_SUCCEEDED, member.login_email)
    return RedirectResponse("/home", status_code=303)


@router.post("/logout")
def logout(request: Request, db: Session = Depends(get_db)):
    sid = request.session.get("sid")
    if isinstance(sid, str):
        accounts.delete_session(db, sid)
        db.commit()
    request.session.clear()
    return RedirectResponse("/login", status_code=303)
