"""Send local password links through the club's send-only Gmail API grant."""

import logging
from base64 import urlsafe_b64encode
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from email.message import EmailMessage
from typing import Literal
from urllib.parse import urlencode

from googleapiclient.discovery import build
from sqlalchemy import select, update
from sqlalchemy.orm import defer

from src.core.identity import normalize_email
from src.core.settings import get_settings
from src.db.models import AuthToken, Member
from src.db.schema import SessionLocal
from src.services import accounts
from src.services.finance import GoogleHttp

logger = logging.getLogger(__name__)


def mail_available() -> bool:
    return get_settings().gmail_grant is not None


@contextmanager
def gmail_sender() -> Generator[Callable[[str, str, str], None]]:
    """One Gmail client and OAuth credential per task, never shared across threads."""
    grant = get_settings().gmail_grant
    if grant is None:
        raise ValueError("Missing Gmail configuration")
    with build(
        "gmail", "v1", http=GoogleHttp(grant.credentials()), static_discovery=True
    ) as api:
        messages = api.users().messages()

        def send(to_address: str, subject: str, body: str) -> None:
            message = EmailMessage()
            message["From"] = f"McMaster Solar Car <{grant.email}>"
            message["To"] = to_address
            message["Subject"] = subject
            message.set_content(body)
            raw = urlsafe_b64encode(message.as_bytes()).decode("ascii")
            result = messages.send(userId="me", body={"raw": raw}).execute(
                num_retries=0
            )
            if not result.get("id"):
                raise ValueError("Missing Gmail acknowledgement")

        yield send


def send_password_links(
    recipients: list[tuple[str, str]], purpose: Literal["invite", "reset"]
) -> int:
    """Send individually after commit. A failed send must not block the rest."""
    if purpose == "invite":
        subject = "Activate your McMaster Solar Car account"
        text = "The club approved your purchase request account. Set your password within 7 days."
    else:
        subject = "Reset your McMaster Solar Car password"
        text = (
            "Use this link within 20 minutes to reset your purchase request password."
        )
    confirmed = 0
    try:
        origin = get_settings().public_origin
        with gmail_sender() as send:
            for address, token in recipients:
                link = f"{origin}/set-password?{urlencode({'token': token})}"
                try:
                    send(
                        address,
                        subject,
                        f"{text}\n\n{link}\n\nThis link works once. If you didn't request it, ignore this email.",
                    )
                    with SessionLocal.begin() as db:
                        db.execute(
                            update(AuthToken)
                            .where(AuthToken.token_hash == accounts.hash_token(token))
                            .values(sent_at=datetime.now(UTC))
                        )
                    confirmed += 1
                except Exception as exc:
                    logger.error("Password email unconfirmed (%s)", type(exc).__name__)
    except Exception as exc:
        logger.error("Gmail unavailable (%s)", type(exc).__name__)
    return confirmed


def send_password_link(
    address: str, token: str, purpose: Literal["invite", "reset"]
) -> bool:
    return send_password_links([(address, token)], purpose) == 1


def deliver_reset(address: str) -> None:
    """Only an approved sign-in address may receive a link, including first setup."""
    normalized = normalize_email(address)
    if not normalized:
        return
    try:
        with SessionLocal.begin() as db:
            member = db.scalar(
                select(Member)
                .options(defer(Member.signature_data), defer(Member.void_cheque))
                .where(Member.login_email == normalized, Member.enabled)
                .with_for_update()
            )
            if member is None:
                return
            purpose = accounts.link_purpose(member)
            token = accounts.create_auth_token(db, member.id, purpose)
        send_password_link(normalized, token, purpose)
    except Exception as exc:
        logger.error("Password link request failed (%s)", type(exc).__name__)


def notify_password_change(address: str) -> None:
    try:
        if mail_available():
            with gmail_sender() as send:
                send(
                    address,
                    "Your McMaster Solar Car password changed",
                    "Your purchase request password was changed and previous sessions were signed out. "
                    "If this wasn't you, contact a club officer immediately.",
                )
    except Exception as exc:
        logger.error("Password change notification failed (%s)", type(exc).__name__)
