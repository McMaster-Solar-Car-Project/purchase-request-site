"""Officer admin dashboard for managing club members and stuck deliveries."""

import re
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Form, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session, defer

from src.core.business_time import business_time, stored_utc
from src.core.identity import normalize_email
from src.db.models import AuthToken, DeliveryStep, Reimbursement, User, UserSession
from src.db.schema import get_db
from src.delivery_admin import operate
from src.models.drafts import money
from src.routers.utils import Principal, require_admin, templates
from src.services import accounts, reset_email

router = APIRouter(prefix="/admin", tags=["admin"])
Admin = Annotated[Principal, Depends(require_admin)]
Database = Annotated[Session, Depends(get_db)]


def _set_flash(
    request: Request,
    *,
    kind: Literal["success", "error"] = "success",
    message: str,
) -> None:
    request.session["admin_flash"] = {"kind": kind, "message": message}


@router.get("")
def admin_root(_admin: Admin):
    return RedirectResponse("/admin/members", status_code=303)


@router.get("/members")
def members_page(
    request: Request,
    db: Database,
    admin: Admin,
    q: str = Query(default="", max_length=120),
):
    query = (
        select(User, AuthToken.sent_at, AuthToken.expires_at)
        .outerjoin(AuthToken, AuthToken.user_id == User.id)
        .options(defer(User.signature_data), defer(User.void_cheque))
        .order_by(
            User.enabled.desc(),
            case((User.role == "admin", 0), else_=1),
            User.id.desc(),
        )
    )
    term = q.strip().lower()
    if term:
        like = f"%{term}%"
        query = query.where(
            or_(
                func.lower(User.name).like(like),
                func.lower(User.login_email).like(like),
                func.lower(User.email).like(like),
                func.lower(User.team).like(like),
            )
        )
    users = db.execute(query).all()

    # Summary counts across the full directory.
    all_rows = db.execute(select(User.enabled, User.password_hash.is_not(None))).all()
    counts = {
        "total": len(all_rows),
        "active": sum(1 for en, has_pw in all_rows if en and has_pw),
        "invited": sum(1 for en, has_pw in all_rows if en and not has_pw),
        "disabled": sum(1 for en, _ in all_rows if not en),
    }
    now = datetime.now(UTC)
    members = [
        {
            "id": u.id,
            "name": u.name,
            "login_email": u.login_email,
            "email": u.email,
            "team": u.team,
            "role": u.role,
            "enabled": u.enabled,
            "has_password": bool(u.password_hash),
            "status": (
                "disabled"
                if not u.enabled
                else "active"
                if u.password_hash
                else "invited"
            ),
            "is_self": u.id == admin.id,
            "pending_email": expires_at is not None,
            "expired": expires_at is not None and stored_utc(expires_at) <= now,
            "sent_at": business_time(stored_utc(sent_at)).strftime("%b %d, %H:%M")
            if sent_at
            else None,
        }
        for u, sent_at, expires_at in users
    ]
    # Skipped addresses can easily overflow the signed cookie. Display them
    # once, only in the submitting officer's session, after the redirect.
    skipped = []
    if request.session.pop("has_skipped_invites", False):
        session = db.get_one(UserSession, accounts.hash_token(request.session["sid"]))
        skipped = session.skipped_invites or []
        session.skipped_invites = None
        db.commit()
    flash = request.session.pop("admin_flash", None)
    return templates.TemplateResponse(
        request=request,
        name="admin_members.html",
        context={
            "members": members,
            "skipped": skipped,
            "counts": counts,
            "query": q.strip(),
            "flash": flash,
            "mail_enabled": reset_email.mail_available(),
        },
    )


@router.post("/members/invite")
def invite_members(
    request: Request,
    db: Database,
    _admin: Admin,
    tasks: BackgroundTasks,
    emails: str = Form(default="", max_length=13000),
):
    if not reset_email.mail_available():
        _set_flash(
            request, kind="error", message="Email unavailable. No accounts created."
        )
        return RedirectResponse("/admin/members", status_code=303)
    raw_entries = [
        entry.strip() for entry in re.split(r"[\r\n,;]+", emails) if entry.strip()
    ]
    if not raw_entries:
        _set_flash(
            request,
            kind="error",
            message="Enter at least one email address to invite.",
        )
        return RedirectResponse("/admin/members", status_code=303)
    if len(raw_entries) > 50:
        _set_flash(
            request,
            kind="error",
            message="Invite at most 50 members at a time.",
        )
        return RedirectResponse("/admin/members", status_code=303)

    created: list[tuple[str, str]] = []
    skipped: list[list[str]] = []
    seen: set[str] = set()
    for entry in raw_entries:
        address = normalize_email(entry)
        if not address:
            skipped.append([entry, "Invalid email address."])
            continue
        if address in seen:
            skipped.append([entry, "Repeated in this list."])
            continue
        seen.add(address)
        try:
            with db.begin_nested():
                user, token = accounts.invite_member(db, address)
        except accounts.AccountError as exc:
            skipped.append([entry, str(exc)])
            continue
        assert user.login_email is not None
        created.append((user.login_email, token))
    if skipped:
        session = db.get_one(UserSession, accounts.hash_token(request.session["sid"]))
        session.skipped_invites = skipped
        request.session["has_skipped_invites"] = True
    db.commit()
    if created:
        tasks.add_task(reset_email.send_password_links, created, "invite")

    message = (
        f"Queued {len(created)} invitation emails."
        if len(created) != 1
        else "Queued 1 invitation email."
    )
    _set_flash(request, kind="success" if created else "error", message=message)
    return RedirectResponse("/admin/members", status_code=303)


@router.post("/members/{user_id}/reset-link")
def member_reset_link(
    request: Request,
    user_id: int,
    db: Database,
    _admin: Admin,
    tasks: BackgroundTasks,
):
    if not reset_email.mail_available():
        _set_flash(request, kind="error", message="Email unavailable. Try again later.")
        return RedirectResponse("/admin/members", status_code=303)
    try:
        user, token = accounts.create_member_reset_token(db, user_id)
        assert user.login_email is not None
        address, purpose = user.login_email, accounts.link_purpose(user)
        db.commit()
    except accounts.AccountError as exc:
        db.rollback()
        _set_flash(request, kind="error", message=str(exc))
        return RedirectResponse("/admin/members", status_code=303)
    tasks.add_task(reset_email.send_password_link, address, token, purpose)
    _set_flash(request, message=f"Queued a password email for {address}.")
    return RedirectResponse("/admin/members", status_code=303)


@router.post("/members/{user_id}/toggle-enabled")
def toggle_enabled(
    request: Request,
    user_id: int,
    db: Database,
    _admin: Admin,
    tasks: BackgroundTasks,
    enabled: bool = Form(...),
):
    try:
        user = accounts.set_member_enabled(db, user_id, enabled)
        send_invite = enabled and not user.password_hash
        if send_invite:
            if not reset_email.mail_available():
                raise accounts.AccountError(
                    "Email unavailable. Account remains disabled."
                )
            assert user.login_email is not None
            token = accounts.create_auth_token(db, user.id, "invite")
            tasks.add_task(
                reset_email.send_password_link, user.login_email, token, "invite"
            )
        label = user.login_email or user.name or f"Account {user.id}"
        db.commit()
    except accounts.AccountError as exc:
        db.rollback()
        _set_flash(request, kind="error", message=str(exc))
        return RedirectResponse("/admin/members", status_code=303)
    action = "Enabled" if enabled else "Disabled and signed out"
    if send_invite:
        action = "Enabled and queued an invitation for"
    _set_flash(request, kind="success", message=f"{action} {label}.")
    return RedirectResponse("/admin/members", status_code=303)


@router.post("/members/{user_id}/role")
def toggle_role(
    request: Request,
    user_id: int,
    db: Database,
    _admin: Admin,
    role: Literal["member", "admin"] = Form(...),
):
    try:
        user = accounts.set_member_role(db, user_id, role)
        db.commit()
    except accounts.AccountError as exc:
        db.rollback()
        _set_flash(request, kind="error", message=str(exc))
        return RedirectResponse("/admin/members", status_code=303)
    label = user.login_email or user.name or f"Account {user.id}"
    _set_flash(request, kind="success", message=f"Updated {label} to {role}.")
    return RedirectResponse("/admin/members", status_code=303)


@router.get("/deliveries")
def deliveries_page(request: Request, db: Database, _admin: Admin):
    priority = case(
        (Reimbursement.status == "needs_review", 0),
        (Reimbursement.status == "delivering", 1),
        (Reimbursement.status == "received", 2),
        else_=3,
    )
    batches = list(
        db.scalars(
            select(Reimbursement)
            .order_by(priority, Reimbursement.accepted_at.desc())
            .limit(50)
        )
    )
    refs = [b.reference for b in batches]
    steps_by_ref: dict[str, list[DeliveryStep]] = {ref: [] for ref in refs}
    if refs:
        for step in db.scalars(
            select(DeliveryStep).where(DeliveryStep.reference.in_(refs))
        ):
            steps_by_ref[step.reference].append(step)

    records = []
    for batch in batches:
        steps = steps_by_ref.get(batch.reference, [])
        unresolved = [s.name for s in steps if not s.external_id]
        records.append(
            {
                "reference": batch.reference,
                "date": business_time(stored_utc(batch.accepted_at)).strftime(
                    "%b %d, %Y %H:%M"
                ),
                "claimant": batch.profile.get("name") or f"User #{batch.user_id}",
                "total": money(batch.total_cad),
                "status": batch.status,
                "attempts": batch.attempts,
                "last_error": batch.last_error or "",
                "unresolved": unresolved,
                "can_resume": batch.status == "needs_review" and not unresolved,
            }
        )
    flash = request.session.pop("admin_flash", None)
    return templates.TemplateResponse(
        request=request,
        name="admin_deliveries.html",
        context={"records": records, "flash": flash},
    )


@router.post("/deliveries/{reference}/resume")
def resume_delivery(
    request: Request,
    reference: UUID,
    admin: Admin,
    reason: str = Form(default="Resumed from admin dashboard", max_length=200),
):
    clean_reason = reason.strip() or "Resumed from admin dashboard"
    result = operate(str(reference), "resume", admin.login_email, clean_reason)
    if "refused" in result:
        _set_flash(
            request,
            kind="error",
            message=f"Could not resume {reference}: {result['refused']}.",
        )
    else:
        _set_flash(
            request,
            kind="success",
            message=f"Re-queued {reference} for Finance delivery.",
        )
    return RedirectResponse("/admin/deliveries", status_code=303)
