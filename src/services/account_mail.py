"""Transactional account mail. Keep SMTP errors and bearer links out of logs."""

import logging
import smtplib
import ssl
from email.message import EmailMessage

from src.core.settings import get_settings

logger = logging.getLogger(__name__)


def send_mail(address: str, subject: str, body: str) -> bool:
    settings = get_settings()
    try:
        if not settings.smtp_host or not settings.mail_from:
            raise ValueError("Missing mail configuration")
        message = EmailMessage()
        message["To"] = address
        message["From"] = settings.mail_from
        message["Subject"] = subject
        message.set_content(body)
        server = (settings.smtp_host, settings.smtp_port)
        context = ssl.create_default_context()
        if settings.smtp_security == "ssl":
            transport = smtplib.SMTP_SSL(*server, timeout=5, context=context)
        else:
            transport = smtplib.SMTP(*server, timeout=5)
        with transport as smtp:
            if settings.smtp_security == "starttls":
                smtp.starttls(context=context)
            if settings.smtp_username:
                if settings.smtp_password is None:
                    raise ValueError("Missing SMTP password")
                smtp.login(
                    settings.smtp_username, settings.smtp_password.get_secret_value()
                )
            smtp.send_message(message)
        return True
    except (OSError, ValueError, smtplib.SMTPException):
        logger.warning(
            "Account email delivery failed. Check SMTP settings and availability."
        )
        return False


SUBJECTS = {
    "invite": "Activate your purchase request account",
    "enroll": "Finish setting up your purchase request account",
    "email": "Verify your new sign-in address",
    "reset": "Reset your purchase request password",
}


def send_link(address: str, purpose: str, token: str) -> bool:
    # The browser keeps fragments out of HTTP requests and access logs.
    url = f"{get_settings().public_origin}/confirm/{purpose}#{token}"
    lifetime = "24 hours" if purpose == "invite" else "20 minutes"
    return send_mail(
        address,
        SUBJECTS[purpose],
        f"Open this link to continue. It expires in {lifetime}.\n\n{url}\n\n"
        "If you did not request this, ignore this message and contact the club if concerned.",
    )


def notify(address: str, change: str) -> None:
    send_mail(
        address,
        "Purchase request account updated",
        f"{change}\n\nIf you did not make this change, contact a club officer immediately.",
    )
