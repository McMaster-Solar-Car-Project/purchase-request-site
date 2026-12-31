"""PostgreSQL acceptance races, fencing and ambiguous remote outcomes."""

import hashlib
import os
from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from io import BytesIO
from threading import Barrier
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from openpyxl import load_workbook
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker
from starlette.datastructures import FormData, Headers, UploadFile

from src.core.business_time import business_time
from src.core.settings import get_settings
from src.db.models import DeliveryStep, Reimbursement, User
from src.services import delivery
from src.services import submission_workflow as workflow
from src.services.finance import SheetRow


@pytest.fixture
def queue(db, tmp_path, monkeypatch):
    command.upgrade(Config("alembic.ini"), "head")
    factory = sessionmaker(db, autoflush=False)
    for module in (delivery, workflow):
        monkeypatch.setattr(module, "SessionLocal", factory)
    monkeypatch.setattr(get_settings(), "sessions_root", tmp_path)
    with factory.begin() as session:
        session.add(
            User(
                name="Test",
                email="synthetic@example.org",
                personal_email="pay@example.org",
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


def submit(key):
    file = UploadFile(
        BytesIO(b"%PDF-file"),
        filename="receipt.pdf",
        headers=Headers({"content-type": "application/pdf"}),
    )
    data = FormData(
        {
            "vendor_name_3": "Vendor",
            "invoice_file_3": file,
            "purchase_date_3": "2024-01-01",
            "item_name_3_1": "Test",
            "item_usage_3_1": "Power",
            "item_quantity_3_1": "1",
            "item_price_3_1": "150",
        }
    )
    return workflow.accept_submission(1, key, data)


def expire(queue):
    with queue.begin() as session:
        session.query(Reimbursement).one().available_at = datetime.now(UTC) - timedelta(
            seconds=1
        )


def run_once(remote):
    work = delivery.claim()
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


def test_two_simultaneous_acceptances_and_claims(queue, tmp_path, monkeypatch):
    key = uuid4()
    barrier = Barrier(2)
    publish = workflow._close_review

    def simultaneous(*args):
        barrier.wait(timeout=10)
        publish(*args)

    monkeypatch.setattr(workflow, "_close_review", simultaneous)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(submit, [key, key]))
        assert results[0].reference == results[1].reference
        assert sum(r.created for r in results) == 1
        assert len(list(tmp_path.glob("batch-*"))) == 1
        claims = list(pool.map(lambda _: delivery.claim(), range(2)))
        assert sum(bool(c) for c in claims) == 1
    stale = next(c for c in claims if c)
    expire(queue)
    current = delivery.claim()
    assert current and current.token != stale.token
    remote = Fake()
    delivery.deliver(stale, remote)
    assert not remote.writes
    delivery.deliver(current, remote)
    with queue() as db:
        assert db.query(Reimbursement).one().status == "delivered"


def test_lost_lease_during_network_call_cannot_advance_or_rewrite(queue):
    submit(uuid4())

    class Paused(Fake):
        def write(self, target, content):
            expire(queue)
            run_once(self)
            return super().write(target, content)

    remote = Paused()
    run_once(remote)
    with queue() as db:
        assert db.query(Reimbursement).one().status == "needs_review"
        assert db.query(DeliveryStep).one().external_id is None
    assert len(remote.writes) == 1
    assert delivery.claim() is None


@pytest.mark.parametrize("lost", [1, 2, 4, 7])
def test_partial_delivery_recovers_exact_write(queue, lost):
    submit(uuid4())
    remote = Fake(lost)
    run_once(remote)
    assert len(remote.writes) == lost and delivery.claim() is None
    expire(queue)
    run_once(remote)
    with queue() as db:
        assert db.query(Reimbursement).one().status == "delivered"
        assert db.query(DeliveryStep).count() == 7
    assert len(remote.writes) == len(remote.ids) == 7


def test_backoff_is_bounded(queue, caplog):
    receipt = submit(uuid4())

    class Offline(Fake):
        def lookup(self, target):
            raise OSError("private response body")

    remote = Offline()
    for _ in range(delivery.MAX_ATTEMPTS):
        run_once(remote)
        assert delivery.claim() is None
        expire(queue)
    assert not remote.writes and delivery.claim() is None
    with queue() as db:
        assert db.query(Reimbursement).one().status == "needs_review"
    assert caplog.text.count("Delivery retry scheduled") == delivery.MAX_ATTEMPTS - 1
    assert caplog.text.count("Delivery needs review") == 1
    assert (
        f"reference={receipt.reference} attempt={delivery.MAX_ATTEMPTS} error=OSError"
        in caplog.text
    )
    assert "private response body" not in caplog.text


def test_expired_final_lease_reports_review_once(queue, caplog):
    receipt = submit(uuid4())
    with queue.begin() as db:
        job = db.query(Reimbursement).one()
        job.attempts = delivery.MAX_ATTEMPTS
        job.status = "delivering"
    expire(queue)
    assert delivery.claim() is None
    assert delivery.claim() is None
    assert caplog.text.count("Delivery needs review") == 1
    assert receipt.reference in caplog.text and "LeaseExpired" in caplog.text


def test_database_failure_before_commit_does_not_publish(queue, tmp_path, monkeypatch):
    publish = workflow._publish

    def fail(*args):
        publish(*args)
        raise RuntimeError

    monkeypatch.setattr(workflow, "_publish", fail)
    with pytest.raises(RuntimeError):
        submit(uuid4())
    assert delivery.claim() is None
    assert not list(tmp_path.iterdir())


def test_commit_ack_loss_retains_referenced_files(queue, tmp_path):
    key = uuid4()

    def interrupt(session):
        raise RuntimeError("lost commit acknowledgement")

    event.listen(queue, "after_commit", interrupt, once=True)
    with pytest.raises(RuntimeError):
        submit(key)
    result = submit(key)
    assert not result.created and result.reference
    folder = workflow.batch_folder(tmp_path, result.reference)
    os.utime(folder, (0, 0))
    assert workflow.clean_orphans(apply=True) == []
    assert (folder / "1_Vendor.pdf").read_bytes() == b"%PDF-file"


def test_corrupt_file_halts_before_upload(queue, tmp_path):
    ref = submit(uuid4()).reference
    assert ref
    (workflow.batch_folder(tmp_path, ref) / "1_Vendor.pdf").write_bytes(b"changed")
    remote = Fake()
    run_once(remote)
    assert len(remote.writes) == 2
    with queue() as db:
        assert db.query(Reimbursement).one().status == "needs_review"


def test_original_toronto_month_on_delayed_retry(queue, tmp_path, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz is UTC
            return datetime(2024, 4, 1, 3, 59, 59, tzinfo=UTC)

    monkeypatch.setattr(workflow, "datetime", Clock)
    ref = submit(uuid4()).reference
    assert ref
    folder = workflow.batch_folder(tmp_path, ref)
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


def test_parallel_batches_cannot_both_create_month(queue):
    submit(uuid4())
    submit(uuid4())
    first = delivery.claim()
    second = delivery.claim()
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
        assert db.query(Reimbursement).filter_by(status="delivered").count() == 1
        db.query(Reimbursement).filter_by(status="received").one().available_at = (
            datetime.now(UTC) - timedelta(seconds=1)
        )
    available = Fake()
    available.ids = remote.ids
    available.writes = remote.writes
    run_once(available)
    with queue() as db:
        assert db.query(Reimbursement).filter_by(status="delivered").count() == 2
        assert len(available.writes) == 13
        folders = db.query(DeliveryStep).filter_by(name="folder").all()
        assert len({step.external_id for step in folders}) == 2
        rows = [target for target in available.writes if isinstance(target, SheetRow)]
        assert len({row.values[7] for row in rows}) == 2


def test_only_one_writer_can_save_a_draft_revision(queue):
    from fastapi import HTTPException

    from src.models.drafts import NewDraft
    from src.services import drafts

    key = uuid4()
    with queue() as session:
        drafts.create(session, 1, NewDraft(id=key))
    barrier = Barrier(2)

    def save(_):
        with queue() as session:
            barrier.wait(timeout=10)
            try:
                draft = drafts.locked(session, 1, str(key), 1)
                return drafts.save(session, draft)["revision"]
            except HTTPException as error:
                return error.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(save, range(2))) == [2, 409]


@pytest.mark.parametrize("edit", [True, False])
def test_revision_race_while_generating_reports(queue, tmp_path, monkeypatch, edit):
    from src.db.models import ClaimDraft
    from src.models.drafts import FileSpec, NewDraft
    from src.services import drafts
    from src.services.draft_files import submission_data

    key, invoice = uuid4(), uuid4()
    content = b"%PDF-synthetic"
    body = NewDraft.model_validate(
        {
            "id": key,
            "invoices": [
                {
                    "id": invoice,
                    "vendor_name": "Solar",
                    "purchase_date": "2024-05-01",
                    "items": [
                        {
                            "id": uuid4(),
                            "name": "Cable",
                            "usage": "testing",
                            "price": "150",
                        }
                    ],
                }
            ],
        }
    )
    spec = FileSpec(
        invoice_id=invoice,
        kind="receipt",
        size=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
    )
    file = UploadFile(
        BytesIO(content),
        filename="receipt.pdf",
        headers=Headers({"content-type": "application/pdf"}),
    )
    with queue() as session:
        drafts.create(session, 1, body)
        drafts.upload_file(session, 1, str(key), 1, spec, file)
    with queue.begin() as session:
        review = drafts.locked(session, 1, str(key), 2)
        token = workflow.review_stamp(session.get(User, 1), review)
        review.review_hash = token

    barrier = Barrier(2)
    publish = workflow._close_review

    def concurrent_publish(*args):
        if edit:
            with queue() as session:
                draft = drafts.locked(session, 1, str(key), 2)
                draft.invoices = [{**draft.invoices[0], "vendor_name": "New vendor"}]
                drafts.save(session, draft)
        else:
            barrier.wait(timeout=15)
        publish(*args)

    monkeypatch.setattr(workflow, "_close_review", concurrent_publish)

    def submit_review(_):
        with queue() as session:
            draft = session.get(ClaimDraft, (1, str(key)))
        with submission_data(draft) as data:
            return workflow.accept_submission(1, key, data, review_token=token)

    if edit:
        with pytest.raises(workflow.SubmissionConflictError):
            submit_review(0)
        with queue() as session:
            assert session.query(Reimbursement).count() == 0
            active = drafts.active(session, 1)
            assert active and active.invoices[0]["vendor_name"] == "New vendor"
        assert not list(tmp_path.glob("batch-*"))
    else:
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(submit_review, range(2)))
        assert sum(result.created for result in outcomes) == 1
        assert outcomes[0].reference == outcomes[1].reference
        assert len(list(tmp_path.glob("batch-*"))) == 1
        with queue() as session:
            assert session.query(Reimbursement).one().reference == outcomes[0].reference
            assert drafts.active(session, 1) is None
