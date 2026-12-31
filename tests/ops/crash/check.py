"""Exercise the member draft and submission endpoints in an isolated Compose project."""

import hashlib
import json
import os
import sys
import time
from base64 import b64decode
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import requests
from openpyxl import load_workbook

from src.core.business_time import business_time
from src.core.settings import get_settings
from src.db.models import (
    DeliveryAudit,
    DeliveryStep,
    Document,
    Receipt,
    ReceiptItem,
    Reimbursement,
)
from src.db.schema import SessionLocal, User
from src.services.accounts import hash_password
from src.services.submission_workflow import batch_folder, checksum

assert os.getenv("DATABASE_URL") == "postgresql://postgres@postgres/postgres"
assert get_settings().is_testing
ORIGIN = "http://127.0.0.1:8000"
FAKE = "http://fake:8181"
EMAIL = "synthetic@example.com"
DRAFT_ID = "a7d8cfe9-0bd4-495b-83b7-7ec3cb542133"


def remote():
    return requests.get(FAKE + "/state", timeout=3).json()


def control(command):
    requests.post(FAKE + "/" + command, timeout=3).raise_for_status()


def wait_for(condition):
    for _ in range(150):
        if condition():
            return
        time.sleep(0.1)
    raise AssertionError("Timed out awaiting delivery state")


def prepare(http):
    def purchase(vendor):
        return {
            "id": str(uuid4()),
            "vendor_name": vendor,
            "purchase_date": "2024-03-10",
            "items": [
                {
                    "id": str(uuid4()),
                    "name": "Cable",
                    "usage": "Power",
                    "price": "100.00500001",
                    "quantity": "1",
                }
            ],
        }

    local, unused, foreign = purchase("Local"), purchase(""), purchase("Foreign")
    foreign.update(
        currency="USD", total_cad_amount="145.245", us_additional_fees="2.01234567"
    )
    base = ORIGIN + "/api/drafts"
    key = base + "/" + DRAFT_ID
    http.headers.update({"If-Match": "0", "Idempotency-Key": str(uuid4())})
    result = http.put(key, json={"invoices": [local, unused, foreign]}, timeout=5)
    result.raise_for_status()
    http.headers["If-Match"] = str(result.json()["revision"])
    # Remove slot 2. The remaining receipts must be numbered 1 and 2 everywhere.
    http.headers["Idempotency-Key"] = str(uuid4())
    result = http.put(key, json={"invoices": [local, foreign]}, timeout=5)
    result.raise_for_status()
    for invoice, kind, content in (
        (local, "receipt", b"%PDF-1"),
        (foreign, "receipt", b"%PDF-3"),
        (foreign, "proof", b"%PDF-proof"),
    ):
        http.headers["If-Match"] = str(result.json()["revision"])
        http.headers["Idempotency-Key"] = str(uuid4())
        result = http.put(
            f"{key}/invoices/{invoice['id']}/attachments/{kind}",
            files={"file": (kind + ".pdf", content, "application/pdf")},
            data={
                "size": str(len(content)),
                "sha256": hashlib.sha256(content).hexdigest(),
            },
            timeout=5,
        )
        result.raise_for_status()
    http.headers["If-Match"] = str(result.json()["revision"])
    review = http.post(key + "/review", timeout=5)
    review.raise_for_status()
    assert review.json()["total"] == "245.26"
    return {"revision": review.json()["revision"], "token": review.json()["token"]}


def post(*, replay=False):
    with requests.Session() as http:

        def token(page):
            response = http.get(ORIGIN + page, timeout=5)
            response.raise_for_status()
            return response.text.split('name="csrf_token" value="')[1].split('"')[0]

        login = http.post(
            ORIGIN + "/login",
            data={
                "csrf_token": token("/login"),
                "email": EMAIL,
                "password": "LocalOnly123!",
            },
            timeout=5,
            allow_redirects=False,
        )
        assert login.status_code == 303 and login.headers["Location"] == "/home"
        http.headers["X-CSRF-Token"] = token("/dashboard")
        # Persist only the synthetic browser request across container replacement.
        request = get_settings().sessions_root / "test-request.json"
        if not replay:
            request.write_text(json.dumps(prepare(http)))
        original = json.loads(request.read_text())
        http.headers["If-Match"] = str(original["revision"])
        start = time.monotonic()
        reply = http.post(
            f"{ORIGIN}/api/drafts/{DRAFT_ID}/submit",
            json={"token": original["token"]},
            timeout=10,
        )
        reply.raise_for_status()
        ref = reply.json()["reference"]
        page = http.get(f"{ORIGIN}/success?submission_id={DRAFT_ID}", timeout=4)
        assert (
            "Claim submitted" in page.text and f"/submissions/{ref}/report" in page.text
        )
        assert "reference" not in page.text.lower()
        print(
            f"Confirmed {ref} in {time.monotonic() - start:.3f}s including confirmation GET"
        )
        return ref


def status():
    with SessionLocal() as db:
        return db.query(Reimbursement).one().status


def start():
    with SessionLocal.begin() as db:
        db.add(
            User(
                name="Original",
                email=EMAIL,
                login_email=EMAIL,
                password_hash=hash_password("LocalOnly123!"),
                enabled=True,
                personal_email="pay@example.com",
                team="Test",
                address="123 Test",
                signature_data=b64decode(
                    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+yY6kAAAAASUVORK5CYII="
                ),
                void_cheque=b"%PDF-original",
            )
        )
    ref = post()
    wait_for(lambda: remote()["blocked"])
    assert not remote()["files"] and not remote()["rows"] and status() == "delivering"
    with SessionLocal.begin() as db:
        user = db.get_one(User, 1)
        user.name = "Changed"
        user.void_cheque = b"%PDF-changed"
        user.signature_data = b"changed"
        assert not db.query(DeliveryStep).count()
        assert db.query(Reimbursement).one().reference == ref
    control("release")
    wait_for(lambda: remote()["dropped"])
    print(
        f"Committed remote row {remote()['elapsed']:.3f}s after unblocking Google, then dropped acknowledgement"
    )
    with SessionLocal() as db:
        assert db.get_one(DeliveryStep, (ref, "sheet")).external_id is None
        assert len(remote()["rows"]) == 1 and status() == "delivering"


def verify(ambiguous):
    wait_for(lambda: status() == "delivered")
    with SessionLocal() as db:
        batch = db.query(Reimbursement).one()
        ref = batch.reference
        local = business_time(batch.accepted_at)
        assert (
            batch.total_cad == Decimal("245.26") and batch.profile["name"] == "Original"
        )
        invoices = db.query(Receipt).order_by(Receipt.number).all()
        assert [(i.number, i.form_number, i.purchase_date) for i in invoices] == [
            (1, 1, date(2024, 3, 10)),
            (2, 2, date(2024, 3, 10)),
        ]
        assert invoices[1].paid_cad == Decimal("145.245")
        assert [i.total_cad for i in invoices] == [Decimal("100.01"), Decimal("145.25")]
        assert invoices[1].us_additional_fees == Decimal("2.01234567")
        assert [i.unit_price for i in db.query(ReceiptItem)] == [
            Decimal("100.00500001")
        ] * 2
        files = db.query(Document).all()
        assert len(files) == 7
        folder = batch_folder(get_settings().sessions_root, ref)
        for doc in files:
            assert checksum(folder / doc.filename) == doc.sha256
        assert (folder / "void_cheque.pdf").read_bytes() == b"%PDF-original"
        assert (folder / "1_Local.pdf").read_bytes() == b"%PDF-1"
        assert (folder / "2_Foreign.pdf").read_bytes() == b"%PDF-3"
        assert (folder / "proof_of_payment_2.pdf").read_bytes() == b"%PDF-proof"
        book = load_workbook(next(folder.glob("*PurchaseRequest*.xlsx")))
        assert book.sheetnames == ["Receipt1", "Receipt2"]
        assert [s["B7"].value for s in book] == ["Local", "Foreign"]
        assert [s["F62"].value for s in book] == [100.01, 145.25]
        assert all(
            len(s._images) == 1 and s.page_setup.orientation == "portrait" for s in book
        )
        book.close()
        book = load_workbook(next(folder.glob("*ExpenseReport*.xlsx")))
        sheet = book.active
        assert sheet["F2"].value == local.strftime("%Y-%m-%d")
        assert [sheet["A6"].value, sheet["A7"].value] == [1, 2]
        assert [sheet["C6"].value, sheet["C7"].value] == ["Local", "Foreign"]
        assert [sheet["G6"].value, sheet["G7"].value] == [100.01, 145.25]
        assert sheet._images and sheet.page_setup.orientation == "landscape"
        book.close()
        state = remote()
        month, sub, *uploaded = state["files"]
        assert month["name"] == local.strftime("%B %Y")
        assert sub["name"] == f"Original - {local:%Y-%m-%d}"
        assert sub["appProperties"] == {"reimbursement": ref}
        assert sub["parents"] == [month["id"]]
        assert all(f["parents"] == [sub["id"]] for f in uploaded)
        assert sorted((f["name"], f["sha256Checksum"]) for f in uploaded) == sorted(
            (d.filename, d.sha256) for d in files if d.kind != "signature"
        )
        assert state["rows"] == [
            [
                local.strftime("%Y-%m-%d %H:%M:%S"),
                "Original",
                EMAIL,
                "123 Test",
                "pay@example.com",
                "Test",
                "$245.26",
                f"https://drive.google.com/drive/folders/{sub['id']}",
                "Finance-only",
            ]
        ]
        assert db.query(DeliveryStep).count() == 9
        assert all(step.external_id for step in db.query(DeliveryStep))
        if ambiguous:
            assert [
                a.action for a in db.query(DeliveryAudit).order_by(DeliveryAudit.id)
            ] == ["inspect", "reconcile", "resume", "reconcile", "resume"]
        print(
            "Verified one batch, one month, one folder, six uploads, one row, nine external IDs and both signed reports"
        )


if __name__ == "__main__":
    command, case = sys.argv[1:]
    if command == "start":
        start()
    elif command == "expire":
        if case == "ambiguous":
            control("hide")
        with SessionLocal.begin() as db:
            batch = db.query(Reimbursement).one()
            assert batch.status == "delivering" and batch.lease
            batch.available_at = datetime.now(UTC) - timedelta(seconds=1)
    elif command == "replay":
        wait_for(
            lambda: status() == ("needs_review" if case == "ambiguous" else "delivered")
        )
        before = remote()
        ref = post(replay=True)
        with SessionLocal() as db:
            assert ref == db.query(Reimbursement).one().reference
        assert before == remote()
    elif command == "reveal":
        assert status() == "needs_review" and len(remote()["rows"]) == 1
        control("reveal")
    elif command == "verify":
        verify(case == "ambiguous")
