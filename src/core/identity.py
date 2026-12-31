"""Email normalization for invitations and sign-in."""

from email_validator import EmailNotValidError, validate_email


def normalize_email(value: str) -> str | None:
    try:
        address = validate_email(
            value.strip(), check_deliverability=False, allow_smtputf8=False
        ).ascii_email
    except EmailNotValidError:
        return None
    return address.lower() if address else None
