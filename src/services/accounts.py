"""Only Clerk authenticates. A club administrator authorizes each owner binding."""

import time
from contextlib import contextmanager
from functools import cache
from typing import NamedTuple

import httpx
from clerk_backend_api import Clerk
from clerk_backend_api.models import ClerkBaseError
from clerk_backend_api.security import (
    AuthenticateRequestOptions,
    TokenVerificationErrorReason,
)
from fastapi import HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, defer

from src.core.settings import get_settings
from src.db.models import User


class Identity(NamedTuple):
    subject: str
    session_id: str
    email: str
    approval: object


@cache
def clerk() -> Clerk:
    settings = get_settings()
    settings.require_clerk()
    return Clerk(
        bearer_auth=settings.clerk_secret_key.get_secret_value(),
        timeout_ms=5000,
        retry_config=None,
    )


@contextmanager
def provider():
    # Never put SDK response bodies, tokens or request headers into logs.
    try:
        yield clerk()
    except ClerkBaseError as exc:
        if exc.status_code == 404:
            raise HTTPException(401) from None
        raise HTTPException(503) from None
    except httpx.HTTPError:
        raise HTTPException(503) from None


def active_subject(session_id: str) -> str | None:
    """Check for bans, revocation and expiry before opening a DB transaction."""
    try:
        with provider() as api:
            session = api.sessions.get(session_id=session_id)
    except HTTPException as exc:
        if exc.status_code == 401:
            return None
        raise
    if (
        session.id != session_id
        or session.status != "active"
        or session.actor
        or session.tasks
        or min(session.expire_at, session.abandon_at) <= time.time() * 1000
    ):
        return None
    return session.user_id


def authenticate(request: Request) -> Identity:
    settings = get_settings()
    if not request.headers.get("Authorization", "").startswith("Bearer "):
        raise HTTPException(401)
    with provider() as api:
        state = api.authenticate_request(
            request,
            AuthenticateRequestOptions(
                accepts_token=["session_token"],
                authorized_parties=[settings.public_origin],
            ),
        )
        if state.reason == TokenVerificationErrorReason.JWK_FAILED_TO_LOAD:
            raise HTTPException(503)
        claims = state.payload or {}
        sid, subject = claims.get("sid"), claims.get("sub")
        if (
            not state.is_authenticated
            or claims.get("iss") != settings.clerk_issuer
            or claims.get("azp") != settings.public_origin
            or claims.get("act")
            or not isinstance(sid, str)
            or not sid.startswith("sess_")
            or not isinstance(subject, str)
            or not subject.startswith("user_")
            or active_subject(sid) != subject
        ):
            raise HTTPException(401)
        user = api.users.get(user_id=subject)
    if user.id != subject or user.banned or user.locked:
        raise HTTPException(401)
    # Only a club admin may bind an existing member. The invitation API
    # copies backend-written, client-readable metadata onto a new Clerk user.
    approval = (user.private_metadata or {}).get("purchase_member")
    if approval is None and user.public_metadata.get("purchase_member") == "new":
        approval = "new"
    # Imported identities carry the original ID twice. A later edit to one
    # field must not redirect the first login to a different member.
    if (
        user.external_id
        and user.external_id.startswith("purchase:")
        and user.external_id != f"purchase:{approval}"
    ):
        raise HTTPException(403)
    for address in user.email_addresses:
        if (
            address.id == user.primary_email_address_id
            and address.verification
            and address.verification.status == "verified"
            and 0 < len(address.email_address) <= 255
        ):
            return Identity(subject, sid, address.email_address, approval)
    raise HTTPException(401)


def authorize(db: Session, identity: Identity) -> tuple[int, int]:
    """Bind once. Neither a recycled email nor a later metadata edit can move claims."""
    approval = identity.approval
    existing = type(approval) is int and 0 < approval <= 2**31 - 1
    if not existing and approval != "new":
        raise HTTPException(403)
    members = (
        select(User)
        .options(defer(User.signature_data), defer(User.void_cheque))
        .with_for_update()
    )
    user = db.scalar(members.where(User.clerk_user_id == identity.subject))
    if user:
        if not user.enabled or (existing and approval != user.id):
            raise HTTPException(403)
    elif existing:
        user = db.scalar(members.where(User.id == approval))
        if user is None or user.clerk_user_id is not None:
            raise HTTPException(403)
        user.enabled = True
        user.clerk_user_id = identity.subject
    else:
        user = User(
            name="",
            email="",
            personal_email="",
            address="",
            team="",
            enabled=True,
            clerk_user_id=identity.subject,
        )
        db.add(user)
    user.login_email = identity.email
    try:
        db.flush()
        result = user.id, user.session_version
        db.commit()
    except IntegrityError:
        # Concurrent first sign-ins cannot create a second binding.
        db.rollback()
        raise HTTPException(409) from None
    return result
