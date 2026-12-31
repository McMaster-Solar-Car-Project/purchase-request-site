import base64
import logging
from pathlib import Path
from typing import NamedTuple

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.db.models import PDF_HEADER, PNG_HEADER, Member

logger = logging.getLogger(__name__)

DEFAULT_NAME = "default_name"
DEFAULT_ETRANSFER_EMAIL = "default_email@gmail.com"
DEFAULT_ADDRESS = "Please update your address"
DEFAULT_TEAM = "Please update your team"


class ProfileSummary(NamedTuple):
    id: int
    name: str
    contact_email: str
    etransfer_email: str
    address: str
    team: str
    has_valid_signature: bool
    has_valid_void_cheque: bool


def get_profile_summary(db: Session, member_id: int) -> ProfileSummary | None:
    """Check the stored file headers without transferring the documents."""
    query = select(
        Member.id,
        Member.name,
        Member.contact_email,
        Member.etransfer_email,
        Member.address,
        Member.team,
        func.substr(Member.signature_data, 1, len(PNG_HEADER)).is_not_distinct_from(
            PNG_HEADER
        ),
        func.substr(Member.void_cheque, 1, len(PDF_HEADER)).is_not_distinct_from(
            PDF_HEADER
        ),
    ).where(Member.id == member_id)
    row = db.execute(query).one_or_none()
    return ProfileSummary(*row) if row is not None else None


def get_member_by_id(db: Session, member_id: int) -> Member | None:
    return db.get(Member, member_id)


def signature_data_url(member: Member) -> str | None:
    """Get member's signature as a data URL for HTML display"""
    if not member.has_valid_signature:
        return None
    base64_data = base64.b64encode(member.signature_data).decode("utf-8")
    return f"data:image/png;base64,{base64_data}"


def _write_document(file_path: str, data: bytes) -> bool:
    try:
        Path(file_path).write_bytes(data)
        return True
    except OSError:
        logger.exception("Could not save document to %s", file_path)
        return False


def save_signature_to_file(member: Member, file_path: str) -> bool:
    return bool(member and member.signature_data) and _write_document(
        file_path, member.signature_data
    )


def save_void_cheque_to_file(member: Member, file_path: str) -> bool:
    if not member or not member.void_cheque:
        return False
    if not member.has_valid_void_cheque:
        logger.warning("Void cheque data is not a valid PDF header")
        return False
    return _write_document(file_path, member.void_cheque)


def is_profile_complete(member: Member | ProfileSummary) -> bool:
    if not member or not (member.contact_email and member.contact_email.strip()):
        return False
    fields = (
        (member.name, DEFAULT_NAME),
        (member.etransfer_email, DEFAULT_ETRANSFER_EMAIL),
        (member.address, DEFAULT_ADDRESS),
        (member.team, DEFAULT_TEAM),
    )
    has_details = all(
        value and value.strip() not in ("", placeholder)
        for value, placeholder in fields
    )
    return has_details and member.has_valid_signature and member.has_valid_void_cheque
