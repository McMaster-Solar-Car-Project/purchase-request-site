import base64
from typing import NamedTuple

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.db.models import PDF_HEADER, PNG_HEADER, Member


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


def is_profile_complete(member: Member | ProfileSummary) -> bool:
    fields = (
        member.name,
        member.contact_email,
        member.etransfer_email,
        member.address,
        member.team,
    )
    return (
        all(value.strip() for value in fields)
        and member.has_valid_signature
        and member.has_valid_void_cheque
    )
