from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from src.core.assets import STATIC_ASSET_PREFIX
from src.core.settings import MAX_LINE_ITEMS_PER_RECEIPT, MAX_RECEIPTS
from src.db.models import Claim, Document, LineItemRecord, ReceiptRecord
from src.db.schema import LegacySubmission, Member
from src.routers import drafts
from tests.claim_client import (
    BASE,
    headers,
    item,
    receipt,
    review_draft,
    save_draft,
    submit_review,
)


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
        setattr(db.get(Member, 1), column, value)
        db.commit()
    client.get("/test-login/1")
    page = client.get("/dashboard")
    assert "Complete your profile first" in page.text
    assert 'id="editor"' not in page.text


def legacy(sessions, key, status, age=0):
    with sessions.begin() as db:
        now = datetime.now(UTC) - timedelta(minutes=age)
        db.add(
            LegacySubmission(
                member_id=1, draft_id=key, status=status, created_at=now, updated_at=now
            )
        )


@pytest.mark.parametrize(
    "status", ["processing", "succeeded", "needs_review", "rejected"]
)
def test_existing_submission_protects_draft_id(site, signed_in_client, status):
    client, sessions = site
    for age in [0] if status == "rejected" else [0, 16]:
        key = str(uuid4())
        legacy(sessions, key, status, age)
        response = save_draft(client, f"{BASE}/{key}", 0, receipt())
        assert response.status_code == (200 if status == "rejected" else 409)
        with sessions() as db:
            assert db.query(Claim).count() == 0


def test_correct_then_retry_after_profile_change_and_conflicting_reuse(
    site, monkeypatch
):
    client, sessions = site
    client.get("/test-login/1")
    key = str(uuid4())
    activity = []
    monkeypatch.setattr(
        drafts, "log_member_activity", lambda *args: activity.append(args)
    )
    legacy(sessions, key, "rejected")
    purchase = receipt(line_items=[item(price="1")])
    assert review_draft(client, purchase, key=key).status_code == 422
    path = f"{BASE}/{key}"
    purchase["line_items"][0]["price"] = "120"
    assert save_draft(client, path, 2, purchase).status_code == 200
    review = client.post(path + "/review", headers=headers(3)).json()
    first = submit_review(client, review)
    ref = first.json()["reference"]
    assert review_draft(client, receipt(), key=key).status_code == 409
    with sessions.begin() as db:
        db.get(Member, 1).void_cheque = None
        db.get(Member, 1).name = "Changed"
    assert submit_review(client, review).json()["reference"] == ref
    assert len(activity) == 1
    assert submit_review(client, review | {"token": "0" * 64}).status_code == 409
    assert submit_review(client, review | {"revision": 4}).status_code == 409
    location = f"/success?draft_id={key}"
    page = client.get(location)
    url = f"/claims/{ref}/report"
    assert url in page.text and "Received" in page.text
    for html in (page.text, client.get("/claims").text):
        assert "reference" not in html.lower()
        assert ref not in html.replace(url, "")
    assert client.get(url).content.startswith(b"PK")
    with sessions() as db:
        assert db.query(Claim).one().profile["name"] == "User 1"
    client.get("/test-login/2")
    assert client.get(url).status_code == 404
    assert client.get(location).headers["location"] == "/dashboard"
    assert submit_review(client, review).status_code == 404
    # Another owner can use the same draft ID but cannot replay this review.
    other = review_draft(client, receipt(), key=key).json()
    assert submit_review(client, review).status_code == 409
    assert submit_review(client, other).json()["reference"] != ref


@pytest.mark.parametrize("key", ["", "wrong", None])
def test_no_untracked_save(signed_in_client, key):
    request_headers = headers(0)
    if key is None:
        del request_headers["Idempotency-Key"]
    else:
        request_headers["Idempotency-Key"] = key
    result = signed_in_client.put(
        f"{BASE}/{uuid4()}", json={"receipts": [receipt()]}, headers=request_headers
    )
    assert result.status_code == 422
    assert signed_in_client.get(BASE + "/current").json()["id"] is None


def test_full_size_batch_accepts_all_receipts_and_proofs(site, signed_in_client):
    client, sessions = site
    purchases = [
        receipt(
            currency="USD",
            total_cad_amount="75",
            line_items=[item(price="1") for _ in range(MAX_LINE_ITEMS_PER_RECEIPT)],
        )
        for _ in range(MAX_RECEIPTS)
    ]
    review = review_draft(client, *purchases).json()
    assert submit_review(client, review).json()["status"] == "received"
    with sessions() as db:
        assert db.query(ReceiptRecord).count() == 25
        assert db.query(LineItemRecord).count() == 1250
        assert db.query(Document).count() == 54
