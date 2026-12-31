"""Local Argon2id authentication, server-side sessions and member management."""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Literal

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, defer

from src.core.business_time import stored_utc
from src.core.identity import normalize_email
from src.db.models import AuthToken, Member, MemberSession

MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128
SESSION_TTL = timedelta(days=14)
INVITE_TTL = timedelta(days=7)
RESET_TTL = timedelta(minutes=20)

# One Argon2 operation at a time on the small web host, even when several
# members follow invitations together. The delivery worker needs memory too.
_HASH_LOCK = Lock()
_HASHER = PasswordHasher(type=Type.ID)
# Used when an account is missing, disabled or has no password so timing stays flat.
_DUMMY_HASH = _HASHER.hash("timing-equalizer-not-a-real-password")


class AccountError(ValueError):
    """Domain validation error for member administration and password rules."""


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def validate_password(password: str) -> str:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AccountError(
            f"Use at least {MIN_PASSWORD_LENGTH} characters for your password."
        )
    if len(password) > MAX_PASSWORD_LENGTH:
        raise AccountError(
            f"Use at most {MAX_PASSWORD_LENGTH} characters for your password."
        )
    return password


def hash_password(password: str) -> str:
    with _HASH_LOCK:
        return _HASHER.hash(validate_password(password))


def _verify_hash(encoded: str | None, candidate: str) -> bool:
    target = encoded or _DUMMY_HASH
    try:
        with _HASH_LOCK:
            matched = _HASHER.verify(target, candidate)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False
    return bool(encoded) and matched


def authenticate_password(db: Session, email: str, password: str) -> Member | None:
    """Verify without a row lock, then serialize session creation with revocation."""
    address = normalize_email(email)
    snapshot = None
    if address and password and len(password) <= MAX_PASSWORD_LENGTH:
        snapshot = db.execute(
            select(Member.id, Member.password_hash, Member.session_version).where(
                Member.login_email == address, Member.enabled
            )
        ).one_or_none()
    encoded = snapshot.password_hash if snapshot else None
    if not _verify_hash(encoded, password or ""):
        return None
    assert snapshot is not None and encoded is not None
    replacement = (
        hash_password(password) if _HASHER.check_needs_rehash(encoded) else None
    )

    # A password reset, disable/re-enable, or email change may have committed
    # while Argon2 was running. Keep this lock through the caller's session commit.
    member = db.scalar(
        select(Member)
        .options(defer(Member.signature_data), defer(Member.void_cheque))
        .where(
            Member.id == snapshot.id,
            Member.enabled,
            Member.login_email == address,
            Member.password_hash == encoded,
            Member.session_version == snapshot.session_version,
        )
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if member is not None and replacement is not None:
        member.password_hash = replacement
        db.flush()
    return member


def create_session(
    db: Session, member_id: int, *, csrf_token: str | None = None
) -> tuple[str, MemberSession]:
    """Create a fresh DB-backed session row and return the raw cookie token."""
    raw = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    db.execute(
        delete(MemberSession).where(
            MemberSession.member_id == member_id, MemberSession.expires_at <= now
        )
    )
    session = MemberSession(
        token_hash=hash_token(raw),
        member_id=member_id,
        csrf_token=csrf_token or secrets.token_urlsafe(32),
        created_at=now,
        expires_at=now + SESSION_TTL,
    )
    db.add(session)
    db.flush()
    return raw, session


def load_session(
    db: Session, raw_token: str | None, expected_csrf: str | None
) -> tuple[Member, MemberSession] | None:
    if not raw_token or not expected_csrf:
        return None
    row = db.execute(
        select(Member, MemberSession)
        .options(defer(Member.signature_data), defer(Member.void_cheque))
        .join(MemberSession, MemberSession.member_id == Member.id)
        .where(MemberSession.token_hash == hash_token(raw_token))
    ).one_or_none()
    if row is None:
        return None
    member, session = row
    now = datetime.now(UTC)
    if (
        not member.enabled
        or not member.login_email
        or stored_utc(session.expires_at) <= now
        or not secrets.compare_digest(session.csrf_token, expected_csrf)
    ):
        return None
    return member, session


def delete_session(db: Session, raw_token: str | None) -> None:
    if not raw_token:
        return
    db.execute(
        delete(MemberSession).where(MemberSession.token_hash == hash_token(raw_token))
    )


def _locked_member(db: Session, member_id: int) -> Member:
    # Serialize credential changes, link issuance and login on the same row.
    # The request may already have loaded this member before waiting for the lock.
    member = db.scalar(
        select(Member)
        .options(defer(Member.signature_data), defer(Member.void_cheque))
        .where(Member.id == member_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if member is None:
        raise AccountError("Member not found.")
    return member


def _revoke_access(db: Session, member: Member) -> None:
    db.execute(delete(MemberSession).where(MemberSession.member_id == member.id))
    db.execute(delete(AuthToken).where(AuthToken.member_id == member.id))
    member.session_version += 1
    member.updated_at = datetime.now(UTC)


def link_purpose(member: Member) -> Literal["invite", "reset"]:
    return "reset" if member.password_hash else "invite"


def create_auth_token(
    db: Session, member_id: int, purpose: Literal["invite", "reset"]
) -> str:
    """Only the most recent link is valid, including across activation."""
    db.flush()
    member = _locked_member(db, member_id)
    if not member.enabled or not member.login_email or link_purpose(member) != purpose:
        raise AccountError("Member is not eligible for this password link.")
    db.execute(delete(AuthToken).where(AuthToken.member_id == member_id))
    raw = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    db.add(
        AuthToken(
            token_hash=hash_token(raw),
            member_id=member_id,
            purpose=purpose,
            created_at=now,
            expires_at=now + (INVITE_TTL if purpose == "invite" else RESET_TTL),
        )
    )
    db.flush()
    return raw


def lookup_auth_token(
    db: Session, raw_token: str | None
) -> tuple[AuthToken, Member] | None:
    """A preview or mail scanner must never consume the link."""
    if not raw_token or len(raw_token) > 128:
        return None
    row = db.execute(
        select(AuthToken, Member)
        .options(defer(Member.signature_data), defer(Member.void_cheque))
        .join(Member, Member.id == AuthToken.member_id)
        .where(AuthToken.token_hash == hash_token(raw_token))
    ).one_or_none()
    if row is None:
        return None
    token, member = row
    if (
        stored_utc(token.expires_at) <= datetime.now(UTC)
        or not member.enabled
        or not member.login_email
        or token.purpose != link_purpose(member)
    ):
        return None
    return token, member


def consume_auth_token_and_set_password(
    db: Session, raw_token: str, new_password: str
) -> Member | None:
    """Consume exactly once, even if another device redeemed or replaced it."""
    loaded = lookup_auth_token(db, raw_token)
    if not loaded:
        return None
    encoded = hash_password(new_password)
    member = _locked_member(db, loaded[1].id)
    if not member.enabled or not member.login_email:
        return None
    consumed = db.scalar(
        delete(AuthToken)
        .where(
            AuthToken.token_hash == hash_token(raw_token),
            AuthToken.member_id == member.id,
            AuthToken.purpose == link_purpose(member),
            AuthToken.expires_at > datetime.now(UTC),
        )
        .returning(AuthToken.member_id)
        .execution_options(synchronize_session=False)
    )
    if consumed is None:
        return None
    member.password_hash = encoded
    _revoke_access(db, member)
    db.flush()
    return member


def change_password(
    db: Session, member_id: int, current_password: str, new_password: str
) -> bool:
    validate_password(new_password)
    member = _locked_member(db, member_id)
    if not member.enabled or not _verify_hash(member.password_hash, current_password):
        return False
    member.password_hash = hash_password(new_password)
    _revoke_access(db, member)
    db.flush()
    return True


def invite_member(
    db: Session, email: str, *, name: str = "", team: str = ""
) -> tuple[Member, str]:
    """Create a new enabled member with no password yet and return their invite token."""
    address = normalize_email(email)
    if not address:
        raise AccountError("Enter a valid email address.")
    # A previous Finance contact is a reason to check the directory, never
    # proof of identity or permission to use an existing member's claims.
    existing = db.execute(
        select(Member.login_email).where(
            or_(
                Member.login_email == address,
                (
                    Member.login_email.is_(None)
                    & (func.lower(func.trim(Member.contact_email)) == address)
                ),
            )
        )
    ).first()
    if existing is not None:
        if existing.login_email is None:
            raise AccountError("Possible existing profile. Check the directory first.")
        raise AccountError("An account with that sign-in email already exists.")
    now = datetime.now(UTC)
    member = Member(
        name=name.strip()[:255],
        contact_email="",
        etransfer_email="",
        address="",
        team=team.strip()[:100],
        role="member",
        login_email=address,
        password_hash=None,
        enabled=True,
        created_at=now,
        updated_at=now,
    )
    db.add(member)
    try:
        db.flush()
    except IntegrityError as exc:
        raise AccountError(
            "An account with that sign-in email already exists."
        ) from exc
    token = create_auth_token(db, member.id, "invite")
    return member, token


def create_member_reset_token(db: Session, member_id: int) -> tuple[Member, str]:
    member = _locked_member(db, member_id)
    if not member.enabled:
        raise AccountError("Enable this member before sending a password link.")
    if (
        not member.login_email
        or normalize_email(member.login_email) != member.login_email
    ):
        raise AccountError("Have an operator verify the sign-in email first.")
    return member, create_auth_token(db, member.id, link_purpose(member))


def _guard_last_admin(db: Session, member_id: int) -> None:
    # Lock in a stable order so two officers cannot remove each other at once.
    ids = list(
        db.scalars(
            select(Member.id)
            .where(
                Member.enabled,
                Member.role == "admin",
                Member.login_email.is_not(None),
                Member.password_hash.is_not(None),
            )
            .order_by(Member.id)
            .with_for_update()
        )
    )
    if ids == [member_id]:
        raise AccountError("You cannot disable or demote the last active admin.")


def set_member_enabled(db: Session, member_id: int, enabled: bool) -> Member:
    if not enabled:
        _guard_last_admin(db, member_id)
    member = _locked_member(db, member_id)
    if enabled and (
        not member.login_email
        or normalize_email(member.login_email) != member.login_email
    ):
        raise AccountError("Have an operator verify the sign-in email first.")
    member.enabled = enabled
    member.updated_at = datetime.now(UTC)
    if not enabled:
        _revoke_access(db, member)
    db.flush()
    return member


def set_member_role(
    db: Session, member_id: int, role: Literal["member", "admin"]
) -> Member:
    if role != "admin":
        _guard_last_admin(db, member_id)
    member = _locked_member(db, member_id)
    if role == "admin" and not (
        member.enabled and member.password_hash and member.login_email
    ):
        raise AccountError("Only active members can become admins.")
    if member.role != role:
        member.role = role
        _revoke_access(db, member)
    db.flush()
    return member


def update_member_login_email(db: Session, member_id: int, email: str) -> Member:
    """Operator only, after verifying the member outside the site."""
    address = normalize_email(email)
    if not address:
        raise AccountError("Enter a valid email address.")
    _guard_last_admin(db, member_id)
    member = _locked_member(db, member_id)
    if member.login_email == address:
        raise AccountError("That is already the sign-in email.")
    if db.scalar(select(Member.id).where(Member.login_email == address)) is not None:
        raise AccountError("Another account already uses that sign-in email.")
    member.login_email = address
    member.password_hash = None
    _revoke_access(db, member)
    db.flush()
    return member
