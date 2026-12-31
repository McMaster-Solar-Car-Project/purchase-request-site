"""Explicitly opted-in submission to the configured Google test destinations."""

import os
from contextlib import closing

import pytest

from src.db.models import Claim
from src.services import claim_workflow, delivery
from src.services.finance import Finance
from tests.claim_client import item, receipt, review_draft, submit_review


@pytest.mark.skipif(
    os.getenv("RUN_LIVE_PIPELINE_TEST", "").strip().lower() not in {"1", "true", "yes"},
    reason="Live submission disabled",
)
def test_submit_all_requests_live_pipeline(monkeypatch, signed_in_client, site) -> None:
    settings = claim_workflow.get_settings()
    settings.require_google_settings()
    assert settings.is_testing
    review = review_draft(
        signed_in_client,
        receipt(
            vendor_name="Live Integration Vendor",
            line_items=[item(name="USB Adapter", usage="Testing")],
        ),
        files={"receipt": b"%PDF-1.4 integration test receipt"},
    )
    assert review.status_code == 200
    response = submit_review(signed_in_client, review.json())
    assert response.status_code == 200
    reference = response.json()["reference"]
    with site[1]() as db:
        assert db.get_one(Claim, reference).status == "received"
    monkeypatch.setattr(delivery, "SessionLocal", site[1])
    work = delivery.acquire_lease()
    assert work and work.reference == reference
    with closing(Finance()) as client:
        delivery.deliver(work, client)
    with site[1]() as db:
        assert db.get_one(Claim, reference).status == "delivered"
