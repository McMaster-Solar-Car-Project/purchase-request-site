import hashlib
import json
import os
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import text

from src.core.settings import MAX_LINE_ITEMS_PER_RECEIPT, MAX_RECEIPTS, get_settings
from src.db.models import (
    Claim,
    ClaimDraft,
    Document,
    Member,
    ReceiptRecord,
)
from src.main import create_app
from src.services import claim_workflow, draft_files
from src.services.claim_workflow import (
    ClaimConflictError,
    accept_claim,
    claim_folder,
)
from src.services.delivery import Plan
from src.services.finance import SheetRow
from tests.claim_client import BASE, headers, save_draft

CURRENT = BASE + "/current"
FILE = b"%PDF-synthetic"


def test_production_requires_review_even_for_fresh_keys(monkeypatch):
    monkeypatch.setattr(get_settings(), "environment", "production")
    client = TestClient(create_app(), base_url="https://localhost")
    try:
        assert client.post("/submit-all-requests").status_code == 404
        assert client.post(f"/api/drafts/{uuid4()}/submit").status_code == 403
        with pytest.raises(ClaimConflictError):
            accept_claim(1, uuid4(), 1, review_token="")
    finally:
        client.close()


def uid():
    return str(uuid4())


def purchase(price="120"):
    return {
        "id": uid(),
        "vendor_name": "Solar",
        "purchase_date": "2024-01-01",
        "line_items": [
            {
                "id": uid(),
                "quantity": "1",
                "price": price,
                "name": "Cell",
                "usage": "Power",
            }
        ],
    }


def create(client, receipt=None):
    receipt = receipt or purchase()
    key = BASE + "/" + uid()
    response = save_draft(client, key, 0, receipt)
    assert response.status_code == 200, response.text
    return key, key + "/receipts/" + receipt["id"]


def upload(
    client,
    path,
    revision=1,
    content=FILE,
    expected=None,
    kind="receipt",
    operation_id=None,
):
    return client.put(
        path + "/attachments/" + kind,
        headers=headers(revision, operation_id),
        data={
            "size": str(len(content)),
            "sha256": hashlib.sha256(expected or content).hexdigest(),
        },
        files={"file": ("test.pdf", content, "application/pdf")},
    )


def test_draft_and_claim_use_the_reviewed_fields(site, signed_in_client):
    client, sessions = site
    with sessions.begin() as db:
        db.get_one(Member, 1).contact_email = "contact@example.com"

    key, path = create(client)
    with sessions() as db:
        stored, last_write = db.execute(
            text("SELECT invoices, last_write FROM claim_drafts")
        ).one()
        receipts = json.loads(stored)
        assert receipts[0]["line_items"][0]["name"] == "Cell"
        payload = json.dumps({"receipts": receipts}, sort_keys=True).encode()
        assert json.loads(last_write)["digest"] == hashlib.sha256(payload).hexdigest()

    assert upload(client, path).status_code == 200
    with sessions() as db:
        attachments = json.loads(
            db.scalar(text("SELECT attachments FROM claim_drafts"))
        )
        assert attachments[0]["receipt_id"] == receipts[0]["id"]

    review = client.post(key + "/review", headers=headers(2)).json()
    assert review["profile"] == {
        "name": "User 1",
        "team": "Software",
        "address": "123 Main St",
        "contact_email": "contact@example.com",
        "etransfer_email": "personal@example.com",
    }
    assert review["receipts"] == receipts
    assert review["attachments"] == attachments
    response = client.post(
        key + "/submit", json={"token": review["token"]}, headers=headers(2)
    )
    ref = response.json()["reference"]
    with sessions() as db:
        claim = db.get_one(Claim, ref)
        assert claim.profile == review["profile"]
        plan = Plan(claim, [], {"month": "month", "folder": "folder"})
        row = dict(plan.targets())["sheet"]
        assert isinstance(row, SheetRow)
        assert row.values[2:5] == [
            "contact@example.com",
            "123 Main St",
            "personal@example.com",
        ]

    assert client.get("/submissions").status_code == 404
    assert client.get(f"/submissions/{ref}/report").status_code == 404
    old_link = client.get("/success?submission_id=" + review["id"])
    assert old_link.headers["location"] == "/dashboard"


def test_pending_claim_with_original_profile_still_delivers():
    claim = Claim(
        accepted_at=datetime.now(UTC),
        total_cad=Decimal("100"),
        profile={
            "name": "Test Member",
            "team": "Software",
            "address": "Original address",
            "email": "contact@example.com",
            "e_transfer_email": "pay@example.com",
        },
    )
    plan = Plan(claim, [], {"month": "month", "folder": "folder"})
    row = dict(plan.targets())["sheet"]
    assert isinstance(row, SheetRow)
    assert row.values[2:5] == [
        "contact@example.com",
        "Original address",
        "pay@example.com",
    ]


def test_revision_csrf_stale_and_item_lifecycle(signed_in_client):
    client = signed_in_client
    assert client.put(f"{BASE}/{uid()}", json={"receipts": []}).status_code == 403
    key, path = create(client, {"id": uid(), "line_items": [{"id": uid()}]})
    snapshot = client.get(CURRENT).json()
    assert snapshot["revision"] == 1 and not snapshot["ready"]
    assert "vendor_name" in next(iter(snapshot["previews"].values()))["errors"]
    assert client.delete(key, headers={"X-CSRF-Token": "test-csrf"}).status_code == 428
    assert client.delete(key, headers={"If-Match": "1"}).status_code == 403
    item = {"id": uid(), "price": "1.200025e2"}
    receipt = snapshot["receipts"][0]
    items = receipt["line_items"]
    items.append(item)
    assert save_draft(client, key, 1, receipt).json()["revision"] == 2
    assert save_draft(client, key, 1).status_code == 409
    item.update(quantity="2.0")
    assert save_draft(client, key, 2, receipt).json()["revision"] == 3
    items.pop()
    assert save_draft(client, key, 3, receipt).json()["revision"] == 4
    items.clear()
    assert save_draft(client, key, 4, receipt).status_code == 422
    assert client.delete(key, headers=headers(4)).status_code == 200
    assert client.get(CURRENT).json()["id"] is None
    assert client.delete(key, headers=headers(4)).status_code == 409


def test_only_the_latest_exact_write_can_be_replayed(signed_in_client):
    client = signed_in_client
    key = f"{BASE}/{uid()}"
    receipt = purchase()
    first, edit = uid(), uid()
    created = save_draft(client, key, 0, receipt, operation_id=first).json()
    assert created["last_operation_id"] == first
    assert save_draft(client, key, 0, receipt, operation_id=first).json() == created
    assert save_draft(client, key, 0, receipt).status_code == 409
    changed = receipt | {"vendor_name": "New shop"}
    assert save_draft(client, key, 0, changed, operation_id=first).status_code == 409
    updated = save_draft(client, key, 1, changed, operation_id=edit).json()
    assert updated["revision"] == 2
    assert save_draft(client, key, 1, changed, operation_id=edit).json() == updated
    assert save_draft(client, key, 0, receipt, operation_id=first).status_code == 409
    assert save_draft(client, key, 2, changed, operation_id=edit).status_code == 409
    assert client.get(CURRENT).json()["last_operation_id"] == edit
    discard = headers(2)
    assert client.delete(key, headers=discard).json()["id"] is None
    assert client.delete(key, headers=discard).json()["id"] is None
    assert save_draft(client, key, 0, receipt).status_code == 409
    create(client)
    assert client.delete(key, headers=discard).status_code == 409


def test_replacing_receipts_preserves_only_their_own_saved_files(signed_in_client):
    client = signed_in_client
    one, two = purchase(), purchase()
    key, path = create(client, one)
    assert save_draft(client, key, 1, one, two).status_code == 200
    op = uid()
    saved = upload(client, path, 2, operation_id=op).json()
    assert upload(client, path, 2, operation_id=op).json() == saved
    assert upload(client, path, 2, b"%PDF-other", operation_id=op).status_code == 409
    second = key + "/receipts/" + two["id"]
    uploaded = upload(client, second, 3).json()
    files = uploaded["attachments"]
    assert len(files) == 2
    assert save_draft(client, key, 4, two, one).json()["attachments"] == files
    assert save_draft(client, key, 5, two).json()["attachments"] == files[1:]
    assert client.get(key + "/files/" + files[0]["id"]).status_code == 404
    assert save_draft(client, key, 6, one, two).json()["attachments"] == files[1:]
    remove = headers(7)
    for _ in range(2):
        result = client.delete(second + "/attachments/receipt", headers=remove).json()
        assert result["revision"] == 8 and not result["attachments"]


def test_replace_requires_explicit_valid_receipts_and_server_owned_files(
    signed_in_client,
):
    client = signed_in_client
    first = purchase()
    key, path = create(client, first)
    saved = upload(client, path).json()
    row = first["line_items"][0]
    for payload in (
        {},
        {"receipts": [first, first]},
        {"receipts": [first | {"line_items": [row, row]}]},
        {"receipts": [], "attachments": saved["attachments"]},
    ):
        assert client.put(key, json=payload, headers=headers(2)).status_code == 422
    assert client.get(CURRENT).json()["attachments"] == saved["attachments"]
    assert save_draft(client, key, 2).json()["attachments"] == []


def test_upload_integrity_replace_limits_and_sweep(site, signed_in_client, monkeypatch):
    client, sessions = site
    monkeypatch.setattr(draft_files, "SessionLocal", sessions)
    key, path = create(client)
    monkeypatch.setattr(get_settings(), "max_upload_file_bytes", len(FILE))
    monkeypatch.setattr(get_settings(), "max_claim_upload_bytes", len(FILE))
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
        patch.setattr(get_settings(), "max_claim_upload_bytes", len(FILE) - 1)
        assert send().status_code == 422
    assert client.get(CURRENT).json()["attachments"] == state["attachments"]
    assert not list(get_settings().sessions_root.glob("batch-*"))
    with sessions() as db:
        assert db.query(Claim).count() == 0
    assert send().json()["status"] == "received"


def test_cad_claim_excludes_retained_usd_proof(site, signed_in_client):
    client, sessions = site
    key, path = create(
        client, purchase() | {"currency": "USD", "total_cad_amount": "180"}
    )
    upload(client, path)
    state = upload(client, path, 2, kind="proof").json()
    cad = state["receipts"][0] | {"currency": "CAD"}
    assert save_draft(client, key, 3, cad).status_code == 200
    review = client.post(key + "/review", headers=headers(4)).json()
    assert review["total"] == "120.00"
    response = client.post(
        key + "/submit", headers=headers(4), json={"token": review["token"]}
    )
    assert response.json()["status"] == "received"
    with sessions() as db:
        assert db.query(Document).filter_by(kind="proof").count() == 0
        assert db.query(ReceiptRecord).one().total_cad == Decimal("120.00")


def test_owner_isolation_on_every_draft_path(site, signed_in_client):
    client, _ = site
    key, path = create(client)
    data = upload(client, path).json()
    file = data["attachments"][0]["id"]
    token = client.post(key + "/review", headers=headers(2)).json()["token"]
    other = data["receipts"][0]
    client.get("/test-login/2")
    assert client.get(CURRENT).json()["id"] is None
    assert client.get(key + "/files/" + file).status_code == 404
    assert upload(client, path, 2).status_code == 404
    for verb, endpoint, payload in [
        ("PUT", key, {"receipts": [other]}),
        ("DELETE", key, None),
        ("DELETE", path + "/attachments/receipt", None),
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
    original = first["receipts"][0]
    original["line_items"][0].update(quantity="2.0", price="1.200025e2")
    original["discount_amount"] = "1e1"
    assert save_draft(client, key, 2, original).json()["total"] == "230.01"

    def send(body, rev=3):
        return client.post(
            key + "/submit", json={"token": body["token"]}, headers=headers(rev)
        )

    assert send(first, 2).status_code == 409
    assert send(first).status_code == 409
    second = client.post(review, headers=headers(3)).json()
    with sessions.begin() as db:
        db.get(Member, 1).void_cheque = b"%PDF-changed"
    assert send(second).status_code == 409
    assert client.post("/submit-all-requests").status_code == 404
    third = client.post(review, headers=headers(3)).json()
    result = send(third).json()
    assert send(third).json() == result
    assert client.get(CURRENT).json()["id"] is None
    ref = result["reference"]
    folder = claim_folder(get_settings().sessions_root, ref)
    assert (folder / "void_cheque.pdf").read_bytes() == b"%PDF-changed"
    assert (
        client.get(key + "/files/" + state["attachments"][0]["id"]).status_code == 404
    )
    assert upload(client, path, 3, b"%PDF-evil").status_code == 409
    assert (folder / "1_Solar.pdf").read_bytes() == FILE
    report = f"/claims/{ref}/report"
    assert client.get(report).content.startswith(b"PK")
    with sessions.begin() as db:
        claim = db.query(Claim).one()
        claim.accepted_at = datetime(2025, 2, 1, 3, 0, tzinfo=UTC)
        assert db.query(ClaimDraft).one().state == "submitted"
    path = next(folder.glob("*PurchaseRequest*.xlsx"))
    with monkeypatch.context() as patch:
        patch.setattr(
            type(path), "read_bytes", lambda *_: pytest.fail("unexpected read")
        )
        history = client.get("/claims").text
        assert report in history
    assert "Jan 31, 2025" in history and "$230.01 CAD" in history
    assert "void_cheque" not in history and "paid" not in history.lower()
    path.write_bytes(b"x" * path.stat().st_size)
    assert client.get(report).status_code == 503
    path.write_bytes(b"corrupt")
    assert "Report unavailable" in client.get("/claims").text
    assert client.get(report).status_code == 503
    with sessions.begin() as db:
        db.query(Document).filter_by(kind="purchase").delete()
    assert client.get(report).status_code == 202
    assert "Report pending" in client.get("/claims").text
    with sessions.begin() as db:
        db.query(Claim).one().status = "needs_review"
    history = client.get("/claims").text
    assert "Needs review" in history and "Do not resubmit" in history
    assert "reference" not in history.lower()
    unavailable = client.get(report)
    assert unavailable.status_code == 503
    assert "reference" not in unavailable.text.lower()


def test_payable_rounds_each_receipt_once_across_outputs(site, signed_in_client):
    client, sessions = site
    cad = purchase("50.002")
    cad["line_items"][0]["quantity"] = "2"
    cad.update(discount_amount="0.003", hst_gst_amount="0.002", shipping_amount="0.002")
    usd = purchase("80.123") | {
        "currency": "USD",
        "us_additional_fees": "0.00000001",
        "total_cad_amount": "100.005",
    }
    key, path = create(client, cad)
    assert upload(client, path).status_code == 200
    assert save_draft(client, key, 2, cad, usd).status_code == 200
    foreign = key + "/receipts/" + usd["id"]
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
    assert "$200.02 CAD" in client.get("/success?draft_id=" + review["id"]).text
    assert "$200.02 CAD" in client.get("/claims").text
    with sessions() as db:
        claim = db.get_one(Claim, ref)
        assert claim.total_cad == Decimal("200.02")
        receipts = db.query(ReceiptRecord).order_by(ReceiptRecord.number).all()
        assert [r.total_cad for r in receipts] == [Decimal("100.01")] * 2
        assert receipts[1].paid_cad == Decimal("100.005")
        plan = Plan.load(db, claim)
        plan.progress.update(month="month", folder="folder")
        row = dict(plan.targets())["sheet"]
        assert isinstance(row, SheetRow) and row.values[6] == "$200.02"
    folder = claim_folder(get_settings().sessions_root, ref)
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
        previous.setattr(claim_workflow, "REVIEW_POLICY", "previous")
        old = client.post(key + "/review", headers=headers(2)).json()
    response = client.post(
        key + "/submit", headers=headers(2), json={"token": old["token"]}
    )
    assert response.status_code == 409
    new = client.post(key + "/review", headers=headers(2)).json()
    assert new["token"] != old["token"]
    assert new["receipts"] == old["receipts"]


def test_configured_minimum_and_review_limits(signed_in_client, monkeypatch):
    client = signed_in_client
    monkeypatch.setattr(get_settings(), "minimum_total_cad_amount", Decimal("300"))
    receipt = purchase("4")
    receipt["line_items"] = [
        {**receipt["line_items"][0], "id": uid()}
        for _ in range(MAX_LINE_ITEMS_PER_RECEIPT)
    ]
    key, path = create(client, receipt)
    snapshot = upload(client, path).json()
    assert snapshot["total"] == "200.00"
    assert snapshot["remaining"] == "100.00"
    assert client.post(key + "/review", headers=headers(2)).status_code == 422
    too_many_items = receipt | {"line_items": [*receipt["line_items"], {"id": uid()}]}
    assert save_draft(client, key, 2, too_many_items).status_code == 422
    full = [receipt, *(purchase() for _ in range(MAX_RECEIPTS - 1))]
    assert save_draft(client, key, 2, *full).status_code == 200
    assert save_draft(client, key, 3, *full, purchase()).status_code == 422
    assert len(client.get(CURRENT).json()["receipts"]) == MAX_RECEIPTS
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
    report = f"/claims/{result['reference']}/report"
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
