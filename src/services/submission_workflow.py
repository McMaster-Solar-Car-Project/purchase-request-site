"""Validate invoices, generate the workbooks, and deliver a batch to finance."""

import logging
import re
import shutil
import tempfile
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from fastapi import HTTPException
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData, UploadFile

from src.core.settings import MAX_FORMS, MAX_ITEMS_PER_FORM, get_settings
from src.data_processing import create_expense_report, create_purchase_request
from src.db.schema import SessionLocal, User
from src.google_drive import GoogleDriveClient
from src.google_sheets import GoogleSheetsClient
from src.models.submissions import Invoice, SubmissionLineItem
from src.models.user_info import SubmissionUserInfo
from src.models.user_service import (
    get_user_by_email,
    is_user_profile_complete,
    save_signature_to_file,
    save_void_cheque_to_file,
)

logger = logging.getLogger(__name__)

MONEY_QUANTUM = Decimal("0.01")
UPLOAD_CHUNK_BYTES = 1024 * 1024
ITEM_FIELD_PATTERN = re.compile(
    r"^item_(?P<field>name|usage|quantity|price)_(?P<form>\d+)_(?P<item>\d+)$"
)
DOCUMENT_UPLOAD_TYPES = {
    ".pdf": ("application/pdf", (b"%PDF-",)),
    ".png": ("image/png", (b"\x89PNG\r\n\x1a\n",)),
    ".jpg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".jpeg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".gif": ("image/gif", (b"GIF87a", b"GIF89a")),
}


class SubmissionError(Exception):
    """Reject a submission before delivery and select its dashboard error message."""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code


@dataclass(frozen=True)
class SubmissionWorkflowResult:
    redirect_url: str
    download_info: dict[str, str] | None = None
    submission_status: str = "rejected"


@dataclass
class UploadBudget:
    max_file_bytes: int
    max_batch_bytes: int
    used_bytes: int = 0

    def consume(self, byte_count: int) -> None:
        self.used_bytes += byte_count
        if self.used_bytes > self.max_batch_bytes:
            raise SubmissionError(
                "batch_too_large",
                "Combined invoice uploads exceed the configured limit",
            )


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
        raise HTTPException(status_code=404, detail="User not found")
    if not is_user_profile_complete(user):
        logger.warning("Profile incomplete for %s", authenticated_email)
        return SubmissionWorkflowResult("/dashboard?profile_incomplete=true")

    folder = create_session_folder(user.name, sessions_root)
    try:
        invoices = _parse_submitted_forms(
            form_data,
            folder,
            sessions_root,
            settings.max_upload_file_bytes,
            settings.max_submission_upload_bytes,
        )
        if not invoices:
            raise SubmissionError("no_forms", "No invoices were submitted")
        total = sum(invoice.total_cad_amount for invoice in invoices)
        if total < settings.minimum_total_cad_amount:
            raise SubmissionError(
                "below_minimum", f"Submission below minimum: ${total:.2f} CAD"
            )
        if not _save_profile_documents(user, folder, sessions_root):
            raise SubmissionError(
                "profile_documents_failed", "Could not stage profile documents"
            )
        user_info = _build_submission_user_info(user)
        filename = _generate_reports(user_info, invoices, folder)
    except SubmissionError as exc:
        logger.warning("%s: %s", folder, exc)
        _cleanup_session_folder(folder)
        return SubmissionWorkflowResult(f"/dashboard?error={exc.error_code}")

    # Once delivery starts, keep the files if finance may have received a partial batch.
    try:
        folder_id = _deliver_to_finance(user_info, invoices, folder)
    except Exception:
        logger.exception("Could not deliver the submission to finance")
        folder_id = None
    if not folder_id:
        logger.error("Delivery to finance is incomplete; keeping files in %s", folder)
        return SubmissionWorkflowResult(
            "/dashboard?error=submission_needs_review", submission_status="needs_review"
        )

    _cleanup_session_folder(folder)
    return SubmissionWorkflowResult(
        "/success",
        download_info={"drive_folder_id": folder_id, "excel_file": filename},
        submission_status="succeeded",
    )


def _form_str(value: object, default: str = "") -> str:
    """Coerce multipart form field to str; ignore accidental file parts."""
    if value is None or isinstance(value, UploadFile):
        return default
    return str(value).strip()


def _uploaded_file(value: object) -> UploadFile | None:
    if isinstance(value, UploadFile) and value.filename:
        return value
    return None


def _validated_document_extension(file: UploadFile, field_label: str) -> str:
    suffix = Path(file.filename or "").suffix.lower()
    upload_type = DOCUMENT_UPLOAD_TYPES.get(suffix)
    if upload_type is None:
        raise SubmissionError(
            "invalid_file",
            f"{field_label} must be a PDF, PNG, JPG, JPEG, or GIF file",
        )

    expected_content_type, _ = upload_type
    content_type = (file.content_type or "").lower()
    if content_type != expected_content_type:
        raise SubmissionError(
            "invalid_file",
            f"{field_label} has an unsupported content type",
        )
    return suffix.removeprefix(".")


def _safe_filename_component(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    return cleaned or "file"


def _posted_item_numbers(form_data: FormData) -> dict[int, set[int]]:
    item_numbers: dict[int, set[int]] = defaultdict(set)
    for key, raw_value in form_data.items():
        match = ITEM_FIELD_PATTERN.match(key)
        if not match:
            continue
        form_num = int(match["form"])
        if not 1 <= form_num <= MAX_FORMS:
            continue
        value = _form_str(raw_value)
        if value and not (match["field"] == "quantity" and value == "1"):
            item_numbers[form_num].add(int(match["item"]))
    return item_numbers


def _parse_line_items(
    form_data: FormData, form_num: int, item_numbers: set[int]
) -> list[SubmissionLineItem]:
    if any(item_num > MAX_ITEMS_PER_FORM for item_num in item_numbers):
        raise SubmissionError(
            "too_many_items",
            f"Form {form_num} has more than {MAX_ITEMS_PER_FORM} item rows",
        )

    items: list[SubmissionLineItem] = []
    for item_num in sorted(item_numbers):
        fields = {
            name: _form_str(form_data.get(f"item_{name}_{form_num}_{item_num}"))
            for name in ("name", "usage", "quantity", "price")
        }
        if not all(fields.values()):
            raise SubmissionError(
                "invalid_items", f"Form {form_num} item {item_num} is incomplete"
            )

        fields["unit_price"] = fields.pop("price")
        try:
            items.append(SubmissionLineItem.model_validate(fields))
        except ValidationError as e:
            raise SubmissionError(
                "invalid_items",
                f"Form {form_num} item {item_num} is invalid: {e.errors()}",
            ) from e

    if not items:
        raise SubmissionError(
            "invalid_items", f"Form {form_num} must include at least one item"
        )
    return items


def _build_session_file_path(
    session_folder: str, filename: str, sessions_root: Path
) -> Path:
    sessions_root = sessions_root.resolve()
    session_path = Path(session_folder).resolve()
    if not session_path.is_relative_to(sessions_root):
        raise ValueError("Invalid session path outside sessions root")
    destination = (session_path / filename).resolve()
    if not destination.is_relative_to(session_path):
        raise ValueError("Invalid destination path outside session folder")
    return destination


def _save_uploaded_file(
    file: UploadFile,
    destination: Path,
    upload_budget: UploadBudget,
    sessions_root: Path,
) -> None:
    if not destination.resolve().is_relative_to(sessions_root.resolve()):
        raise ValueError("Invalid destination path outside sessions root")

    file_bytes = 0
    header = b""
    try:
        with destination.open("wb") as output_file:
            while chunk := file.file.read(UPLOAD_CHUNK_BYTES):
                file_bytes += len(chunk)
                if file_bytes > upload_budget.max_file_bytes:
                    raise SubmissionError(
                        "file_too_large",
                        f"{file.filename or 'Upload'} exceeds the configured file limit",
                    )
                upload_budget.consume(len(chunk))
                if len(header) < 8:
                    header += chunk[: 8 - len(header)]
                output_file.write(chunk)

        suffix = Path(file.filename or "").suffix.lower()
        allowed_headers = DOCUMENT_UPLOAD_TYPES[suffix][1]
        if not header.startswith(allowed_headers):
            raise SubmissionError(
                "invalid_file",
                f"{file.filename or 'Upload'} does not match its file type",
            )
    except Exception:
        destination.unlink(missing_ok=True)
        raise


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


def _parse_invoice_form(
    form_data: FormData,
    form_num: int,
    item_numbers: set[int],
    session_folder: str,
    upload_budget: UploadBudget,
    sessions_root: Path,
) -> Invoice | None:
    def field(name: str, default: str = "") -> str:
        return _form_str(form_data.get(f"{name}_{form_num}"), default)

    vendor_name = field("vendor_name")
    purchase_date = field("purchase_date")
    currency = field("currency", "CAD")
    invoice_file = _uploaded_file(form_data.get(f"invoice_file_{form_num}"))
    proof_of_payment_file = _uploaded_file(
        form_data.get(f"proof_of_payment_{form_num}")
    )
    if not vendor_name:
        fees = (
            "discount_amount",
            "shipping_amount",
            "hst_gst_amount",
            "us_additional_fees",
        )
        if (
            purchase_date
            or invoice_file
            or proof_of_payment_file
            or currency != "CAD"
            or any(field(name) for name in fees)
            or item_numbers
        ):
            raise SubmissionError(
                "missing_vendor", f"Form {form_num} is missing its vendor"
            )
        return None

    if invoice_file is None:
        raise SubmissionError(
            "invalid_submission", f"Form {form_num} is missing an invoice file"
        )

    if currency not in {"CAD", "USD"}:
        raise SubmissionError(
            "invalid_submission", f"Form {form_num} has unsupported currency {currency}"
        )

    if currency == "USD" and proof_of_payment_file is None:
        raise SubmissionError(
            "invalid_submission", f"Form {form_num} is missing proof of payment"
        )

    items = _parse_line_items(form_data, form_num, item_numbers)
    item_subtotal = sum((item.total for item in items), start=Decimal(0)).quantize(
        MONEY_QUANTUM, rounding=ROUND_HALF_UP
    )

    if currency == "USD":
        total_cad_amount = field("total_cad_amount")
        us_subtotal = item_subtotal
        us_additional_fees = field("us_additional_fees")
        subtotal_amount = discount_amount = hst_gst_amount = shipping_amount = 0
    else:
        subtotal_amount = item_subtotal
        discount_amount = field("discount_amount")
        hst_gst_amount = field("hst_gst_amount")
        shipping_amount = field("shipping_amount")
        total_cad_amount = 0
        us_subtotal = us_additional_fees = 0

    def document_path(file: UploadFile, stem: str, label: str) -> tuple[str, Path]:
        extension = _validated_document_extension(file, f"Form {form_num} {label}")
        filename = f"{stem}.{extension}"
        return filename, _build_session_file_path(
            session_folder, filename, sessions_root
        )

    invoice_name, invoice_path = document_path(
        invoice_file, f"{form_num}_{_safe_filename_component(vendor_name)}", "invoice"
    )
    proof_name = proof_path = None
    if currency == "USD" and proof_of_payment_file is not None:
        proof_name, proof_path = document_path(
            proof_of_payment_file, f"proof_of_payment_{form_num}", "proof of payment"
        )

    try:
        invoice = Invoice.model_validate(
            {
                "form_number": form_num,
                "vendor_name": vendor_name,
                "purchase_date": purchase_date,
                "is_usd": currency == "USD",
                "invoice_filename": invoice_name,
                "invoice_file_location": str(invoice_path),
                "proof_of_payment_filename": proof_name,
                "proof_of_payment_location": str(proof_path) if proof_path else None,
                "subtotal_amount": subtotal_amount,
                "discount_amount": discount_amount,
                "hst_gst_amount": hst_gst_amount,
                "shipping_amount": shipping_amount,
                "total_cad_amount": total_cad_amount,
                "us_subtotal": us_subtotal,
                "us_additional_fees": us_additional_fees,
                "items": items,
            }
        )
    except ValidationError as e:
        raise SubmissionError(
            "invalid_submission", f"Form {form_num} is invalid: {e.errors()}"
        ) from e

    if invoice.is_usd:
        if invoice.total_cad_amount <= 0:
            raise SubmissionError(
                "missing_cad_amount", f"Form {form_num} is missing its Canadian amount"
            )
        if invoice.us_total <= 0:
            raise SubmissionError(
                "zero_usd_total", f"Form {form_num} has a zero USD total"
            )
    else:
        calculated_total = (
            invoice.subtotal_amount
            - invoice.discount_amount
            + invoice.hst_gst_amount
            + invoice.shipping_amount
        )
        invoice.total_cad_amount = max(Decimal(0), calculated_total).quantize(
            MONEY_QUANTUM, rounding=ROUND_HALF_UP
        )

    _save_uploaded_file(invoice_file, invoice_path, upload_budget, sessions_root)
    if proof_of_payment_file is not None and proof_path is not None:
        _save_uploaded_file(
            proof_of_payment_file, proof_path, upload_budget, sessions_root
        )

    return invoice


def _parse_submitted_forms(
    form_data: FormData,
    session_folder: str,
    sessions_root: Path,
    max_file_bytes: int,
    max_submission_bytes: int,
) -> list[Invoice]:
    submitted_forms: list[Invoice] = []
    upload_budget = UploadBudget(max_file_bytes, max_submission_bytes)
    items_by_form = _posted_item_numbers(form_data)
    for form_num in range(1, MAX_FORMS + 1):
        invoice = _parse_invoice_form(
            form_data,
            form_num,
            items_by_form.get(form_num, set()),
            session_folder,
            upload_budget,
            sessions_root,
        )
        if invoice is not None:
            submitted_forms.append(invoice)
    return submitted_forms


def _save_profile_documents(user: User, folder: str, sessions_root: Path) -> bool:
    signature = _build_session_file_path(folder, "signature.png", sessions_root)
    cheque = _build_session_file_path(folder, "void_cheque.pdf", sessions_root)
    return save_signature_to_file(user, str(signature)) and save_void_cheque_to_file(
        user, str(cheque)
    )


def _generate_reports(
    user: SubmissionUserInfo, invoices: list[Invoice], folder: str
) -> str:
    try:
        filename = create_purchase_request(user, invoices, folder)
        expense_report_saved = create_expense_report(folder, user, invoices)
        if not filename or not expense_report_saved:
            raise ValueError("A required workbook was not generated")
    except Exception as exc:
        logger.exception("Could not generate the submission reports")
        raise SubmissionError("processing_failed", "Report generation failed") from exc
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
