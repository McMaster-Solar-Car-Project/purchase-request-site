"""Firebase authenticates. Only club administrators grant access to a purchase ID."""

import time
from contextlib import contextmanager
from functools import cache
from typing import NamedTuple

import firebase_admin
import requests
from fastapi import HTTPException, Request
from firebase_admin import auth, credentials, exceptions
from google.auth.exceptions import GoogleAuthError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, defer

from src.core.settings import get_settings
from src.db.models import User


class Identity(NamedTuple):
    subject: str
    auth_time: int
    email: str
    approval: object


@cache
def firebase_app():
    settings = get_settings()
    settings.require_firebase()
    credential = None
    if settings.is_production:
        try:
            credential = credentials.Certificate(settings.google_service_account_info)
        except (ValueError, TypeError, KeyError, AttributeError):
            raise ValueError(
                "Check Firebase Admin credentials and project ID"
            ) from None
    return firebase_admin.initialize_app(
        credential,
        {"projectId": settings.firebase_project_id, "httpTimeout": 5},
        name="purchase",
    )


@cache
def firebase():
    return auth.Client(firebase_app())


@contextmanager
def provider():
    try:
        yield firebase()
    except (auth.InvalidIdTokenError, auth.UserDisabledError, auth.UserNotFoundError):
        raise HTTPException(401) from None
    except (exceptions.FirebaseError, GoogleAuthError, requests.RequestException):
        raise HTTPException(503) from None


def member_approval(user: auth.UserRecord) -> int | str | None:
    approval = (user.custom_claims or {}).get("purchase_member")
    if type(approval) is int and 0 < approval <= 2**31 - 1:
        return approval if user.uid == f"purchase:{approval}" else None
    if approval == "new" and not user.uid.startswith("purchase:"):
        return "new"
    return None


def active_identity(uid: str, auth_time: int) -> Identity:
    # Read the current grant, not a potentially stale copy from an ID token.
    with provider() as api:
        user = api.get_user(uid)
    if (
        user.uid != uid
        or user.disabled
        or not user.email_verified
        or not user.email
        or len(user.email) > 255
        or user.tokens_valid_after_timestamp > auth_time * 1000
    ):
        raise HTTPException(401)
    approval = member_approval(user)
    if approval is None:
        raise HTTPException(403)
    return Identity(uid, auth_time, user.email, approval)


def authenticate(request: Request) -> Identity:
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer ") or not header[7:]:
        raise HTTPException(401)
    with provider() as api:
        claims = api.verify_id_token(header[7:])
    uid, signed_in = claims.get("sub"), claims.get("auth_time")
    now = int(time.time())
    if (
        not isinstance(uid, str)
        or not uid
        or type(signed_in) is not int
        or not now - 300 <= signed_in <= now
        or claims.get("email_verified") is not True
        or claims.get("firebase", {}).get("sign_in_provider") != "password"
        or claims.get("firebase", {}).get("tenant")
    ):
        raise HTTPException(401)
    current = active_identity(uid, signed_in)
    if claims.get("email") != current.email:
        raise HTTPException(401)
    return current


def authorize(db: Session, identity: Identity) -> tuple[int, int]:
    """Bind once. A contact address can never select or move a claim."""
    approval = identity.approval
    existing = type(approval) is int and 0 < approval <= 2**31 - 1
    if not existing and approval != "new":
        raise HTTPException(403)
    members = (
        select(User)
        .options(defer(User.signature_data), defer(User.void_cheque))
        .with_for_update()
    )
    user = db.scalar(members.where(User.firebase_uid == identity.subject))
    if user:
        if not user.enabled or (existing and approval != user.id):
            raise HTTPException(403)
    elif existing:
        user = db.scalar(members.where(User.id == approval))
        if user is None or user.firebase_uid is not None:
            raise HTTPException(403)
        user.enabled = True
        user.firebase_uid = identity.subject
    else:
        user = User(
            name="",
            email="",
            personal_email="",
            address="",
            team="",
            enabled=True,
            firebase_uid=identity.subject,
        )
        db.add(user)
    user.login_email = identity.email
    try:
        db.flush()
        result = user.id, user.session_version
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409) from None
    return result
