"""Password sign-in, returning-member enrollment and self-service recovery."""

import secrets
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from src.core.identity import hasher, normalize_email, verify_password
from src.core.logging_utils import LOGIN_SUCCEEDED, log_user_activity
from src.db.schema import User, get_db
from src.routers.utils import (
    Principal,
    current_member,
    limiter,
    session_account,
    templates,
)
from src.services import account_mail, accounts

router = APIRouter(tags=["authentication"])
DUMMY_HASH = hasher.hash(secrets.token_urlsafe(32))
Purpose = Literal["invite", "reset", "email", "enroll"]
FORGOT_MESSAGE = "If that address is verified for an active account, a reset link will arrive shortly. Check your spam folder too."


def page(
    request: Request,
    screen: str,
    *,
    error: str = "",
    message: str = "",
    address: str = "",
):
    return templates.TemplateResponse(
        request=request,
        name="account.html",
        context={
            "screen": screen,
            "error_message": error,
            "message": message,
            "address": address,
        },
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@router.get("/login")
def login_page(request: Request, error: str = "", updated: bool = False):
    return page(
        request,
        "login",
        error="Too many attempts. Try again in a minute."
        if error == "ratelimit"
        else "",
        message="Your account is updated. Sign in again." if updated else "",
    )


@router.post("/login")
@limiter.limit("5/minute")
def login(
    request: Request,
    email: str = Form(""),
    password: str = Form(""),
    db: Session = Depends(get_db),
):
    address = normalize_email(email)
    user = (
        db.scalar(accounts.ACCOUNT.where(User.login_email == address, User.enabled))
        if address
        else None
    )
    valid = verify_password(user.password_hash if user else DUMMY_HASH, password)
    if not (user and valid and user.login_email):
        return page(request, "login", error="Invalid email or password", address=email)
    request.session.clear()
    request.session.update(
        user_id=user.id, version=user.session_version, csrf=secrets.token_urlsafe(32)
    )
    log_user_activity(LOGIN_SUCCEEDED, user.login_email)
    return RedirectResponse(
        "/home" if user.email_verified else "/enroll", status_code=303
    )


@router.post("/logout")
def logout(
    request: Request,
    account: Principal = Depends(session_account),
    db: Session = Depends(get_db),
):
    user = accounts.locked_user(db, account.id)
    if user.session_version == account.session_version:
        user.session_version += 1
        db.commit()
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@router.get("/forgot-password")
def forgot_page(request: Request):
    return page(request, "forgot")


@router.post("/forgot-password")
@limiter.limit("5/minute")
def forgot_password(
    request: Request,
    tasks: BackgroundTasks,
    email: str = Form(""),
    db: Session = Depends(get_db),
):
    result = accounts.request_reset(db, email)
    if result:
        address, token = result
        tasks.add_task(account_mail.send_link, address, "reset", token)
    return page(request, "sent", message=FORGOT_MESSAGE)


@router.get("/account")
def account_page(request: Request, account: Principal = Depends(current_member)):
    return page(request, "account", address=account.login_email)


@router.get("/enroll")
def enroll_page(request: Request, account: Principal = Depends(session_account)):
    if account.email_verified:
        return RedirectResponse("/account", status_code=303)
    return page(request, "setup")


@router.post("/account/email")
@limiter.limit("5/minute")
def change_email(
    request: Request,
    email: str = Form(""),
    current_password: str = Form(""),
    account: Principal = Depends(session_account),
    db: Session = Depends(get_db),
):
    try:
        user = accounts.reauthenticate(
            db, account.id, account.session_version, current_password
        )
        sent = accounts.request_address(db, user, email)
    except ValueError as exc:
        return page(
            request,
            "account" if account.email_verified else "setup",
            address=account.login_email,
            error=str(exc),
        )
    if not sent:
        return page(
            request,
            "account" if account.email_verified else "setup",
            address=account.login_email,
            error="We couldn't send the link. Try again later.",
        )
    return page(
        request,
        "sent",
        message="Check the new address for a verification link. It expires in 20 minutes.",
    )


@router.post("/account/password")
@limiter.limit("5/minute")
def change_password(
    request: Request,
    current_password: str = Form(""),
    password: str = Form(""),
    confirmation: str = Form(""),
    account: Principal = Depends(current_member),
    db: Session = Depends(get_db),
):
    try:
        user = accounts.reauthenticate(
            db, account.id, account.session_version, current_password
        )
        accounts.change_password(db, user, password, confirmation)
    except ValueError as exc:
        return page(request, "account", address=account.login_email, error=str(exc))
    request.session.clear()
    return RedirectResponse("/login?updated=true", status_code=303)


@router.get("/confirm/{purpose}")
def open_link(request: Request, purpose: Purpose):
    return page(request, purpose)


@router.post("/confirm/{purpose}")
@limiter.limit("10/minute")
def confirm(
    request: Request,
    purpose: Purpose,
    token: str = Form(""),
    password: str = Form(""),
    confirmation: str = Form(""),
    db: Session = Depends(get_db),
):
    try:
        accounts.consume_link(db, purpose, token, password, confirmation)
    except ValueError as exc:
        return page(request, "retry", error=str(exc))
    request.session.clear()
    return RedirectResponse("/login?updated=true", status_code=303)
