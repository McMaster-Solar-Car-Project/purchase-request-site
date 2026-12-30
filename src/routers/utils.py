"""Common session, form and authentication checks."""

import secrets
from typing import NamedTuple

from fastapi import Depends, HTTPException, Request
from fastapi.templating import Jinja2Templates
from slowapi import Limiter
from slowapi.util import get_remote_address
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.core.assets import STATIC_ASSET_PREFIX
from src.core.settings import MAX_FORMS, MAX_ITEMS_PER_FORM, get_settings
from src.db.schema import User, get_db
from src.services import accounts


def template_context(request: Request) -> dict[str, str]:
    token = request.session.setdefault("csrf", secrets.token_urlsafe(32))
    return {"static_asset_prefix": STATIC_ASSET_PREFIX, "csrf_token": token}


templates = Jinja2Templates(
    directory="src/templates", context_processors=[template_context]
)
limiter = Limiter(key_func=get_remote_address)


async def require_csrf(request: Request):
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        yield
        return
    expected = request.session.get("csrf")
    if not expected:
        raise HTTPException(403)
    if request.url.path.startswith("/api/drafts"):
        tokens = request.headers.getlist("x-csrf-token")
        if len(tokens) != 1 or not secrets.compare_digest(
            tokens[0].encode(), expected.encode()
        ):
            raise HTTPException(403)
        yield
        return
    # Parse multipart only once. Allow the draft ID, owner and CSRF field even
    # when every item, invoice and proof-of-payment slot is filled.
    batch = get_settings().is_testing and request.url.path == "/submit-all-requests"
    async with request.form(
        max_files=MAX_FORMS * 2 if batch else 2,
        max_fields=MAX_FORMS * (MAX_ITEMS_PER_FORM * 5 + 10) + 3 if batch else 20,
    ) as form:
        values = form.getlist("csrf_token")
        if (
            len(values) != 1
            or not isinstance(values[0], str)
            or not secrets.compare_digest(values[0].encode(), expected.encode())
        ):
            raise HTTPException(403)
        yield


class AuthRedirect(Exception):  # noqa: N818
    def __init__(self, location: str = "/login") -> None:
        super().__init__(f"Redirecting to {location}")
        self.location = location


class Principal(NamedTuple):
    id: int
    login_email: str
    session_version: int


def current_member(request: Request, db: Session = Depends(get_db)) -> Principal:
    user_id = request.session.get("user_id")
    version = request.session.get("version")
    uid = request.session.get("uid")
    signed_in = request.session.get("auth_time")
    if (
        type(user_id) is int
        and type(version) is int
        and isinstance(uid, str)
        and type(signed_in) is int
    ):
        try:
            identity = accounts.active_identity(uid, signed_in, linked_only=True)
        except HTTPException as exc:
            if exc.status_code == 503:
                raise
        else:
            row = db.execute(
                select(User.id, User.login_email, User.session_version).where(
                    User.id == user_id,
                    User.enabled,
                    User.session_version == version,
                    User.firebase_uid == uid,
                    User.login_email == identity.email,
                )
            ).one_or_none()
            if row and row.login_email and identity.approval in ("new", row.id):
                return Principal(row.id, row.login_email, row.session_version)
    request.session.clear()
    raise AuthRedirect()
