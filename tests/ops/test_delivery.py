"""PostgreSQL acceptance races, fencing and ambiguous remote outcomes."""

import hashlib
import os
from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from io import BytesIO
from threading import Barrier
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.util import CommandError
from openpyxl import load_workbook
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker
from starlette.datastructures import Headers, UploadFile

from src.core.business_time import business_time
from src.core.settings import get_settings
from src.db.models import Claim, DeliveryStep, Member
from src.models.drafts import DraftContents, FileSpec
from src.services import claim_workflow as workflow
from src.services import delivery, drafts
from src.services.finance import SheetRow
from tests.ops.failed_delivery import reviewed


@pytest.fixture
def queue(db, tmp_path, monkeypatch):
    command.upgrade(Config("alembic.ini"), "head")
    factory = sessionmaker(db, autoflush=False)
    for module in (delivery, workflow):
        monkeypatch.setattr(module, "SessionLocal", factory)
    monkeypatch.setattr(get_settings(), "sessions_root", tmp_path)
    with factory.begin() as session:
        session.add(
            Member(
                name="Test",
                contact_email="synthetic@example.org",
                etransfer_email="pay@example.org",
                address="Address",
                team="Team",
                enabled=True,
                signature_data=b64decode(
                    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+yY6kAAAAASUVORK5CYII="
                ),
                void_cheque=b"%PDF-cheque",
            )
        )
    return factory


def submit():
    key, token = reviewed(workflow.SessionLocal)
    return workflow.accept_claim(1, key, 2, review_token=token)


def expire(queue):
    with queue.begin() as session:
        session.query(Claim).one().available_at = datetime.now(UTC) - timedelta(
            seconds=1
        )


def run_once(remote):
    work = delivery.acquire_lease()
    assert work
    delivery.deliver(work, remote)


class Fake:
    def __init__(self, lose=0):
        self.lose = lose
        self.writes = []
        self.ids = {}

    def key(self, target):
        return (
            target.values[-1]
            if isinstance(target, SheetRow)
            else (target.parent, target.reference or target.name)
        )

    def lookup(self, target):
        return self.ids.get(self.key(target))

    def write(self, target, content):
        self.writes.append(target)
        key = self.key(target)
        assert key not in self.ids
        self.ids[key] = str(len(self.writes))
        if len(self.writes) == self.lose:
            raise OSError("lost acknowledgement")
        return self.ids[key]


def test_downgrade_waits_for_claims_that_need_the_new_worker(queue):
    config = Config("alembic.ini")
    submit()
    with pytest.raises(CommandError, match="Finish delivering"):
        command.downgrade(config, "0009_draft_retries")

    run_once(Fake())
    command.downgrade(config, "0009_draft_retries")
    with queue() as db:
        assert db.query(Claim).one().status == "delivered"


def test_two_simultaneous_acceptances_and_claims(queue, tmp_path, monkeypatch):
    key, token = reviewed(queue)
    barrier = Barrier(2)
    publish = workflow._close_review

    def simultaneous(*args):
        barrier.wait(timeout=10)
        publish(*args)

    monkeypatch.setattr(workflow, "_close_review", simultaneous)
    with ThreadPoolExecutor(2) as pool:
        results = list(
            pool.map(
                lambda _: workflow.accept_claim(1, key, 2, review_token=token),
                range(2),
            )
        )
        assert results[0].reference == results[1].reference
        assert sum(r.created for r in results) == 1
        assert len(list(tmp_path.glob("batch-*"))) == 1
        with queue() as session:
            assert session.query(Claim).one().reference == results[0].reference
            assert drafts.active(session, 1) is None
        claims = list(pool.map(lambda _: delivery.acquire_lease(), range(2)))
        assert sum(bool(c) for c in claims) == 1
    stale = next(c for c in claims if c)
    expire(queue)
    current = delivery.acquire_lease()
    assert current and current.token != stale.token
    remote = Fake()
    delivery.deliver(stale, remote)
    assert not remote.writes
    delivery.deliver(current, remote)
    with queue() as db:
        assert db.query(Claim).one().status == "delivered"


def test_lost_lease_during_network_call_cannot_advance_or_rewrite(queue):
    submit()

    class Paused(Fake):
        def write(self, target, content):
            expire(queue)
            run_once(self)
            return super().write(target, content)

    remote = Paused()
    run_once(remote)
    with queue() as db:
        assert db.query(Claim).one().status == "needs_review"
        assert db.query(DeliveryStep).one().external_id is None
    assert len(remote.writes) == 1
    assert delivery.acquire_lease() is None


@pytest.mark.parametrize("lost", [1, 2, 4, 7])
def test_partial_delivery_recovers_exact_write(queue, lost):
    submit()
    remote = Fake(lost)
    run_once(remote)
    assert len(remote.writes) == lost and delivery.acquire_lease() is None
    expire(queue)
    run_once(remote)
    with queue() as db:
        assert db.query(Claim).one().status == "delivered"
        assert db.query(DeliveryStep).count() == 7
    assert len(remote.writes) == len(remote.ids) == 7


def test_backoff_is_bounded(queue, caplog):
    receipt = submit()

    class Offline(Fake):
        def lookup(self, target):
            raise OSError("private response body")

    remote = Offline()
    for _ in range(delivery.MAX_ATTEMPTS):
        run_once(remote)
        assert delivery.acquire_lease() is None
        expire(queue)
    assert not remote.writes and delivery.acquire_lease() is None
    with queue() as db:
        assert db.query(Claim).one().status == "needs_review"
    assert caplog.text.count("Delivery retry scheduled") == delivery.MAX_ATTEMPTS - 1
    assert caplog.text.count("Delivery needs review") == 1
    assert (
        f"reference={receipt.reference} attempt={delivery.MAX_ATTEMPTS} error=OSError"
        in caplog.text
    )
    assert "private response body" not in caplog.text


def test_expired_final_lease_reports_review_once(queue, caplog):
    receipt = submit()
    with queue.begin() as db:
        job = db.query(Claim).one()
        job.attempts = delivery.MAX_ATTEMPTS
        job.status = "delivering"
    expire(queue)
    assert delivery.acquire_lease() is None
    assert delivery.acquire_lease() is None
    assert caplog.text.count("Delivery needs review") == 1
    assert receipt.reference in caplog.text and "LeaseExpired" in caplog.text


def test_database_failure_before_commit_does_not_publish(queue, tmp_path, monkeypatch):
    publish = workflow._publish

    def fail(*args):
        publish(*args)
        raise RuntimeError

    monkeypatch.setattr(workflow, "_publish", fail)
    with pytest.raises(RuntimeError):
        submit()
    assert delivery.acquire_lease() is None
    assert not list(tmp_path.glob("batch-*"))
    assert len(list(tmp_path.glob("draft-*"))) == 1


def test_commit_ack_loss_retains_referenced_files(queue, tmp_path):
    key, token = reviewed(queue)

    def interrupt(session):
        raise RuntimeError("lost commit acknowledgement")

    event.listen(queue, "after_commit", interrupt, once=True)
    with pytest.raises(RuntimeError):
        workflow.accept_claim(1, key, 2, review_token=token)
    result = workflow.accept_claim(1, key, 2, review_token=token)
    assert not result.created and result.reference
    folder = workflow.claim_folder(tmp_path, result.reference)
    os.utime(folder, (0, 0))
    assert workflow.clean_orphans(apply=True) == []
    assert (folder / "1_Vendor.pdf").read_bytes() == b"%PDF-file"


def test_corrupt_file_halts_before_upload(queue, tmp_path):
    ref = submit().reference
    assert ref
    (workflow.claim_folder(tmp_path, ref) / "1_Vendor.pdf").write_bytes(b"changed")
    remote = Fake()
    run_once(remote)
    assert len(remote.writes) == 2
    with queue() as db:
        assert db.query(Claim).one().status == "needs_review"


def test_original_toronto_month_on_delayed_retry(queue, tmp_path, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz is UTC
            return datetime(2024, 4, 1, 3, 59, 59, tzinfo=UTC)

    monkeypatch.setattr(workflow, "datetime", Clock)
    ref = submit().reference
    assert ref
    folder = workflow.claim_folder(tmp_path, ref)
    book = load_workbook(next(folder.glob("March31-2024-ExpenseReport-*.xlsx")))
    assert book.active["F2"].value == "2024-03-31"
    assert book.active["B6"].value.date().isoformat() == "2024-01-01"
    book.close()
    assert next(folder.glob("March31-2024-PurchaseRequest-*.xlsx"))
    remote = Fake(2)
    run_once(remote)
    expire(queue)
    run_once(remote)
    assert remote.writes[0].name == "March 2024"
    assert remote.writes[1].name == "Test - 2024-03-31"
    assert remote.writes[1].reference == ref
    assert remote.writes[-1].values[0] == "2024-03-31 23:59:59"


@pytest.mark.parametrize(
    ("instant", "local"),
    [
        ("2024-03-10T06:59:59+00:00", "2024-03-10T01:59:59-05:00"),
        ("2024-03-10T07:00:00+00:00", "2024-03-10T03:00:00-04:00"),
        ("2024-11-03T05:30:00+00:00", "2024-11-03T01:30:00-04:00"),
        ("2024-11-03T06:30:00+00:00", "2024-11-03T01:30:00-05:00"),
    ],
)
def test_toronto_dst(instant, local):
    assert business_time(datetime.fromisoformat(instant)).isoformat() == local


def test_parallel_claims_cannot_both_create_month(queue):
    submit()
    submit()
    first = delivery.acquire_lease()
    second = delivery.acquire_lease()
    assert first and second
    barrier = Barrier(2)

    class Simultaneous(Fake):
        def lookup(self, target):
            if (
                not isinstance(target, SheetRow)
                and target.parent == get_settings().google_drive_parent_folder_id
            ):
                barrier.wait(timeout=10)
                return None
            return super().lookup(target)

    remote = Simultaneous()
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda claim: delivery.deliver(claim, remote), [first, second]))
    with queue.begin() as db:
        assert db.query(Claim).filter_by(status="delivered").count() == 1
        db.query(Claim).filter_by(status="received").one().available_at = datetime.now(
            UTC
        ) - timedelta(seconds=1)
    available = Fake()
    available.ids = remote.ids
    available.writes = remote.writes
    run_once(available)
    with queue() as db:
        assert db.query(Claim).filter_by(status="delivered").count() == 2
        assert len(available.writes) == 13
        folders = db.query(DeliveryStep).filter_by(name="folder").all()
        assert len({step.external_id for step in folders}) == 2
        rows = [target for target in available.writes if isinstance(target, SheetRow)]
        assert len({row.values[7] for row in rows}) == 2


def test_only_one_writer_can_save_a_draft_revision(queue):
    from fastapi import HTTPException

    key = str(uuid4())
    body = DraftContents(receipts=[])
    with queue() as session:
        drafts.save(session, drafts.Write(1, key, 0, str(uuid4())), body)
    barrier = Barrier(2)

    def save(_):
        with queue() as session:
            barrier.wait(timeout=10)
            try:
                return drafts.save(
                    session, drafts.Write(1, key, 1, str(uuid4())), body
                )["revision"]
            except HTTPException as error:
                return error.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(save, range(2))) == [2, 409]


def test_overlapping_upload_retries_publish_one_revision(queue, monkeypatch):
    key, _ = reviewed(queue)
    with queue() as session:
        receipt_id = drafts.locked(session, 1, str(key), 2).receipts[0]["id"]
    content = b"%PDF-replacement"
    spec = FileSpec(
        receipt_id=receipt_id,
        kind="receipt",
        size=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
    )
    write = drafts.Write(1, str(key), 2, str(uuid4()))
    stage = drafts.stage
    barrier = Barrier(2)

    @contextmanager
    def simultaneous(*args):
        with stage(*args) as document:
            barrier.wait(timeout=10)
            yield document

    def upload(_):
        file = UploadFile(
            BytesIO(content),
            filename="receipt.pdf",
            headers=Headers({"content-type": "application/pdf"}),
        )
        with queue() as session:
            return drafts.save(session, write, spec, file)

    monkeypatch.setattr(drafts, "stage", simultaneous)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(upload, range(2))
    assert first == second and first["revision"] == 3
    assert len(first["attachments"]) == 1
    assert first["attachments"][0]["sha256"] == spec.sha256


def test_revision_race_while_generating_reports(queue, tmp_path, monkeypatch):
    key, token = reviewed(queue)
    publish = workflow._close_review

    def concurrent_publish(*args):
        with queue() as session:
            draft = drafts.locked(session, 1, str(key), 2)
            body = DraftContents.model_validate(
                {"receipts": [{**draft.receipts[0], "vendor_name": "New vendor"}]}
            )
            drafts.save(session, drafts.Write(1, str(key), 2, str(uuid4())), body)
        publish(*args)

    monkeypatch.setattr(workflow, "_close_review", concurrent_publish)
    with pytest.raises(workflow.ClaimConflictError):
        workflow.accept_claim(1, key, 2, review_token=token)
    with queue() as session:
        assert session.query(Claim).count() == 0
        active = drafts.active(session, 1)
        assert active and active.receipts[0]["vendor_name"] == "New vendor"
    assert not list(tmp_path.glob("batch-*"))


@pytest.mark.parametrize("status", ["received", "delivered"])
def test_old_claim_profile_migrates_without_changing_delivery(queue, status):
    config = Config("alembic.ini")
    submit()
    command.downgrade(config, "0010_draft_fields")
    with queue.begin() as db:
        claim = db.query(Claim).one()
        expected = claim.profile.copy()
        original = expected.copy()
        original["email"] = original.pop("contact_email")
        original["e_transfer_email"] = original.pop("etransfer_email")
        claim.profile = original
        claim.status = status
        reference = claim.reference
    command.upgrade(config, "head")
    with queue() as db:
        claim = db.get_one(Claim, reference)
        assert claim.profile == expected
        assert claim.status == status
    if status == "delivered":
        assert delivery.acquire_lease() is None
    else:
        remote = Fake()
        run_once(remote)
        (row,) = [write for write in remote.writes if isinstance(write, SheetRow)]
        assert row.values[2:5] == [
            "synthetic@example.org",
            "Address",
            "pay@example.org",
        ]


def test_conflicting_claim_addresses_stop_profile_migration(queue):
    config = Config("alembic.ini")
    submit()
    command.downgrade(config, "0010_draft_fields")
    with queue.begin() as db:
        claim = db.query(Claim).one()
        original = {**claim.profile, "email": "different@example.org"}
        claim.profile = original
    with pytest.raises(CommandError, match="Conflicting contact_email"):
        command.upgrade(config, "head")
    with queue() as db:
        assert db.query(Claim).one().profile == original
