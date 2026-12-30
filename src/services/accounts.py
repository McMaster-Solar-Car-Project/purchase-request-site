"""Firebase authenticates. Only club administrators grant access to a purchase ID."""

import time
from contextlib import contextmanager
from functools import cache
from typing import NamedTuple

import firebase_admin
import httplib2
import requests
from fastapi import HTTPException, Request
from firebase_admin import auth, credentials, exceptions
from google.auth.exceptions import GoogleAuthError
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.errors import Error as GoogleApiError
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, defer

from src.core.identity import normalize_email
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


def admin_only_signup() -> bool:
    """Firebase user records don't identify who created the account."""
    settings = get_settings()
    if settings.is_testing:
        settings.require_firebase()
        return True  # Isolated demo project and local Auth emulator only.
    try:
        http = AuthorizedHttp(
            firebase_app().credential.get_credential(), http=httplib2.Http(timeout=5)
        )
        with build("identitytoolkit", "v2", http=http, static_discovery=True) as api:
            config = (
                api.projects()
                .getConfig(
                    name=f"projects/{settings.firebase_project_id}/config",
                    fields="client/permissions/disabledUserSignup",
                )
                .execute(num_retries=0)
            )
        return config["client"]["permissions"]["disabledUserSignup"] is True
    except (
        GoogleApiError,
        GoogleAuthError,
        httplib2.HttpLib2Error,
        OSError,
        KeyError,
        TypeError,
        ValueError,
    ):
        raise HTTPException(503) from None


def member_approval(
    user: auth.UserRecord, *, linked_only: bool = False
) -> int | str | None:
    claims = user.custom_claims or {}
    approval = claims.get("purchase_member")
    if type(approval) is int and 0 < approval <= 2**31 - 1:
        return approval if user.uid == f"purchase:{approval}" else None
    if approval == "new" and not user.uid.startswith("purchase:"):
        return "new"
    # Never treat an incomplete import, interrupted invitation or invalid
    # grant as a new Console member. A session can only reuse its bound UID.
    if (
        not claims
        and not user.uid.startswith(("purchase:", "invite:"))
        and normalize_email(user.email or "")
        and [p.provider_id for p in user.provider_data] == ["password"]
        and (linked_only or admin_only_signup())
    ):
        return "new"
    return None


def active_identity(uid: str, auth_time: int, *, linked_only: bool = False) -> Identity:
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
    approval = member_approval(user, linked_only=linked_only)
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


def login_in_use(db: Session, uid: str, email: str) -> bool:
    """A recreated login needs review. Never inherit a profile by email."""
    return (
        db.scalar(
            select(User.id).where(
                func.lower(User.login_email) == email.lower(),
                User.firebase_uid.is_distinct_from(uid),
            )
        )
        is not None
    )


def _bind_member(db: Session, identity: Identity) -> User:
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
    linked = members.where(User.firebase_uid == identity.subject)
    user = db.scalar(linked)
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
        if login_in_use(db, identity.subject, identity.email):
            raise HTTPException(403)
        # Two devices can complete the first login at the same time.
        db.execute(
            insert(User)
            .values(
                name="",
                email="",
                personal_email="",
                address="",
                team="",
                enabled=True,
                firebase_uid=identity.subject,
                login_email=identity.email,
            )
            .on_conflict_do_nothing(index_elements=[User.firebase_uid])
        )
        user = db.scalar(linked)
        if user is None or not user.enabled or user.login_email != identity.email:
            raise HTTPException(403)
    user.login_email = identity.email
    return user


def authorize(db: Session, identity: Identity) -> tuple[int, int]:
    try:
        user = _bind_member(db, identity)
        db.flush()
        result = user.id, user.session_version
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409) from None
    return result
