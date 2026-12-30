import hashlib
import json
import os
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from src.core.settings import get_settings
from src.db.models import ClaimDraft, Document, DraftSubmission, Reimbursement, User
from src.services import draft_files
from src.services.submission_workflow import batch_folder

BASE = "/api/drafts"
CURRENT = BASE + "/current"
FILE = b"%PDF-synthetic"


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


def headers(revision=1):
    return {"X-CSRF-Token": "test-csrf", "If-Match": str(revision)}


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


def test_review_rechecks_revision_profile_and_immutable_files(site, signed_in_client):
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
    assert (
        client.post(
            "/submit-all-requests",
            data={
                "csrf_token": "test-csrf",
                "draft_id": first["id"],
                "draft_owner_id": "1",
            },
        ).status_code
        == 409
    )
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
    history = client.get("/submissions").text
    assert "Jan 31, 2025" in history and "$230.01 CAD" in history
    assert "void_cheque" not in history and "paid" not in history.lower()
    next(folder.glob("*PurchaseRequest*.xlsx")).write_bytes(b"corrupt")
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


def import_body():
    p = purchase()
    return {
        "owner_id": 1,
        "id": uid(),
        "invoices": [p],
        "files": [
            {
                "invoice_id": p["id"],
                "kind": "receipt",
                "size": len(FILE),
                "sha256": hashlib.sha256(FILE).hexdigest(),
            }
        ],
    }


def send_import(client, body, content=FILE):
    return client.post(
        BASE + "/import",
        headers=headers(),
        data={"manifest": json.dumps(body)},
        files={"file": ("old.pdf", content, "application/pdf")},
    )


@pytest.mark.parametrize(
    "status", ["processing", "succeeded", "needs_review", "rejected"]
)
def test_legacy_receipts_control_import(site, signed_in_client, status):
    client, sessions = site
    body = import_body()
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
    response = send_import(client, body)
    assert response.status_code == (200 if status == "rejected" else 409)


def test_import_repeating_accepted_wrong_account_and_other_active(signed_in_client):
    client = signed_in_client
    body = import_body()
    assert send_import(client, {**body, "owner_id": 2}).status_code == 403
    assert send_import(client, body, FILE[:-1]).status_code == 422
    assert client.get(CURRENT).json()["id"] is None
    response = send_import(client, body)
    assert response.status_code == 200, response.text
    assert send_import(client, body).json() == response.json()
    assert send_import(client, import_body()).status_code == 409
    assert len(client.get(CURRENT).json()["attachments"]) == 1
    url = BASE + "/" + body["id"]
    token = client.post(url + "/review", headers=headers()).json()["token"]
    assert (
        client.post(
            url + "/submit", headers=headers(), json={"token": token}
        ).status_code
        == 200
    )
    assert send_import(client, body).status_code == 409


def test_configured_minimum_and_review_limits(signed_in_client, monkeypatch):
    from decimal import Decimal

    from src.core.settings import MAX_FORMS, MAX_ITEMS_PER_FORM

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
    by_key = "/download-excel?submission_id=" + draft["id"]
    result = client.get(report)
    assert result.status_code == 200
    assert result.content == client.get(by_key).content
    assert "no-store" in result.headers["Cache-Control"]
    client.get("/test-login/2")
    for url in (report, by_key):
        assert client.get(url).status_code == 404
    client.get("/test-login/1")
    with sessions.begin() as db:
        purchase_doc = db.query(Document).filter_by(kind="purchase").one()
        cheque = db.query(Document).filter_by(filename="void_cheque.pdf").one()
        # Even a matching digest must not allow serving the wrong document.
        purchase_doc.kind, cheque.kind = cheque.kind, purchase_doc.kind
    assert client.get(report).status_code == 503
