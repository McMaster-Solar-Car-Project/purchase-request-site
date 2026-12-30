"""Serialize changes on the account row, then deliver mail after commit."""

import secrets
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, defer

from src.core.identity import new_password_hash, normalize_email, verify_password
from src.db.models import AccountLink, User
from src.services import account_mail

INVALID_LINK = "This link is invalid or has expired. Request a new one."
UNAVAILABLE = "This email address is unavailable. Use another address or ask a club officer to check the account."
RESET_TTL = timedelta(minutes=20)
INVITE_TTL = timedelta(hours=24)
ACCOUNT = select(User).options(defer(User.signature_data), defer(User.void_cheque))


def locked_user(db: Session, user_id: int) -> User:
    user = db.scalar(
        ACCOUNT.where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if user is None:
        raise ValueError("Account not found.")
    return user


def revoke(db: Session, user: User) -> None:
    user.session_version += 1
    db.execute(delete(AccountLink).where(AccountLink.user_id == user.id))


def _available(db: Session, address: str | None, user_id: int | None) -> str:
    if (
        not address
        or db.scalar(
            select(User.id).where(User.login_email == address, User.id != user_id)
        )
        is not None
    ):
        raise ValueError(UNAVAILABLE)
    if (
        db.scalar(
            select(AccountLink.user_id).where(
                AccountLink.target == address,
                AccountLink.user_id != user_id,
                AccountLink.expires_at > datetime.now(UTC),
            )
        )
        is not None
    ):
        raise ValueError(UNAVAILABLE)
    return address


def _commit(db: Session) -> None:
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ValueError(UNAVAILABLE) from None


def issue_link(db: Session, user: User, purpose: str, address: str) -> str:
    """Call with the user row locked. A resend supersedes its predecessor."""
    token = secrets.token_urlsafe(32)
    db.execute(
        delete(AccountLink).where(
            AccountLink.user_id == user.id, AccountLink.purpose == purpose
        )
    )
    ttl = INVITE_TTL if purpose == "invite" else RESET_TTL
    db.add(
        AccountLink(
            user_id=user.id,
            purpose=purpose,
            target=address,
            digest=sha256(token.encode()).hexdigest(),
            expires_at=datetime.now(UTC) + ttl,
        )
    )
    _commit(db)
    return token


def request_reset(db: Session, email: str) -> tuple[str, str] | None:
    address = normalize_email(email)
    if not address:
        return None
    user = db.scalar(
        ACCOUNT.where(
            User.login_email == address, User.enabled, User.email_verified
        ).with_for_update()
    )
    if not user:
        return None
    # Also throttle per account across clients and process restarts.
    recent = db.scalar(
        select(AccountLink.user_id).where(
            AccountLink.user_id == user.id,
            AccountLink.purpose == "reset",
            AccountLink.expires_at
            > datetime.now(UTC) + RESET_TTL - timedelta(minutes=1),
        )
    )
    if recent is not None:
        return None
    return address, issue_link(db, user, "reset", address)


def reauthenticate(db: Session, user_id: int, version: int, password: str) -> User:
    user = locked_user(db, user_id)
    if (
        not user.enabled
        or user.session_version != version
        or not verify_password(user.password_hash, password)
    ):
        raise ValueError("Check your current password or sign in again.")
    return user


def request_address(db: Session, user: User, email: str) -> bool:
    target = _available(db, normalize_email(email), user.id)
    if user.email_verified and target == user.login_email:
        raise ValueError("Enter a different email address.")
    purpose = "email" if user.email_verified else "enroll"
    token = issue_link(db, user, purpose, target)
    return account_mail.send_link(target, purpose, token)


def change_password(db: Session, user: User, password: str, confirmation: str) -> None:
    if not user.email_verified or not user.login_email:
        raise ValueError("Finish enrollment first.")
    address = user.login_email
    user.password_hash = new_password_hash(password, confirmation, user.password_hash)
    revoke(db, user)
    _commit(db)
    account_mail.notify(address, "Your password changed. Sign in again on each device.")


def consume_link(
    db: Session, purpose: str, token: str, password: str, confirmation: str
) -> None:
    digest = sha256(token.encode()).hexdigest()
    condition = (AccountLink.digest == digest, AccountLink.purpose == purpose)
    user_id = db.scalar(select(AccountLink.user_id).where(*condition))
    if user_id is None:
        raise ValueError(INVALID_LINK)
    user = locked_user(db, user_id)
    # Re-read after the row lock. Another device may have committed a reset,
    # a resend or a disable while this transaction was waiting.
    link = db.scalar(
        select(AccountLink).where(
            *condition, AccountLink.expires_at > datetime.now(UTC)
        )
    )
    # Invited accounts stay locked until activation. Disabling a member
    # explicitly deletes pending invitations along with all other links.
    if (
        not link
        or (purpose == "invite" and user.enabled)
        or (purpose != "invite" and not user.enabled)
    ):
        raise ValueError(INVALID_LINK)
    old = user.login_email if user.email_verified else None
    address = link.target
    if purpose == "reset":
        if not old or address != old:
            raise ValueError(INVALID_LINK)
    elif purpose in {"email", "enroll", "invite"}:
        if (purpose == "email" and not old) or (purpose == "enroll" and old):
            raise ValueError(INVALID_LINK)
        user.login_email = _available(db, address, user.id)
        user.email_verified = True
        user.enabled = True
    else:
        raise ValueError(INVALID_LINK)
    if purpose != "email":
        user.password_hash = new_password_hash(
            password, confirmation, user.password_hash
        )
    revoke(db, user)
    _commit(db)
    if old and address != old:
        account_mail.notify(old, "Your sign-in and recovery address changed.")
    change = {
        "reset": "Your password was reset.",
        "email": "This is now your sign-in and recovery address.",
        "invite": "Your account is active.",
        "enroll": "Your new password and recovery address are ready.",
    }[purpose]
    account_mail.notify(address, change)


def invite(db: Session, email: str, user_id: int | None = None) -> tuple[int, bool]:
    user = locked_user(db, user_id) if user_id is not None else None
    target = _available(db, normalize_email(email), user_id)
    if not user:
        # Unresolvable legacy identifiers require an explicit operator choice.
        contacts = db.scalars(select(User.email).where(User.login_email.is_(None)))
        if any(normalize_email(contact) == target for contact in contacts):
            raise ValueError("Check duplicate legacy contacts and supply --user-id.")
        user = User(
            login_email=target,
            name="",
            email="",
            personal_email="",
            team="",
            address="",
        )
        db.add(user)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            raise ValueError(UNAVAILABLE) from None
    else:
        revoke(db, user)
        user.enabled = False
    account_id = user.id
    token = issue_link(db, user, "invite", target)
    return account_id, account_mail.send_link(target, "invite", token)


def resend(db: Session, user_id: int) -> bool:
    user = locked_user(db, user_id)
    target = db.scalar(
        select(AccountLink.target).where(
            AccountLink.user_id == user_id, AccountLink.purpose == "invite"
        )
    )
    if user.enabled or not target:
        raise ValueError("No pending invitation.")
    target = _available(db, target, user_id)
    return account_mail.send_link(
        target, "invite", issue_link(db, user, "invite", target)
    )


def disable(db: Session, user_id: int) -> None:
    user = locked_user(db, user_id)
    user.enabled = False
    revoke(db, user)
    _commit(db)
