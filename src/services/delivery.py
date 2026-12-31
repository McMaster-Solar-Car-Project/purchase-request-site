"""PostgreSQL leases and a durable write-ahead record for each remote mutation."""

import hashlib
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import BinaryIO, Protocol
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.core.business_time import business_time, stored_utc
from src.core.logging_utils import log_delivery_failure
from src.core.settings import get_settings
from src.db.models import Claim, DeliveryStep, Document
from src.db.schema import SessionLocal
from src.models.profiles import ClaimProfile
from src.services.claim_tracking import claim_folder
from src.services.finance import DriveEntry, ReviewError, SheetRow, Target

MAX_ATTEMPTS = 6
LEASE_TIME = timedelta(minutes=3)


class Remote(Protocol):
    def lookup(self, target: Target) -> str | None: ...
    def write(self, target: Target, content: BinaryIO | None) -> str: ...


class LostLeaseError(Exception):
    pass


@dataclass(frozen=True)
class DeliveryLease:
    reference: str
    token: str


def _now(db: Session) -> datetime:
    if db.get_bind().dialect.name == "postgresql":
        return db.execute(select(func.clock_timestamp())).scalar_one()
    return datetime.now(UTC)


def acquire_lease() -> DeliveryLease | None:
    with SessionLocal.begin() as db:
        now = _now(db)
        job = db.scalar(
            select(Claim)
            .where(
                Claim.status.in_(("received", "delivering")),
                Claim.available_at <= now,
            )
            .order_by(Claim.available_at, Claim.reference)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if job is None:
            return None
        if job.attempts < MAX_ATTEMPTS:
            job.status = "delivering"
            job.attempts += 1
            token = str(uuid4())
            job.lease = token
            job.available_at = now + LEASE_TIME
            return DeliveryLease(job.reference, token)
        job.status = "needs_review"
        job.lease = None
        job.last_error = "Lease expired on final attempt"
        reference, attempts = job.reference, job.attempts
    log_delivery_failure(reference, attempts, "LeaseExpired", review=True)
    return None


def _owned(db: Session, work: DeliveryLease) -> Claim:
    job = db.get(Claim, work.reference, with_for_update=True)
    now = _now(db)
    if (
        job is None
        or job.status != "delivering"
        or job.lease != work.token
        or stored_utc(job.available_at) <= now
    ):
        raise LostLeaseError
    job.available_at = now + LEASE_TIME
    return job


def _finish(work: DeliveryLease, error: Exception | None = None) -> None:
    with SessionLocal.begin() as db:
        job = _owned(db, work)
        job.lease = None
        if error is None:
            job.last_error = None
            job.status = "delivered"
            return
        attempts = job.attempts
        reason = type(error).__name__
        job.last_error = str(error) if isinstance(error, ReviewError) else reason
        review = isinstance(error, ReviewError) or attempts >= MAX_ATTEMPTS
        if review:
            job.status = "needs_review"
        else:
            job.status = "received"
            job.available_at = _now(db) + timedelta(seconds=5 * 2 ** (job.attempts - 1))
    # Report only committed transitions. Never export exception bodies or payloads.
    log_delivery_failure(work.reference, attempts, reason, review=review)


@dataclass
class Plan:
    job: Claim
    files: list[Document]
    progress: dict[str, str | None]

    @classmethod
    def load(cls, db: Session, job: Claim) -> "Plan":
        docs = list(
            db.scalars(
                select(Document)
                .filter_by(reference=job.reference)
                .order_by(Document.filename)
            )
        )
        progress = {
            s.name: s.external_id
            for s in db.scalars(select(DeliveryStep).filter_by(reference=job.reference))
        }
        return cls(job, docs, progress)

    def targets(self) -> Iterator[tuple[str, Target]]:
        job = self.job
        local = business_time(stored_utc(job.accepted_at))
        yield "month", DriveEntry(job.drive_parent, local.strftime("%B %Y"))
        month = self.progress["month"]
        if not month:
            raise ReviewError("month unresolved")
        profile = ClaimProfile.model_validate(job.profile)
        name = " ".join(profile.name.split())
        yield (
            "folder",
            DriveEntry(month, f"{name} - {local:%Y-%m-%d}", reference=job.reference),
        )
        folder = self.progress["folder"]
        if not folder:
            raise ReviewError("folder unresolved")
        for doc in self.files:
            if doc.kind != "signature":
                yield "file:" + doc.filename, DriveEntry(folder, doc.filename, doc)
        yield (
            "sheet",
            SheetRow(
                job.sheet_id,
                job.sheet_tab,
                [
                    local.strftime("%Y-%m-%d %H:%M:%S"),
                    profile.name,
                    profile.contact_email,
                    profile.address,
                    profile.etransfer_email,
                    profile.team,
                    f"${job.total_cad:.2f}",
                    f"https://drive.google.com/drive/folders/{folder}",
                ],
            ),
        )


@contextmanager
def _content(target: Target) -> Generator[BinaryIO | None]:
    if not isinstance(target, DriveEntry) or not target.document:
        yield None
        return
    doc = target.document
    folder = claim_folder(get_settings().sessions_root, doc.reference)
    path = folder / doc.filename
    if path.resolve().parent != folder or not path.is_file():
        raise ReviewError("missing private document")
    with path.open("rb") as stream:
        if (
            path.stat().st_size != doc.size
            or hashlib.file_digest(stream, "sha256").hexdigest() != doc.sha256
        ):
            raise ReviewError("private checksum mismatch")
        stream.seek(0)
        yield stream


def _record(
    work: DeliveryLease,
    name: str,
    external_id: str | None,
    month_key: str | None = None,
) -> None:
    with SessionLocal.begin() as db:
        _owned(db, work)
        step = db.get(DeliveryStep, (work.reference, name))
        if not step:
            step = DeliveryStep(
                reference=work.reference,
                name=name,
                started_at=_now(db),
                month_key=month_key,
            )
            db.add(step)
        elif not external_id or step.external_id:
            raise ReviewError("intent already exists")
        step.external_id = external_id


def _execute(
    work: DeliveryLease, remote: Remote, heartbeat: Callable[[], None] | None
) -> None:
    with SessionLocal() as db:
        plan = Plan.load(db, _owned(db, work))
    settings = get_settings()
    if (plan.job.drive_parent, plan.job.sheet_id, plan.job.sheet_tab) != (
        settings.google_drive_parent_folder_id,
        settings.google_sheet_id,
        settings.sheet_tab_name,
    ):
        raise ReviewError("Finance destination changed")
    for name, target in plan.targets():
        if plan.progress.get(name):
            continue
        if heartbeat:
            heartbeat()
        found = remote.lookup(target)
        if not found:
            if name in plan.progress:
                # Absence after an intent is not proof of failure. A stale writer
                # may even be paused between its intent commit and its HTTP call.
                raise ReviewError("unconfirmed previous write")
            month_key = None
            if name == "month" and isinstance(target, DriveEntry):
                month_key = f"{target.parent}/{target.name}"
            # The unique month_key also fences competing claims. A loser will
            # retry the lookup on its next claim without sending this mutation.
            with _content(target) as content:
                _record(work, name, None, month_key)
                found = remote.write(target, content)
            if not found:
                raise ReviewError("missing remote identifier")
        _record(work, name, found)
        plan.progress[name] = found


def deliver(
    work: DeliveryLease, remote: Remote, *, heartbeat: Callable[[], None] | None = None
) -> None:
    try:
        try:
            _execute(work, remote, heartbeat)
        except LostLeaseError:
            raise
        except Exception as exc:
            _finish(work, exc)
        else:
            _finish(work)
    except LostLeaseError:
        return
