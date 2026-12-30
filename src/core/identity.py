"""Email normalization for invitations and historical Alembic migration 0002."""

from email_validator import EmailNotValidError, validate_email


def normalize_email(value: str) -> str | None:
    try:
        address = validate_email(
            value.strip(), check_deliverability=False, allow_smtputf8=False
        ).ascii_email
    except EmailNotValidError:
        return None
    if not address or address.lower() == "default_email@gmail.com":
        return None
    return address.lower()
