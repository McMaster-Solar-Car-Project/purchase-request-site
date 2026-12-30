"""Account identifiers and password policy. No application settings or database."""

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError
from email_validator import EmailNotValidError, validate_email

hasher = PasswordHasher(type=Type.ID)
MIN_PASSWORD_LENGTH = 15
MAX_PASSWORD_LENGTH = 256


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


def verify_password(encoded: str | None, password: str) -> bool:
    if not encoded or not password or len(password) > MAX_PASSWORD_LENGTH:
        return False
    try:
        return hasher.verify(encoded, password)
    except (VerificationError, InvalidHashError):
        return False


def new_password_hash(password: str, confirmation: str, previous: str | None) -> str:
    if password != confirmation:
        raise ValueError("The passwords don't match.")
    if (
        not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH
        or not password.strip()
    ):
        raise ValueError("Choose a password with 15 to 256 characters.")
    if verify_password(previous, password):
        raise ValueError("Choose a different password from your current one.")
    return hasher.hash(password)
