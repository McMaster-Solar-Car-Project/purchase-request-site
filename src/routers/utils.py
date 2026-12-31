"""Common session, form and authentication checks."""

import secrets
from typing import NamedTuple

from fastapi import Depends, HTTPException, Request
from fastapi.templating import Jinja2Templates
from slowapi import Limiter
from slowapi.util import get_remote_address
from sqlalchemy.orm import Session

from src.core.assets import STATIC_ASSET_PREFIX
from src.db.schema import get_db
from src.services import accounts


def template_context(request: Request) -> dict[str, object]:
    token = request.session.setdefault("csrf", secrets.token_urlsafe(32))
    return {
        "static_asset_prefix": STATIC_ASSET_PREFIX,
        "csrf_token": token,
        "is_admin": getattr(request.state, "is_admin", False),
    }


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
    async with request.form(max_files=2, max_fields=20) as form:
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
    role: str
    session_version: int

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


def current_member(request: Request, db: Session = Depends(get_db)) -> Principal:
    sid = request.session.get("sid")
    csrf = request.session.get("csrf")
    if isinstance(sid, str) and isinstance(csrf, str):
        loaded = accounts.load_session(db, sid, csrf)
        if loaded is not None:
            member, _session = loaded
            assert member.login_email is not None
            principal = Principal(
                member.id, member.login_email, member.role, member.session_version
            )
            request.state.is_admin = principal.is_admin
            return principal
    request.session.clear()
    raise AuthRedirect()


def require_admin(account: Principal = Depends(current_member)) -> Principal:
    if not account.is_admin:
        raise HTTPException(403, "Admin access required.")
    return account
