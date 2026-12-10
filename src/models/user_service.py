import base64
import logging
from pathlib import Path
from typing import NamedTuple

from pydantic import EmailStr
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.db.schema import PDF_HEADER, PNG_HEADER, User

logger = logging.getLogger(__name__)

DEFAULT_NAME = "default_name"
DEFAULT_PERSONAL_EMAIL = "default_email@gmail.com"
DEFAULT_ADDRESS = "Please update your address"
DEFAULT_TEAM = "Please update your team"


class ProfileSummary(NamedTuple):
    id: int
    name: str
    email: str
    personal_email: str
    address: str
    team: str
    has_valid_signature: bool
    has_valid_void_cheque: bool


def get_profile_summary(db: Session, email: str) -> ProfileSummary | None:
    """Check the stored file headers without transferring the documents."""
    query = select(
        User.id,
        User.name,
        User.email,
        User.personal_email,
        User.address,
        User.team,
        func.substr(User.signature_data, 1, len(PNG_HEADER)).is_not_distinct_from(
            PNG_HEADER
        ),
        func.substr(User.void_cheque, 1, len(PDF_HEADER)).is_not_distinct_from(
            PDF_HEADER
        ),
    ).where(User.email == email)
    row = db.execute(query).one_or_none()
    return ProfileSummary(*row) if row is not None else None


def get_user_id_by_email(db: Session, email: str) -> int | None:
    return db.scalar(select(User.id).where(User.email == email))


def get_user_by_email(db: Session, email: EmailStr) -> User | None:
    """Get user by McMaster email"""
    return db.query(User).filter(User.email == email).first()


def get_user_signature_as_data_url(user: User) -> str | None:
    """Get user's signature as a data URL for HTML display"""
    if not user.has_valid_signature:
        return None
    base64_data = base64.b64encode(user.signature_data).decode("utf-8")
    return f"data:image/png;base64,{base64_data}"


def _write_document(file_path: str, data: bytes) -> bool:
    try:
        Path(file_path).write_bytes(data)
        return True
    except OSError:
        logger.exception("Could not save document to %s", file_path)
        return False


def save_signature_to_file(user: User, file_path: str) -> bool:
    return bool(user and user.signature_data) and _write_document(
        file_path, user.signature_data
    )


def save_void_cheque_to_file(user: User, file_path: str) -> bool:
    if not user or not user.void_cheque:
        return False
    if not user.has_valid_void_cheque:
        logger.warning("Void cheque data is not a valid PDF header")
        return False
    return _write_document(file_path, user.void_cheque)


def is_user_profile_complete(user: User | ProfileSummary) -> bool:
    if not user or not (user.email and user.email.strip()):
        return False
    fields = (
        (user.name, DEFAULT_NAME),
        (user.personal_email, DEFAULT_PERSONAL_EMAIL),
        (user.address, DEFAULT_ADDRESS),
        (user.team, DEFAULT_TEAM),
    )
    has_details = all(
        value and value.strip() not in ("", placeholder)
        for value, placeholder in fields
    )
    return has_details and user.has_valid_signature and user.has_valid_void_cheque
