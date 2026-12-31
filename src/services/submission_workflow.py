"""Durable, owner-scoped acceptance. No remote I/O or delivery here."""

import fcntl
import hashlib
import json
import os
import re
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.core.settings import Settings, get_settings
from src.data_processing import create_expense_report, create_purchase_request
from src.db.models import ClaimDraft, Document, Receipt, ReceiptItem, Reimbursement
from src.db.schema import SessionLocal, User
from src.models.drafts import validated_claim
from src.models.submissions import Invoice, SubmissionError
from src.models.user_info import SubmissionUserInfo
from src.models.user_service import (
    is_user_profile_complete,
    save_signature_to_file,
    save_void_cheque_to_file,
)
from src.services.draft_files import (
    UploadBudget,
    _lock_reference,
    _sync_directory,
    _volume_lock,
    checksum,
    verified_file,
)
from src.services.submission_tracking import (
    accepted_batch,
    batch_folder,
    previously_submitted,
)

REVIEW_POLICY = "round-final-cad-per-receipt-half-up"


def _safe_filename_component(value: str) -> str:
    # Leave space for the invoice number and extension even for long vendor names.
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    return cleaned[:120] or "file"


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
    reference: str
    created: bool = False


class DraftNotFoundError(Exception):
    """No draft with that ID belongs to this member."""


class SubmissionConflictError(Exception):
    """This key already identifies different reviewed content."""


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
    draft: ClaimDraft,
    invoices: list[Invoice],
    ref: str,
    folder: Path,
    settings: Settings,
) -> list[Document]:
    budget = UploadBudget(
        settings.max_upload_file_bytes, settings.max_submission_upload_bytes
    )
    files = {(doc["invoice_id"], doc["kind"]): doc for doc in draft.attachments}
    documents = []
    for purchase, invoice in zip(draft.invoices, invoices, strict=True):
        number = invoice.form_number
        vendor = _safe_filename_component(invoice.vendor_name)
        stems = {"receipt": f"{number}_{vendor}"}
        if invoice.is_usd:
            stems["proof"] = f"proof_of_payment_{number}"
        for kind, stem in stems.items():
            source = files[purchase["id"], kind]
            with verified_file(draft, source).open("rb") as stream:
                path = budget.save(stream, source["name"], source["type"], folder, stem)
            doc = _document(path, ref, kind, number)
            if doc.sha256 != source["sha256"] or doc.size != source["size"]:
                raise SubmissionError("missing_attachment", "Check the saved file.")
            documents.append(doc)
    return documents


def _freeze_reports(
    invoices: list[Invoice],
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


def _fingerprint(invoices: list[Invoice], uploads: list[Document]) -> str:
    # Exclude the mutable profile, credentials, CSRF, and generated workbooks.
    payload = [
        [invoice.model_dump(mode="json") for invoice in invoices],
        [(d.filename, d.sha256) for d in uploads],
    ]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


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
    invoices: list[Invoice],
    documents: list[Document],
) -> None:
    ref = batch.reference
    _lock_reference(db, ref)
    db.add(batch)
    db.flush()
    db.add_all(documents)
    for invoice in invoices:
        number = invoice.form_number
        db.add(
            Receipt(
                reference=ref,
                number=number,
                total_cad=invoice.total_cad_amount,
                **invoice.model_dump(exclude={"items"}),
            )
        )
    db.flush()
    for invoice in invoices:
        number = invoice.form_number
        for pos, item in enumerate(invoice.items, 1):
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
        REVIEW_POLICY,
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
    db: Session, owner: int, key: str, token: str, snapshot: User
) -> None:
    # Recheck for edits made while the workbook was being prepared.
    member = db.get(User, owner, with_for_update=True)
    if (
        not member
        or not member.enabled
        or member.session_version != snapshot.session_version
    ):
        raise SubmissionConflictError
    draft = db.get(ClaimDraft, (owner, key), with_for_update=True)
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


def accept_submission(
    user_id: int, key: UUID, revision: int, *, review_token: str
) -> Acceptance:
    """Accept only the saved revision that the member reviewed."""
    if not review_token:
        raise SubmissionConflictError
    key_text = str(key)
    settings = get_settings()
    with SessionLocal() as db:
        draft = db.get(ClaimDraft, (user_id, key_text))
        if not draft:
            raise DraftNotFoundError
        if draft.revision != revision or draft.review_hash != review_token:
            raise SubmissionConflictError
        existing = accepted_batch(db, user_id, key_text)
        if existing and draft.state == "submitted":
            return Acceptance(existing.status, existing.reference)
        if draft.state != "active" or previously_submitted(db, user_id, key_text):
            raise SubmissionConflictError
        user = db.get(User, user_id)
        if not user or not user.enabled or review_stamp(user, draft) != review_token:
            raise SubmissionConflictError
    _, invoices = validated_claim(draft)
    ref = str(uuid4())
    root = settings.sessions_root.resolve()
    folder = batch_folder(root, ref)
    with _volume_lock(root, fcntl.LOCK_SH):
        folder.mkdir(mode=0o700)
        keep = False
        try:
            documents = _stage_uploads(draft, invoices, ref, folder, settings)
            digest = _fingerprint(invoices, documents)
            if existing:
                return _replay(existing, digest)
            if not is_user_profile_complete(user):
                raise SubmissionError(
                    "profile_documents_failed", "Complete your profile first"
                )
            profile = _build_submission_user_info(user)
            now = datetime.now(UTC)
            documents.extend(_freeze_reports(invoices, user, profile, ref, folder, now))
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
                total_cad=sum((i.total_cad_amount for i in invoices), Decimal(0)),
                drive_parent=settings.google_drive_parent_folder_id,
                sheet_id=settings.google_sheet_id,
                sheet_tab=settings.sheet_tab_name,
            )
            with SessionLocal() as db:
                try:
                    _close_review(db, user_id, key_text, review_token, user)
                    _publish(db, batch, invoices, documents)
                except (IntegrityError, SubmissionConflictError):
                    # A concurrent request may have closed this review while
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
