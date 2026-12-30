"""Durable, owner-scoped acceptance. No remote I/O or delivery here."""

import fcntl
import hashlib
import json
import os
import re
import shutil
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.datastructures import FormData, UploadFile

from src.core.settings import Settings, get_settings
from src.data_processing import create_expense_report, create_purchase_request
from src.db.models import ClaimDraft, Document, Receipt, ReceiptItem, Reimbursement
from src.db.schema import DraftSubmission, SessionLocal, User
from src.models.user_info import SubmissionUserInfo
from src.models.user_service import (
    is_user_profile_complete,
    save_signature_to_file,
    save_void_cheque_to_file,
)
from src.services.invoice_forms import InvoiceForm, SubmissionError, parse_invoices
from src.services.submission_tracking import accepted_batch

UPLOAD_CHUNK_BYTES = 1024 * 1024
DOCUMENT_UPLOAD_TYPES = {
    ".pdf": ("application/pdf", (b"%PDF-",)),
    ".png": ("image/png", (b"\x89PNG\r\n\x1a\n",)),
    ".jpg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".jpeg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".gif": ("image/gif", (b"GIF87a", b"GIF89a")),
}


def _safe_filename_component(value: str) -> str:
    # Leave space for the invoice number and extension even for long vendor names.
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    return cleaned[:120] or "file"


@dataclass
class UploadBudget:
    max_file_bytes: int
    remaining_bytes: int

    def save(self, upload: UploadFile, folder: Path, stem: str) -> Path:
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
        return destination


def _build_submission_user_info(user: User) -> SubmissionUserInfo:
    return SubmissionUserInfo(
        name=user.name,
        email=user.email,
        e_transfer_email=user.personal_email,
        address=user.address,
        team=user.team,
    )


@dataclass(frozen=True)
class Acceptance:
    status: str
    reference: str | None = None
    created: bool = False


class SubmissionConflictError(Exception):
    """This key already identifies different reviewed content."""


def batch_folder(root: Path, reference: str) -> Path:
    return root.resolve() / f"batch-{UUID(reference)}"


def checksum(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _document(path: Path, ref: str, kind: str, number: int | None = None) -> Document:
    return Document(
        reference=ref,
        filename=path.name,
        number=number,
        kind=kind,
        size=path.stat().st_size,
        sha256=checksum(path),
    )


def _stage_uploads(
    forms: list[InvoiceForm], ref: str, folder: Path, settings: Settings
) -> list[Document]:
    budget = UploadBudget(
        settings.max_upload_file_bytes, settings.max_submission_upload_bytes
    )
    documents = []
    for form in forms:
        number = form.number
        vendor = _safe_filename_component(form.invoice.vendor_name)
        path = budget.save(form.receipt, folder, f"{number}_{vendor}")
        documents.append(_document(path, ref, "receipt", number))
        if form.proof:
            path = budget.save(form.proof, folder, f"proof_of_payment_{number}")
            documents.append(_document(path, ref, "proof", number))
    return documents


def _freeze_reports(
    forms: list[InvoiceForm],
    user: User,
    profile: SubmissionUserInfo,
    ref: str,
    folder: Path,
    instant: datetime,
) -> list[Document]:
    signature = folder / "signature.png"
    cheque = folder / "void_cheque.pdf"
    if not save_signature_to_file(user, str(signature)) or not save_void_cheque_to_file(
        user, str(cheque)
    ):
        raise SubmissionError(
            "profile_documents_failed", "Could not stage profile documents"
        )
    invoices = [
        form.invoice.model_copy(update={"form_number": form.number}) for form in forms
    ]
    filename = create_purchase_request(
        profile, invoices, str(folder), accepted_at=instant
    )
    if not filename or not create_expense_report(
        str(folder), profile, invoices, accepted_at=instant
    ):
        raise SubmissionError(
            "processing_failed", "A required workbook was not generated"
        )
    (expense,) = folder.glob("*-ExpenseReport-*.xlsx")
    return [
        _document(signature, ref, "signature"),
        _document(cheque, ref, "cheque"),
        _document(folder / filename, ref, "purchase"),
        _document(expense, ref, "expense"),
    ]


def _fingerprint(forms: list[InvoiceForm], uploads: list[Document]) -> str:
    # Exclude the mutable profile, credentials, CSRF, and generated workbooks.
    payload = [
        [f.invoice.model_dump(mode="json") for f in forms],
        [(d.filename, d.sha256) for d in uploads],
    ]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _lock_reference(db: Session, ref: str) -> None:
    # A disconnected COMMIT can still be in flight when the process lock is lost.
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:ref, 0))"),
            {"ref": ref},
        )


@contextmanager
def _volume_lock(root: Path, mode: int):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, mode)
        yield
    finally:
        os.close(fd)


def clean_orphans(*, apply: bool = False) -> list[str]:
    """Run only against the paired database and volume, never a partial restore."""
    root = get_settings().sessions_root
    removed = []
    with _volume_lock(root, fcntl.LOCK_EX):
        for path in root.glob("batch-*"):
            if path.is_symlink() or not path.is_dir():
                continue
            ref = path.name.removeprefix("batch-")
            if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", ref):
                continue
            if datetime.now(UTC).timestamp() - path.stat().st_mtime < 86400:
                continue
            with SessionLocal.begin() as db:
                _lock_reference(db, ref)
                if db.get(Reimbursement, ref) is None:
                    removed.append(ref)
                    if apply:
                        shutil.rmtree(path)
    return removed


def _publish(
    db: Session,
    batch: Reimbursement,
    forms: list[InvoiceForm],
    documents: list[Document],
) -> None:
    ref = batch.reference
    _lock_reference(db, ref)
    db.add(batch)
    db.flush()
    db.add_all(documents)
    for form in forms:
        number = form.number
        invoice = form.invoice
        db.add(
            Receipt(
                reference=ref,
                number=number,
                total_cad=invoice.total_cad_amount,
                **invoice.model_dump(exclude={"items"}),
            )
        )
    db.flush()
    for form in forms:
        number = form.number
        for pos, item in enumerate(form.invoice.items, 1):
            db.add(
                ReceiptItem(
                    reference=ref, number=number, position=pos, **item.model_dump()
                )
            )
    db.flush()


def _replay(batch: Reimbursement, digest: str) -> Acceptance:
    if batch.request_hash != digest:
        raise SubmissionConflictError
    return Acceptance(batch.status, batch.reference)


def review_stamp(user: User, draft: ClaimDraft) -> str:
    """Pin the reviewed profile, document versions and policy to one revision."""
    values = [
        draft.user_id,
        draft.id,
        draft.revision,
        str(get_settings().minimum_total_cad_amount),
        _build_submission_user_info(user).model_dump(mode="json"),
        hashlib.sha256(user.signature_data or b"").hexdigest(),
        hashlib.sha256(user.void_cheque or b"").hexdigest(),
    ]
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _close_review(
    db: Session, owner: int, key: str, token: str | None, snapshot: User
) -> None:
    # Serialize with legacy import and draft creation. The web server can be
    # preparing a workbook while another device is saving a newer revision.
    member = db.get(User, owner, with_for_update=True)
    if (
        not member
        or not member.enabled
        or member.session_version != snapshot.session_version
    ):
        raise SubmissionConflictError
    draft = db.get(ClaimDraft, (owner, key), with_for_update=True)
    if draft is None and token is None:
        return
    if (
        not draft
        or draft.state != "active"
        or not token
        or token != draft.review_hash
        or token != review_stamp(snapshot, draft)
        or token != review_stamp(member, draft)
    ):
        raise SubmissionConflictError
    draft.state = "submitted"
    draft.updated_at = datetime.now(UTC)
    draft.invoices = []
    draft.attachments = []
    draft.import_hash = None


def accept_submission(
    user_id: int, key: UUID, data: FormData, *, review_token: str | None = None
) -> Acceptance:
    """Validate a reviewed dashboard payload and return its durable receipt."""
    key_text = str(UUID(str(key)))
    settings = get_settings()
    with SessionLocal() as db:
        existing = accepted_batch(db, user_id, key_text)
        legacy = db.get(DraftSubmission, (user_id, key_text))
        if existing is None and legacy and legacy.status != "rejected":
            return Acceptance(legacy.status)
        if (
            not existing
            and review_token is None
            and db.get(ClaimDraft, (user_id, key_text))
        ):
            raise SubmissionConflictError
        user = db.get(User, user_id)
        if not user or not user.enabled:
            raise SubmissionError("user_not_found", "Account unavailable")
    ref = str(uuid4())
    root = settings.sessions_root.resolve()
    folder = batch_folder(root, ref)
    with _volume_lock(root, fcntl.LOCK_SH):
        folder.mkdir(mode=0o700)
        keep = False
        try:
            try:
                forms = parse_invoices(
                    data, Decimal(0) if existing else settings.minimum_total_cad_amount
                )
                documents = _stage_uploads(forms, ref, folder, settings)
            except SubmissionError as exc:
                if existing:
                    raise SubmissionConflictError from exc
                raise
            digest = _fingerprint(forms, documents)
            if existing:
                return _replay(existing, digest)
            if not is_user_profile_complete(user):
                raise SubmissionError(
                    "profile_documents_failed", "Complete your profile first"
                )
            profile = _build_submission_user_info(user)
            now = datetime.now(UTC)
            documents.extend(_freeze_reports(forms, user, profile, ref, folder, now))
            for doc in documents:
                with (folder / doc.filename).open("rb") as stream:
                    os.fsync(stream.fileno())
            _sync_directory(folder)
            _sync_directory(root)
            batch = Reimbursement(
                reference=ref,
                user_id=user_id,
                idempotency_key=key_text,
                request_hash=digest,
                accepted_at=now,
                available_at=now,
                profile=profile.model_dump(mode="json"),
                total_cad=sum((f.invoice.total_cad_amount for f in forms), Decimal(0)),
                drive_parent=settings.google_drive_parent_folder_id,
                sheet_id=settings.google_sheet_id,
                sheet_tab=settings.sheet_tab_name,
            )
            with SessionLocal() as db:
                try:
                    _close_review(db, user_id, key_text, review_token, user)
                    _publish(db, batch, forms, documents)
                except (IntegrityError, SubmissionConflictError):
                    # The other device may have closed this same review while
                    # this request was preparing its own copy of the reports.
                    db.rollback()
                    winner = accepted_batch(db, user_id, key_text)
                    if winner:
                        return _replay(winner, digest)
                    raise
                # Once COMMIT starts only a database-aware sweep can remove files.
                keep = True
                db.commit()
            return Acceptance("received", ref, created=True)
        finally:
            if not keep:
                shutil.rmtree(folder)
