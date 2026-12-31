"""Exercise the actual multipart endpoint in an isolated Compose project."""

import os
import sys
import time
from base64 import b64decode
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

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
from src.services.accounts import firebase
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


def post():
    with requests.Session() as http:

        def token(page):
            response = http.get(ORIGIN + page, timeout=5)
            response.raise_for_status()
            return response.text.split('name="csrf_token" value="')[1].split('"')[0]

        host = os.environ["FIREBASE_AUTH_EMULATOR_HOST"]
        assert host == "firebase:9099" and firebase().emulated
        emulator = f"http://{host}/identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key=local-only"
        response = http.post(
            emulator,
            json={
                "email": EMAIL,
                "password": "LocalOnly123!",
                "returnSecureToken": True,
            },
            timeout=5,
        )
        response.raise_for_status()
        login = http.post(
            ORIGIN + "/login",
            data={"csrf_token": token("/login")},
            headers={"Authorization": "Bearer " + response.json()["idToken"]},
            timeout=5,
            allow_redirects=False,
        )
        assert login.status_code == 204
        data = {
            "csrf_token": token("/dashboard"),
            "draft_owner_id": "1",
            "draft_id": DRAFT_ID,
            "currency_3": "USD",
            "total_cad_amount_3": "145.245",
            "us_additional_fees_3": "2.01234567",
        }
        files = {"proof_of_payment_3": ("proof.pdf", b"%PDF-proof", "application/pdf")}
        for n, vendor in [(1, "Local"), (3, "Foreign")]:
            for name, value in {
                "vendor_name": vendor,
                "purchase_date": "2024-03-10",
                "hst_gst_amount": "0",
            }.items():
                data[f"{name}_{n}"] = value
            for name, value in {
                "name": "Cable",
                "usage": "Power",
                "price": "100.00500001",
                "quantity": "1",
            }.items():
                data[f"item_{name}_{n}_1"] = value
            files[f"invoice_file_{n}"] = (
                "receipt.pdf",
                f"%PDF-{n}".encode(),
                "application/pdf",
            )
        start = time.monotonic()
        reply = http.post(
            ORIGIN + "/submit-all-requests",
            data=data,
            files=files,
            timeout=10,
            allow_redirects=False,
        )
        assert (
            reply.status_code == 303
            and reply.headers["Location"] == f"/success?submission_id={DRAFT_ID}"
        ), reply.headers
        ref = reply.headers["X-Reimbursement-Reference"]
        page = http.get(ORIGIN + reply.headers["Location"], timeout=4)
        assert ref in page.text
        print(
            f"Confirmed {ref} in {time.monotonic() - start:.3f}s including confirmation GET"
        )
        return ref


def status():
    with SessionLocal() as db:
        return db.query(Reimbursement).one().status


def start():
    api = firebase()
    assert api.emulated and os.environ["FIREBASE_PROJECT_ID"] == "demo-purchase"
    api.create_user(
        uid="purchase:1", email=EMAIL, password="LocalOnly123!", email_verified=True
    )
    api.set_custom_user_claims("purchase:1", {"purchase_member": 1})
    with SessionLocal.begin() as db:
        db.add(
            User(
                name="Original",
                email=EMAIL,
                login_email=EMAIL,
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
            (2, 3, date(2024, 3, 10)),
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
        ref = post()
        with SessionLocal() as db:
            assert ref == db.query(Reimbursement).one().reference
        assert before == remote()
    elif command == "reveal":
        assert status() == "needs_review" and len(remote()["rows"]) == 1
        control("reveal")
    elif command == "verify":
        verify(case == "ambiguous")
