"""Profile update validation and mutation helpers."""

import logging
from pathlib import Path

from starlette.datastructures import UploadFile

from src.core.settings import get_settings
from src.db.schema import Member
from src.image_processing import convert_signature_to_png_bytes
from src.models.profiles import ProfileUpdateInput
from src.services.profiles import DEFAULT_ETRANSFER_EMAIL, DEFAULT_NAME

logger = logging.getLogger(__name__)


class ProfileUploadSizeError(ValueError):
    def __init__(self, field: str) -> None:
        super().__init__(f"{field} exceeds the file size limit")
        self.field = field


def _uploaded_content(
    upload: UploadFile | None,
    empty_message: str,
    *,
    field: str,
    max_bytes: int,
    allowed_suffixes: set[str],
    allowed_content_types: set[str],
) -> bytes | None:
    if not upload or not upload.filename:
        return None

    suffix = Path(upload.filename).suffix.lower()
    if suffix not in allowed_suffixes:
        raise ValueError(f"Unsupported file extension: {suffix or 'missing'}")
    if (upload.content_type or "").lower() not in allowed_content_types:
        raise ValueError("Unsupported upload content type")

    content = upload.file.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise ProfileUploadSizeError(field)
    if not content:
        raise ValueError(empty_message)
    return content


def update_profile(
    member: Member,
    *,
    name: str,
    contact_email: str,
    etransfer_email: str,
    team: str,
    address: str,
    signature: UploadFile | None = None,
    void_cheque: UploadFile | None = None,
) -> None:
    settings = get_settings()
    profile_input = ProfileUpdateInput(
        name=name,
        contact_email=contact_email,
        etransfer_email=etransfer_email,
        team=team,
        address=address,
    )

    member.name = profile_input.name
    member.contact_email = str(profile_input.contact_email)
    member.etransfer_email = str(profile_input.etransfer_email)
    member.team = profile_input.team
    member.address = profile_input.address

    if member.name == DEFAULT_NAME:
        logger.warning("Member still has the default name.")
    if member.etransfer_email == DEFAULT_ETRANSFER_EMAIL:
        logger.warning("Member still has the default e-transfer email.")

    signature_content = _uploaded_content(
        signature,
        "Uploaded signature file is empty",
        field="signature",
        max_bytes=settings.max_signature_upload_bytes,
        allowed_suffixes={".png", ".jpg", ".jpeg"},
        allowed_content_types={"image/png", "image/jpeg"},
    )
    if signature_content is not None:
        png_bytes = convert_signature_to_png_bytes(signature_content)
        if png_bytes is None:
            raise ValueError(
                f"Failed to convert signature to PNG for member {profile_input.contact_email}"
            )

        member.signature_data = png_bytes
        logger.info(
            f"Signature converted to PNG and saved for member {profile_input.contact_email}"
        )

    void_cheque_content = _uploaded_content(
        void_cheque,
        "Uploaded void cheque file is empty",
        field="void_cheque",
        max_bytes=settings.max_void_cheque_upload_bytes,
        allowed_suffixes={".pdf"},
        allowed_content_types={"application/pdf"},
    )
    if void_cheque_content is not None:
        if not void_cheque_content.startswith(b"%PDF-"):
            raise ValueError("Void cheque must be a valid PDF file")
        member.void_cheque = void_cheque_content
        logger.info(f"Void cheque PDF saved for member {profile_input.contact_email}")

    if not member.void_cheque:
        raise ValueError("Void cheque PDF is required")
