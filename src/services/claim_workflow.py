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
from src.db.models import Claim, ClaimDraft, Document, LineItemRecord, ReceiptRecord
from src.db.schema import Member, SessionLocal
from src.models.claims import ClaimError, Receipt
from src.models.drafts import validated_claim
from src.models.profiles import ClaimProfile
from src.services.claim_tracking import (
    accepted_claim,
    claim_folder,
    previously_submitted,
)
from src.services.draft_files import (
    UploadBudget,
    _lock_reference,
    _sync_directory,
    _volume_lock,
    checksum,
    verified_file,
)
from src.services.profiles import (
    is_profile_complete,
    save_signature_to_file,
    save_void_cheque_to_file,
)
from src.workbooks import create_expense_report, create_purchase_request

REVIEW_POLICY = "round-final-cad-per-receipt-half-up"


def _safe_filename_component(value: str) -> str:
    # Leave space for the receipt number and extension even for long vendor names.
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    return cleaned[:120] or "file"


@dataclass(frozen=True)
class Acceptance:
    status: str
    reference: str
    created: bool = False


class DraftNotFoundError(Exception):
    """No draft with that ID belongs to this member."""


class ClaimConflictError(Exception):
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
    receipts: list[Receipt],
    ref: str,
    folder: Path,
    settings: Settings,
) -> list[Document]:
    budget = UploadBudget(
        settings.max_upload_file_bytes, settings.max_claim_upload_bytes
    )
    files = {(doc["receipt_id"], doc["kind"]): doc for doc in draft.attachments}
    documents = []
    for draft_receipt, receipt in zip(draft.receipts, receipts, strict=True):
        number = receipt.number
        vendor = _safe_filename_component(receipt.vendor_name)
        stems = {"receipt": f"{number}_{vendor}"}
        if receipt.is_usd:
            stems["proof"] = f"proof_of_payment_{number}"
        for kind, stem in stems.items():
            source = files[draft_receipt["id"], kind]
            with verified_file(draft, source).open("rb") as stream:
                path = budget.save(stream, source["name"], source["type"], folder, stem)
            doc = _document(path, ref, kind, number)
            if doc.sha256 != source["sha256"] or doc.size != source["size"]:
                raise ClaimError("missing_attachment", "Check the saved file.")
            documents.append(doc)
    return documents


def _freeze_reports(
    receipts: list[Receipt],
    member: Member,
    profile: ClaimProfile,
    ref: str,
    folder: Path,
    instant: datetime,
) -> list[Document]:
    signature = folder / "signature.png"
    cheque = folder / "void_cheque.pdf"
    if not save_signature_to_file(
        member, str(signature)
    ) or not save_void_cheque_to_file(member, str(cheque)):
        raise ClaimError(
            "profile_documents_failed", "Could not stage profile documents"
        )
    purchase = create_purchase_request(profile, receipts, folder, accepted_at=instant)
    expense = create_expense_report(profile, receipts, folder, accepted_at=instant)
    return [
        _document(signature, ref, "signature"),
        _document(cheque, ref, "cheque"),
        _document(purchase, ref, "purchase"),
        _document(expense, ref, "expense"),
    ]


def _fingerprint(receipts: list[Receipt], uploads: list[Document]) -> str:
    # Exclude the mutable profile, credentials, CSRF, and generated workbooks.
    payload = [
        [receipt.model_dump(mode="json", by_alias=True) for receipt in receipts],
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
                if db.get(Claim, ref) is None:
                    removed.append(ref)
                    if apply:
                        shutil.rmtree(path)
    return removed


def _publish(
    db: Session,
    claim: Claim,
    receipts: list[Receipt],
    documents: list[Document],
) -> None:
    ref = claim.reference
    _lock_reference(db, ref)
    db.add(claim)
    db.flush()
    db.add_all(documents)
    for receipt in receipts:
        db.add(
            ReceiptRecord(
                reference=ref,
                report_number=receipt.number,
                total_cad=receipt.total_cad_amount,
                **receipt.model_dump(exclude={"line_items"}),
            )
        )
    db.flush()
    for receipt in receipts:
        number = receipt.number
        for pos, item in enumerate(receipt.line_items, 1):
            db.add(
                LineItemRecord(
                    reference=ref, number=number, position=pos, **item.model_dump()
                )
            )
    db.flush()


def _replay(claim: Claim, digest: str) -> Acceptance:
    if claim.request_hash != digest:
        raise ClaimConflictError
    return Acceptance(claim.status, claim.reference)


def review_stamp(member: Member, draft: ClaimDraft) -> str:
    """Pin the reviewed profile, document versions and policy to one revision."""
    values = [
        REVIEW_POLICY,
        draft.member_id,
        draft.id,
        draft.revision,
        str(get_settings().minimum_total_cad_amount),
        ClaimProfile.model_validate(member).model_dump(mode="json", by_alias=True),
        hashlib.sha256(member.signature_data or b"").hexdigest(),
        hashlib.sha256(member.void_cheque or b"").hexdigest(),
    ]
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _close_review(
    db: Session, owner: int, key: str, token: str, snapshot: Member
) -> None:
    # Recheck for edits made while the workbook was being prepared.
    member = db.get(Member, owner, with_for_update=True)
    if (
        not member
        or not member.enabled
        or member.session_version != snapshot.session_version
    ):
        raise ClaimConflictError
    draft = db.get(ClaimDraft, (owner, key), with_for_update=True)
    if (
        not draft
        or draft.state != "active"
        or not token
        or token != draft.review_hash
        or token != review_stamp(snapshot, draft)
        or token != review_stamp(member, draft)
    ):
        raise ClaimConflictError
    draft.state = "submitted"
    draft.updated_at = datetime.now(UTC)
    draft.receipts = []
    draft.attachments = []


def accept_claim(
    member_id: int, key: UUID, revision: int, *, review_token: str
) -> Acceptance:
    """Accept only the saved revision that the member reviewed."""
    if not review_token:
        raise ClaimConflictError
    key_text = str(key)
    settings = get_settings()
    with SessionLocal() as db:
        draft = db.get(ClaimDraft, (member_id, key_text))
        if not draft:
            raise DraftNotFoundError
        if draft.revision != revision or draft.review_hash != review_token:
            raise ClaimConflictError
        existing = accepted_claim(db, member_id, key_text)
        if existing and draft.state == "submitted":
            return Acceptance(existing.status, existing.reference)
        if draft.state != "active" or previously_submitted(db, member_id, key_text):
            raise ClaimConflictError
        member = db.get(Member, member_id)
        if (
            not member
            or not member.enabled
            or review_stamp(member, draft) != review_token
        ):
            raise ClaimConflictError
    _, receipts = validated_claim(draft)
    ref = str(uuid4())
    root = settings.sessions_root.resolve()
    folder = claim_folder(root, ref)
    with _volume_lock(root, fcntl.LOCK_SH):
        folder.mkdir(mode=0o700)
        keep = False
        try:
            documents = _stage_uploads(draft, receipts, ref, folder, settings)
            digest = _fingerprint(receipts, documents)
            if existing:
                return _replay(existing, digest)
            if not is_profile_complete(member):
                raise ClaimError(
                    "profile_documents_failed", "Complete your profile first"
                )
            profile = ClaimProfile.model_validate(member)
            now = datetime.now(UTC)
            documents.extend(
                _freeze_reports(receipts, member, profile, ref, folder, now)
            )
            for doc in documents:
                with (folder / doc.filename).open("rb") as stream:
                    os.fsync(stream.fileno())
            _sync_directory(folder)
            _sync_directory(root)
            claim = Claim(
                reference=ref,
                member_id=member_id,
                idempotency_key=key_text,
                request_hash=digest,
                accepted_at=now,
                available_at=now,
                profile=profile.model_dump(mode="json", by_alias=True),
                total_cad=sum((i.total_cad_amount for i in receipts), Decimal(0)),
                drive_parent=settings.google_drive_parent_folder_id,
                sheet_id=settings.google_sheet_id,
                sheet_tab=settings.sheet_tab_name,
            )
            with SessionLocal() as db:
                try:
                    _close_review(db, member_id, key_text, review_token, member)
                    _publish(db, claim, receipts, documents)
                except (IntegrityError, ClaimConflictError):
                    # A concurrent request may have closed this review while
                    # this request was preparing its own copy of the reports.
                    db.rollback()
                    winner = accepted_claim(db, member_id, key_text)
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
