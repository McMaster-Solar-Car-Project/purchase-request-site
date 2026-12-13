"""Validate invoices, generate the workbooks, and deliver a batch to finance."""

import logging
import re
import shutil
import tempfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData, UploadFile

from src.core.settings import Settings, get_settings
from src.data_processing import create_expense_report, create_purchase_request
from src.db.schema import SessionLocal, User
from src.google_drive import GoogleDriveClient
from src.google_sheets import GoogleSheetsClient
from src.models.submissions import Invoice
from src.models.user_info import SubmissionUserInfo
from src.models.user_service import (
    get_user_by_email,
    is_user_profile_complete,
    save_signature_to_file,
    save_void_cheque_to_file,
)
from src.services.invoice_forms import InvoiceForm, SubmissionError, parse_invoices

logger = logging.getLogger(__name__)

UPLOAD_CHUNK_BYTES = 1024 * 1024
DOCUMENT_UPLOAD_TYPES = {
    ".pdf": ("application/pdf", (b"%PDF-",)),
    ".png": ("image/png", (b"\x89PNG\r\n\x1a\n",)),
    ".jpg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".jpeg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".gif": ("image/gif", (b"GIF87a", b"GIF89a")),
}


@dataclass(frozen=True)
class SubmissionWorkflowResult:
    status: Literal["succeeded", "rejected", "needs_review"]
    error_code: str | None = None
    download_info: dict[str, str] | None = None


async def process_submission_workflow(
    form_data: FormData, authenticated_email: str
) -> SubmissionWorkflowResult:
    # Database, file, and Google client calls are synchronous.
    return await run_in_threadpool(_process_submission, form_data, authenticated_email)


def _process_submission(
    form_data: FormData, authenticated_email: str
) -> SubmissionWorkflowResult:
    settings = get_settings()
    sessions_root = settings.sessions_root.resolve()
    with SessionLocal() as db:
        user = get_user_by_email(db, authenticated_email)
    if user is None:
        logger.error("User not found in database: %s", authenticated_email)
        return SubmissionWorkflowResult("rejected", error_code="user_not_found")
    if not is_user_profile_complete(user):
        logger.warning("Profile incomplete for %s", authenticated_email)
        return SubmissionWorkflowResult("rejected")

    folder = None
    try:
        forms = parse_invoices(form_data, settings.minimum_total_cad_amount)
        invoices = [form.invoice for form in forms]
        user_info = _build_submission_user_info(user)
        folder = create_session_folder(user.name, sessions_root)
        _stage_documents(forms, user, Path(folder), settings)
        filename = _generate_reports(user_info, invoices, folder)
    except SubmissionError as exc:
        logger.warning("Submission rejected: %s", exc)
        if folder:
            _cleanup_session_folder(folder)
        return SubmissionWorkflowResult("rejected", error_code=exc.error_code)
    except Exception:
        logger.exception("Could not prepare the submission")
        if folder:
            _cleanup_session_folder(folder)
        return SubmissionWorkflowResult("rejected", error_code="processing_failed")

    # Once delivery starts, preserve files if finance may have received a partial batch.
    try:
        folder_id = _deliver_to_finance(user_info, invoices, folder)
    except Exception:
        logger.exception("Could not deliver the submission to finance")
        folder_id = None
    if not folder_id:
        logger.error("Delivery to finance is incomplete. Keeping files in %s", folder)
        return SubmissionWorkflowResult("needs_review")

    _cleanup_session_folder(folder)
    return SubmissionWorkflowResult(
        "succeeded",
        download_info={"drive_folder_id": folder_id, "excel_file": filename},
    )


def _safe_filename_component(value: str) -> str:
    # Leave space for the invoice number and extension even for long vendor names.
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    return cleaned[:120] or "file"


def create_session_folder(name: str, sessions_root: Path) -> str:
    """Create a unique session folder for generated files."""
    safe_name = _safe_filename_component(name).lower()
    sessions_root = sessions_root.resolve()
    sessions_root.mkdir(parents=True, exist_ok=True)
    session_folder = Path(
        tempfile.mkdtemp(prefix=f"{safe_name}_", dir=sessions_root)
    ).resolve()
    if not session_folder.is_relative_to(sessions_root):
        raise ValueError("Invalid session folder path")
    return str(session_folder)


@dataclass
class UploadBudget:
    max_file_bytes: int
    remaining_bytes: int

    def save(self, upload: UploadFile, folder: Path, stem: str) -> None:
        suffix = Path(upload.filename or "").suffix.lower()
        file_type = DOCUMENT_UPLOAD_TYPES.get(suffix)
        if not file_type or (upload.content_type or "").lower() != file_type[0]:
            raise SubmissionError(
                "invalid_file", f"Unsupported document type for {stem}"
            )

        destination = folder / f"{stem}{suffix}"
        if destination.resolve().parent != folder:
            raise ValueError("Invalid document path")
        size = 0
        with destination.open("xb") as output:
            while chunk := upload.file.read(UPLOAD_CHUNK_BYTES):
                size += len(chunk)
                self.remaining_bytes -= len(chunk)
                if size > self.max_file_bytes:
                    raise SubmissionError(
                        "file_too_large", f"{stem} exceeds the file limit"
                    )
                if self.remaining_bytes < 0:
                    raise SubmissionError(
                        "batch_too_large", "Uploads exceed the batch limit"
                    )
                output.write(chunk)
        with destination.open("rb") as saved:
            if not saved.read(8).startswith(file_type[1]):
                raise SubmissionError("invalid_file", f"Invalid file header for {stem}")


def _stage_documents(
    forms: list[InvoiceForm], user: User, folder: Path, settings: Settings
) -> None:
    budget = UploadBudget(
        settings.max_upload_file_bytes, settings.max_submission_upload_bytes
    )
    for form in forms:
        number = form.invoice.form_number
        vendor = _safe_filename_component(form.invoice.vendor_name)
        budget.save(form.receipt, folder, f"{number}_{vendor}")
        if form.proof:
            budget.save(form.proof, folder, f"proof_of_payment_{number}")

    if not save_signature_to_file(
        user, str(folder / "signature.png")
    ) or not save_void_cheque_to_file(user, str(folder / "void_cheque.pdf")):
        raise SubmissionError(
            "profile_documents_failed", "Could not stage profile documents"
        )


def _cleanup_session_folder(session_folder: str) -> None:
    try:
        shutil.rmtree(session_folder)
        logger.info(f"Cleaned up session folder: {session_folder}")
    except FileNotFoundError:
        return
    except Exception:
        logger.exception(f"Failed to delete session folder {session_folder}")


def _build_submission_user_info(user: User) -> SubmissionUserInfo:
    return SubmissionUserInfo(
        name=user.name,
        email=user.email,
        e_transfer_email=user.personal_email,
        address=user.address,
        team=user.team,
    )


def _generate_reports(
    user: SubmissionUserInfo, invoices: list[Invoice], folder: str
) -> str:
    filename = create_purchase_request(user, invoices, folder)
    if not filename or not create_expense_report(folder, user, invoices):
        raise SubmissionError(
            "processing_failed", "A required workbook was not generated"
        )
    return filename


def _deliver_to_finance(
    user: SubmissionUserInfo, invoices: list[Invoice], folder: str
) -> str | None:
    """Return the Drive folder ID once the upload and the Sheets entry both succeed."""
    with closing(GoogleDriveClient()) as drive:
        created, url, folder_id = drive.create_session_folder_structure(folder, user)
        if not (created and url and folder_id):
            return None
        if not drive.upload_session_folder(folder, user, folder_id):
            return None
        with closing(GoogleSheetsClient()) as sheets:
            if not sheets.log_purchase_request(user, invoices, drive_folder_url=url):
                return None
    return folder_id
