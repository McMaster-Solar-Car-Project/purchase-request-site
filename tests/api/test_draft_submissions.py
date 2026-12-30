from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from src.core.assets import STATIC_ASSET_PREFIX
from src.core.settings import MAX_FORMS, MAX_ITEMS_PER_FORM
from src.db.models import Document, Receipt, ReceiptItem, Reimbursement
from src.db.schema import DraftSubmission, User
from src.routers import dashboard


def tracked_data(draft_id):
    return {"csrf_token": "test-csrf", "draft_id": draft_id, "draft_owner_id": "1"}


def test_dashboard_uses_versioned_assets_instead_of_cached_legacy_urls(site):
    client, _ = site
    client.get("/test-login/1")
    page = client.get("/dashboard")
    assert page.status_code == 200
    assert f'src="{STATIC_ASSET_PREFIX}/js/dashboard.js"' in page.text
    assert f'href="{STATIC_ASSET_PREFIX}/css/styles.css"' in page.text
    assert 'src="/static/js/dashboard.js"' not in page.text


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("signature_data", None),
        ("signature_data", b"\x89PNG"),
        ("void_cheque", b""),
        ("void_cheque", b"prefix%PDF-"),
    ],
)
def test_dashboard_requires_valid_stored_document_headers(site, column, value):
    client, sessions = site
    with sessions() as db:
        setattr(db.get(User, 1), column, value)
        db.commit()
    client.get("/test-login/1")
    page = client.get("/dashboard")
    assert "Complete your profile first" in page.text
    assert 'id="draft-fields"' not in page.text


def test_status_requires_login_and_does_not_expose_other_accounts(site):
    client, sessions = site
    draft_id = str(uuid4())
    assert client.get(f"/draft-submissions/{draft_id}").status_code == 401
    client.get("/test-login/1")
    legacy(sessions, draft_id, "succeeded")
    response = client.get(f"/draft-submissions/{draft_id}")
    assert response.json()["status"] == "succeeded"
    assert response.headers["cache-control"] == "no-store"
    client.get("/test-login/2")
    assert client.get(f"/draft-submissions/{draft_id}").json() == {
        "user_id": 2,
        "status": "not_submitted",
        "stale": False,
    }
    assert (
        client.get(f"/success?submission_id={draft_id}").headers["location"]
        == "/dashboard"
    )
    with sessions() as db:
        db.get(User, 1).email = "renamed@example.com"
        db.commit()
    client.get("/test-login/1")
    assert client.get(f"/draft-submissions/{draft_id}").json()["status"] == "succeeded"


def payload(key, price="100", content=b"%PDF-test", owner="1"):
    return {
        "data": {
            **tracked_data(key),
            "draft_owner_id": owner,
            "vendor_name_1": "Vendor",
            "purchase_date_1": "2024-02-12",
            "item_name_1_1": "Cable",
            "item_usage_1_1": "Sensors",
            "item_price_1_1": price,
            "item_quantity_1_1": "1",
        },
        "files": {"invoice_file_1": ("one.pdf", content, "application/pdf")},
    }


def legacy(sessions, key, status, age=0):
    with sessions.begin() as db:
        now = datetime.now(UTC) - timedelta(minutes=age)
        db.add(
            DraftSubmission(
                user_id=1, draft_id=key, status=status, created_at=now, updated_at=now
            )
        )


@pytest.mark.parametrize(
    ("status", "redirect"),
    [
        ("succeeded", "/success?submission_id="),
        ("processing", "/dashboard?error=submission_processing"),
        ("needs_review", "/dashboard?error=submission_needs_review"),
    ],
)
def test_legacy_receipts_block_even_stale_replays(site, status, redirect):
    client, sessions = site
    key = str(uuid4())
    client.get("/test-login/1")
    legacy(sessions, key, status, 16)
    response = client.post("/submit-all-requests", **payload(key))
    assert response.headers["location"].startswith(redirect)
    record = client.get(f"/draft-submissions/{key}").json()
    assert record["status"] == status and "accepted" not in record
    assert record["stale"] == (status == "processing")
    with sessions() as db:
        assert db.query(Reimbursement).count() == 0


def test_correct_then_retry_after_profile_change_and_conflicting_reuse(
    site, monkeypatch
):
    client, sessions = site
    client.get("/test-login/1")
    key = str(uuid4())
    activity = []
    monkeypatch.setattr(
        dashboard, "log_user_activity", lambda *args: activity.append(args)
    )
    legacy(sessions, key, "rejected")
    submit = "/submit-all-requests"
    assert (
        client.post(submit, **payload(key, "1")).headers["location"]
        == "/dashboard?error=below_minimum"
    )
    assert client.get(f"/draft-submissions/{key}").json()["status"] == "rejected"
    first = client.post(submit, **payload(key))
    ref = first.headers["x-reimbursement-reference"]
    assert first.headers["location"] == f"/success?submission_id={key}"
    with sessions.begin() as db:
        db.get(User, 1).void_cheque = None
        db.get(User, 1).name = "Changed"
    assert (
        client.post(submit, **payload(key)).headers["x-reimbursement-reference"] == ref
    )
    assert len(activity) == 1
    assert client.post(submit, **payload(key, "123")).status_code == 409
    assert client.post(submit, **payload(key, content=b"%PDF-other")).status_code == 409
    assert client.get(f"/draft-submissions/{key}").json()["status"] == "received"
    page = client.get(first.headers["location"])
    assert (
        ref in page.text
        and f'data-id="{key}"' in page.text
        and 'data-owner="1"' in page.text
    )
    url = f"/download-excel?submission_id={key}"
    assert client.get(url).content.startswith(b"PK")
    with sessions() as db:
        assert db.query(Reimbursement).one().profile["name"] == "User 1"
    client.get("/test-login/2")
    assert client.get(url).status_code == 404
    assert client.get(first.headers["location"]).headers["location"] == "/dashboard"
    assert (
        client.post(submit, **payload(key, owner="2")).headers[
            "x-reimbursement-reference"
        ]
        != ref
    )


@pytest.mark.parametrize("key", ["", "wrong", None])
def test_no_untracked_post(signed_in_client, key):
    body = payload(key)
    if key is None:
        del body["data"]["draft_id"]
    assert signed_in_client.post("/submit-all-requests", **body).status_code == 400


def test_old_tab_cannot_submit_for_a_different_signed_in_user(site):
    client, sessions = site
    client.get("/test-login/2")
    draft_id = str(uuid4())
    assert (
        client.post("/submit-all-requests", data=tracked_data(draft_id)).status_code
        == 409
    )
    with sessions() as db:
        assert db.query(DraftSubmission).count() == 0


def test_full_size_batch_has_room_for_receipts_and_tracking_fields(site):
    client, sessions = site
    client.get("/test-login/1")
    data = tracked_data(str(uuid4()))
    files = {}
    for number in range(1, MAX_FORMS + 1):
        for name, value in {
            "vendor_name": "Vendor",
            "purchase_date": "2024-01-01",
            "currency": "USD",
            "subtotal_amount": "0",
            "discount_amount": "0",
            "hst_gst_amount": "0",
            "shipping_amount": "0",
            "us_subtotal": "50",
            "us_additional_fees": "0",
            "total_cad_amount": "75",
        }.items():
            data[f"{name}_{number}"] = value
        for item in range(1, MAX_ITEMS_PER_FORM + 1):
            for field, value in {
                "name": "Part",
                "usage": "Test",
                "quantity": "1",
                "price": "1",
                "total": "1",
            }.items():
                data[f"item_{field}_{number}_{item}"] = value
        for name in ("invoice_file", "proof_of_payment"):
            files[f"{name}_{number}"] = ("file.pdf", b"%PDF-test", "application/pdf")

    response = client.post("/submit-all-requests", data=data, files=files)
    assert response.headers["location"] == f"/success?submission_id={data['draft_id']}"
    with sessions() as db:
        assert db.query(Receipt).count() == 25
        assert db.query(ReceiptItem).count() == 1250
        assert db.query(Document).count() == 54
