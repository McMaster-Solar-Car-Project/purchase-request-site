import hashlib
import os
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from src.core.settings import MAX_FORMS, MAX_ITEMS_PER_FORM, get_settings
from src.db.models import (
    ClaimDraft,
    Document,
    DraftSubmission,
    Receipt,
    Reimbursement,
    User,
)
from src.main import create_app
from src.services import draft_files, submission_workflow
from src.services.delivery import Plan
from src.services.finance import SheetRow
from src.services.submission_workflow import (
    SubmissionConflictError,
    accept_submission,
    batch_folder,
)
from tests.claim_client import BASE, headers

CURRENT = BASE + "/current"
FILE = b"%PDF-synthetic"


def test_production_requires_review_even_for_fresh_keys(monkeypatch):
    monkeypatch.setattr(get_settings(), "environment", "production")
    client = TestClient(create_app(), base_url="https://localhost")
    try:
        assert client.post("/submit-all-requests").status_code == 404
        assert client.post(f"/api/drafts/{uuid4()}/submit").status_code == 403
        with pytest.raises(SubmissionConflictError):
            accept_submission(1, uuid4(), 1, review_token="")
    finally:
        client.close()


def uid():
    return str(uuid4())


def purchase(price="120"):
    return {
        "id": uid(),
        "vendor_name": "Solar",
        "purchase_date": "2024-01-01",
        "items": [
            {
                "id": uid(),
                "quantity": "1",
                "price": price,
                "name": "Cell",
                "usage": "Power",
            }
        ],
    }


def create(client, invoice=None):
    body = {"id": uid(), "invoices": [invoice or purchase()]}
    response = client.post(BASE, json=body, headers=headers())
    assert response.status_code == 200, response.text
    key = BASE + "/" + body["id"]
    return key, key + "/invoices/" + body["invoices"][0]["id"]


def upload(client, path, revision=1, content=FILE, expected=None, kind="receipt"):
    return client.put(
        path + "/attachments/" + kind,
        headers=headers(revision),
        data={
            "size": str(len(content)),
            "sha256": hashlib.sha256(expected or content).hexdigest(),
        },
        files={"file": ("test.pdf", content, "application/pdf")},
    )


def test_revision_csrf_stale_and_item_lifecycle(signed_in_client):
    client = signed_in_client
    assert client.post(BASE, json={"id": uid()}).status_code == 403
    key, path = create(client, {"id": uid(), "items": [{"id": uid()}]})
    snapshot = client.get(CURRENT).json()
    assert snapshot["revision"] == 1 and not snapshot["ready"]
    assert "vendor_name" in next(iter(snapshot["previews"].values()))["errors"]
    assert client.delete(key, headers={"X-CSRF-Token": "test-csrf"}).status_code == 428
    assert client.delete(key, headers={"If-Match": "1"}).status_code == 403
    item = {"id": uid(), "price": "1.200025e2"}
    items = path + "/items"
    assert client.post(items, json=item, headers=headers()).json()["revision"] == 2
    assert client.delete(path, headers=headers()).status_code == 409
    url = items + "/" + item["id"]
    item.update(quantity="2.0")
    assert client.put(url, json=item, headers=headers(2)).json()["revision"] == 3
    assert client.delete(url, headers=headers(3)).json()["revision"] == 4
    row = snapshot["invoices"][0]["items"][0]["id"]
    assert client.delete(items + "/" + row, headers=headers(4)).status_code == 422
    assert client.delete(key, headers=headers(4)).status_code == 200
    assert client.get(CURRENT).json()["id"] is None
    assert client.delete(key, headers=headers(4)).status_code == 409


def test_upload_integrity_replace_limits_and_sweep(site, signed_in_client, monkeypatch):
    client, sessions = site
    monkeypatch.setattr(draft_files, "SessionLocal", sessions)
    key, path = create(client)
    monkeypatch.setattr(get_settings(), "max_upload_file_bytes", len(FILE))
    monkeypatch.setattr(get_settings(), "max_submission_upload_bytes", len(FILE))
    first = upload(client, path).json()
    old = first["attachments"][0]
    url = key + "/files/" + old["id"]
    assert client.get(url).content == FILE
    for content, digest in [(FILE + b"x", None), (b"fake", None), (b"%PDF-cut", FILE)]:
        assert upload(client, path, 2, content, digest).status_code == 422
    assert upload(client, path, 2, kind="proof").status_code == 422
    assert upload(client, path, 1, b"%PDF-v2").status_code == 409
    assert client.get(url).content == FILE
    assert client.get(CURRENT).json()["revision"] == 2
    other = upload(client, path, 2, b"%PDF-new").json()
    assert client.get(url).status_code == 404
    new = key + "/files/" + other["attachments"][0]["id"]
    assert client.get(new).content == b"%PDF-new"
    for file in draft_files.directory(1, first["id"]).iterdir():
        os.utime(file, (0, 0))
    assert draft_files.sweep() > 0
    assert draft_files.sweep(apply=True) > 0
    assert client.get(new).content == b"%PDF-new"
    assert (
        client.delete(path + "/attachments/receipt", headers=headers(3)).status_code
        == 200
    )
    assert not client.get(CURRENT).json()["ready"]
    assert draft_files.sweep(apply=True) == 1


def test_acceptance_rechecks_saved_files_and_limits(
    site, signed_in_client, monkeypatch
):
    client, sessions = site
    key, path = create(client)
    state = upload(client, path).json()
    review = client.post(key + "/review", headers=headers(2)).json()
    receipt = next(draft_files.directory(1, state["id"]).glob("*.pdf"))

    def send():
        return client.post(
            key + "/submit", headers=headers(2), json={"token": review["token"]}
        )

    receipt.write_bytes(FILE[:-1] + b"x")
    assert send().status_code == 422
    assert client.post(key + "/review", headers=headers(2)).status_code == 422
    receipt.write_bytes(FILE)
    with monkeypatch.context() as patch:
        patch.setattr(get_settings(), "max_submission_upload_bytes", len(FILE) - 1)
        assert send().status_code == 422
    assert client.get(CURRENT).json()["attachments"] == state["attachments"]
    assert not list(get_settings().sessions_root.glob("batch-*"))
    with sessions() as db:
        assert db.query(Reimbursement).count() == 0
    assert send().json()["status"] == "received"


def test_cad_claim_excludes_retained_usd_proof(site, signed_in_client):
    client, sessions = site
    key, path = create(
        client, purchase() | {"currency": "USD", "total_cad_amount": "180"}
    )
    upload(client, path)
    state = upload(client, path, 2, kind="proof").json()
    cad = state["invoices"][0] | {"currency": "CAD"}
    assert client.put(path, json=cad, headers=headers(3)).status_code == 200
    review = client.post(key + "/review", headers=headers(4)).json()
    assert review["total"] == "120.00"
    response = client.post(
        key + "/submit", headers=headers(4), json={"token": review["token"]}
    )
    assert response.json()["status"] == "received"
    with sessions() as db:
        assert db.query(Document).filter_by(kind="proof").count() == 0
        assert db.query(Receipt).one().total_cad == Decimal("120.00")


def test_owner_isolation_on_every_draft_path(site, signed_in_client):
    client, _ = site
    key, path = create(client)
    data = upload(client, path).json()
    file = data["attachments"][0]["id"]
    token = client.post(key + "/review", headers=headers(2)).json()["token"]
    other = data["invoices"][0]
    client.get("/test-login/2")
    assert client.get(CURRENT).json()["id"] is None
    assert client.get(key + "/files/" + file).status_code == 404
    assert upload(client, path, 2).status_code == 404
    for verb, endpoint, payload in [
        ("POST", key + "/invoices", purchase()),
        ("DELETE", key, None),
        ("PUT", path, other),
        ("DELETE", path, None),
        ("DELETE", path + "/attachments/receipt", None),
        ("POST", path + "/items", {"id": uid()}),
        ("DELETE", path + "/items/" + other["items"][0]["id"], None),
        ("POST", key + "/review", None),
        ("POST", key + "/submit", {"token": token}),
    ]:
        assert (
            client.request(verb, endpoint, json=payload, headers=headers(2)).status_code
            == 404
        )
    client.get("/test-login/1")
    assert client.get(CURRENT).json()["revision"] == 2


def test_review_rechecks_revision_profile_and_immutable_files(
    site, signed_in_client, monkeypatch
):
    client, sessions = site
    key, path = create(client)
    state = upload(client, path).json()
    review = key + "/review"
    first = client.post(review, headers=headers(2)).json()
    assert first["total"] == "120.00"
    original = first["invoices"][0]
    original["items"][0].update(quantity="2.0", price="1.200025e2")
    original["discount_amount"] = "1e1"
    assert (
        client.put(path, json=original, headers=headers(2)).json()["total"] == "230.01"
    )

    def send(body, rev=3):
        return client.post(
            key + "/submit", json={"token": body["token"]}, headers=headers(rev)
        )

    assert send(first, 2).status_code == 409
    assert send(first).status_code == 409
    second = client.post(review, headers=headers(3)).json()
    with sessions.begin() as db:
        db.get(User, 1).void_cheque = b"%PDF-changed"
    assert send(second).status_code == 409
    assert client.post("/submit-all-requests").status_code == 404
    third = client.post(review, headers=headers(3)).json()
    result = send(third).json()
    assert send(third).json() == result
    assert client.get(CURRENT).json()["id"] is None
    ref = result["reference"]
    folder = batch_folder(get_settings().sessions_root, ref)
    assert (folder / "void_cheque.pdf").read_bytes() == b"%PDF-changed"
    assert (
        client.get(key + "/files/" + state["attachments"][0]["id"]).status_code == 404
    )
    assert upload(client, path, 3, b"%PDF-evil").status_code == 409
    assert (folder / "1_Solar.pdf").read_bytes() == FILE
    report = f"/submissions/{ref}/report"
    assert client.get(report).content.startswith(b"PK")
    with sessions.begin() as db:
        claim = db.query(Reimbursement).one()
        claim.accepted_at = datetime(2025, 2, 1, 3, 0, tzinfo=UTC)
        assert db.query(ClaimDraft).one().state == "submitted"
    path = next(folder.glob("*PurchaseRequest*.xlsx"))
    with monkeypatch.context() as patch:
        patch.setattr(
            type(path), "read_bytes", lambda *_: pytest.fail("unexpected read")
        )
        history = client.get("/submissions").text
        assert report in history
    assert "Jan 31, 2025" in history and "$230.01 CAD" in history
    assert "void_cheque" not in history and "paid" not in history.lower()
    path.write_bytes(b"x" * path.stat().st_size)
    assert client.get(report).status_code == 503
    path.write_bytes(b"corrupt")
    assert "Report unavailable" in client.get("/submissions").text
    assert client.get(report).status_code == 503
    with sessions.begin() as db:
        db.query(Document).filter_by(kind="purchase").delete()
    assert client.get(report).status_code == 202
    assert "Report pending" in client.get("/submissions").text
    with sessions.begin() as db:
        db.query(Reimbursement).one().status = "needs_review"
    assert "Needs review" in client.get("/submissions").text
    assert client.get(report).status_code == 503


@pytest.mark.parametrize(
    "status", ["processing", "succeeded", "needs_review", "rejected"]
)
def test_existing_submission_protects_draft_id(site, signed_in_client, status):
    client, sessions = site
    body = {"id": uid(), "invoices": [purchase()]}
    with sessions.begin() as db:
        now = datetime.now(UTC)
        db.add(
            DraftSubmission(
                user_id=1,
                draft_id=body["id"],
                status=status,
                created_at=now,
                updated_at=now,
            )
        )
    response = client.post(BASE, json=body, headers=headers())
    assert response.status_code == (200 if status == "rejected" else 409)


def test_payable_rounds_each_receipt_once_across_outputs(site, signed_in_client):
    client, sessions = site
    cad = purchase("50.002")
    cad["items"][0]["quantity"] = "2"
    cad.update(discount_amount="0.003", hst_gst_amount="0.002", shipping_amount="0.002")
    usd = purchase("80.123") | {
        "currency": "USD",
        "us_additional_fees": "0.00000001",
        "total_cad_amount": "100.005",
    }
    key, path = create(client, cad)
    assert upload(client, path).status_code == 200
    assert (
        client.post(key + "/invoices", json=usd, headers=headers(2)).status_code == 200
    )
    foreign = key + "/invoices/" + usd["id"]
    assert upload(client, foreign, 3).status_code == 200
    saved = upload(client, foreign, 4, kind="proof").json()
    review = client.post(key + "/review", headers=headers(5)).json()
    assert saved["total"] == review["total"] == "200.02"
    assert review["previews"][cad["id"]]["subtotal"] == "100.004"
    assert [p["amount"] for p in review["previews"].values()] == ["100.01", "100.01"]
    result = client.post(
        key + "/submit", headers=headers(5), json={"token": review["token"]}
    )
    ref = result.json()["reference"]
    assert "$200.02 CAD" in client.get("/success?submission_id=" + review["id"]).text
    assert "$200.02 CAD" in client.get("/submissions").text
    with sessions() as db:
        batch = db.get_one(Reimbursement, ref)
        assert batch.total_cad == Decimal("200.02")
        receipts = db.query(Receipt).order_by(Receipt.number).all()
        assert [r.total_cad for r in receipts] == [Decimal("100.01")] * 2
        assert receipts[1].paid_cad == Decimal("100.005")
        plan = Plan.load(db, batch)
        plan.progress.update(month="month", folder="folder")
        row = dict(plan.targets())["sheet"]
        assert isinstance(row, SheetRow) and row.values[6] == "$200.02"
    folder = batch_folder(get_settings().sessions_root, ref)
    with closing(load_workbook(next(folder.glob("*PurchaseRequest*.xlsx")))) as book:
        assert [s["F62"].value for s in book] == [100.01, 100.01]
        assert book["Receipt2"]["F61"].value == 80.12300001
    with closing(load_workbook(next(folder.glob("*ExpenseReport*.xlsx")))) as book:
        assert [book.active[c].value for c in ("G6", "G7")] == [100.01, 100.01]
        assert book.active["E7"].value == pytest.approx(100.005 / 80.12300001)


def test_old_rounding_policy_requires_new_review(signed_in_client, monkeypatch):
    client = signed_in_client
    key, path = create(client, purchase("100.005"))
    assert upload(client, path).status_code == 200
    with monkeypatch.context() as previous:
        previous.setattr(submission_workflow, "REVIEW_POLICY", "previous")
        old = client.post(key + "/review", headers=headers(2)).json()
    response = client.post(
        key + "/submit", headers=headers(2), json={"token": old["token"]}
    )
    assert response.status_code == 409
    new = client.post(key + "/review", headers=headers(2)).json()
    assert new["token"] != old["token"]
    assert new["invoices"] == old["invoices"]


def test_configured_minimum_and_review_limits(signed_in_client, monkeypatch):
    client = signed_in_client
    monkeypatch.setattr(get_settings(), "minimum_total_cad_amount", Decimal("300"))
    invoice = purchase("4")
    invoice["items"] = [
        {**invoice["items"][0], "id": uid()} for _ in range(MAX_ITEMS_PER_FORM)
    ]
    key, path = create(client, invoice)
    snapshot = upload(client, path).json()
    assert snapshot["total"] == "200.00"
    assert snapshot["remaining"] == "100.00"
    assert client.post(key + "/review", headers=headers(2)).status_code == 422
    assert (
        client.post(path + "/items", json={"id": uid()}, headers=headers(2)).status_code
        == 422
    )
    for i in range(1, MAX_FORMS):
        response = client.post(
            key + "/invoices", json=purchase(), headers=headers(i + 1)
        )
        assert response.status_code == 200
    assert len(client.get(CURRENT).json()["invoices"]) == MAX_FORMS
    assert (
        client.post(
            key + "/invoices", json=purchase(), headers=headers(MAX_FORMS + 1)
        ).status_code
        == 422
    )
    assert not client.get(CURRENT).json()["ready"]


def test_draft_cleanup_after_submission_preserves_verified_report(
    site, signed_in_client, monkeypatch
):
    client, sessions = site
    monkeypatch.setattr(draft_files, "SessionLocal", sessions)
    key, path = create(client)
    draft = upload(client, path).json()
    review = client.post(key + "/review", headers=headers(2)).json()
    result = client.post(
        key + "/submit", json={"token": review["token"]}, headers=headers(2)
    ).json()
    folder = draft_files.directory(1, draft["id"])
    for entry in folder.iterdir():
        os.utime(entry, (0, 0))
    unknown = folder / "legacy.pdf"
    unknown.write_bytes(b"%PDF-other")
    os.utime(unknown, (0, 0))
    assert draft_files.sweep(apply=True) == 1
    assert unknown.exists()
    assert draft_files.sweep(apply=True) == 0
    report = f"/submissions/{result['reference']}/report"
    result = client.get(report)
    assert result.status_code == 200
    assert result.content.startswith(b"PK")
    assert "no-store" in result.headers["Cache-Control"]
    client.get("/test-login/2")
    assert client.get(report).status_code == 404
    client.get("/test-login/1")
    with sessions.begin() as db:
        purchase_doc = db.query(Document).filter_by(kind="purchase").one()
        cheque = db.query(Document).filter_by(filename="void_cheque.pdf").one()
        # Even a matching digest must not allow serving the wrong document.
        purchase_doc.kind, cheque.kind = cheque.kind, purchase_doc.kind
    assert client.get(report).status_code == 503
