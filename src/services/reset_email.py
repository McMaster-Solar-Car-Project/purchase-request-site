"""Send Firebase password links through the club's Gmail account."""

import logging
from base64 import urlsafe_b64encode
from email.message import EmailMessage
from urllib.parse import parse_qs, urlsplit

from firebase_admin import auth
from googleapiclient.discovery import build
from sqlalchemy import select

from src.core.settings import get_settings
from src.db.schema import SessionLocal, User
from src.models.google_auth import GmailGrant
from src.services import accounts
from src.services.finance import GoogleHttp

logger = logging.getLogger(__name__)


def eligible(user: auth.UserRecord) -> bool:
    if user.disabled or not user.email:
        return False
    approval = accounts.member_approval(user)
    if not approval:
        return False
    # Imported members have no binding until the first successful sign-in.
    with SessionLocal() as db:
        query = select(User.id, User.enabled, User.firebase_uid)
        if approval == "new":
            row = db.execute(query.where(User.firebase_uid == user.uid)).one_or_none()
            if row is not None:
                return row.enabled
            return not accounts.login_in_use(db, user.uid, user.email)
        row = db.execute(query.where(User.id == approval)).one_or_none()
        return row is not None and (
            row.firebase_uid is None or (row.firebase_uid == user.uid and row.enabled)
        )


def send_message(grant: GmailGrant, address: str, link: str) -> None:
    url = urlsplit(link)
    params = parse_qs(url.query)
    project = get_settings().firebase_project_id
    if (
        url.scheme != "https"
        or url.netloc != f"{project}.firebaseapp.com"
        or url.path != "/__/auth/action"
        or params.get("mode") != ["resetPassword"]
        or not params.get("oobCode")
    ):
        raise ValueError("Unexpected Firebase reset link")
    message = EmailMessage()
    message["From"] = f"McMaster Solar Car <{grant.email}>"
    message["To"] = address
    message["Subject"] = "Set your McMaster Solar Car purchase request password"
    message.set_content(
        "You requested a password link for the McMaster Solar Car purchase request site.\n\n"
        "Use this link to set a new password, then return to the site to sign in.\n\n"
        f"{link}\n\n"
        "If you didn't request this email, you can ignore it. Your password hasn't changed.\n"
    )
    raw = urlsafe_b64encode(message.as_bytes()).decode("ascii")
    with build(
        "gmail", "v1", http=GoogleHttp(grant.credentials()), static_discovery=True
    ) as api:
        result = (
            api.users()
            .messages()
            .send(userId="me", body={"raw": raw})
            .execute(num_retries=0)
        )
    if not result.get("id"):
        raise ValueError("Missing Gmail acknowledgement")


def deliver_reset(grant: GmailGrant, address: str) -> None:
    """Run after the generic response. Never log provider errors or retry a send."""
    stage = "lookup"
    try:
        api = accounts.firebase()
        user = api.get_user_by_email(address)
        if not user.email or user.email.lower() != address or not eligible(user):
            return
        stage = "link"
        link = api.generate_password_reset_link(user.email)
        stage = "send"
        send_message(grant, user.email, link)
    except auth.UserNotFoundError:
        return
    except Exception as exc:
        logger.error("Password email failed during %s (%s)", stage, type(exc).__name__)
    else:
        logger.info("Gmail accepted a password email")
