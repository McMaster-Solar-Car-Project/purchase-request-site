"""Explicitly opted-in submission to the configured Google test destinations."""

import os
from contextlib import closing
from uuid import uuid4

import pytest

from src.db.models import Reimbursement
from src.services import delivery, submission_workflow
from src.services.finance import Finance


@pytest.mark.skipif(
    os.getenv("RUN_LIVE_PIPELINE_TEST", "").strip().lower() not in {"1", "true", "yes"},
    reason="Live submission disabled",
)
def test_submit_all_requests_live_pipeline(
    monkeypatch, tmp_path, signed_in_client, site
) -> None:
    settings = submission_workflow.get_settings().model_copy(
        update={"sessions_root": tmp_path / "sessions"}
    )
    settings.require_google_settings()
    assert settings.is_testing
    monkeypatch.setattr(submission_workflow, "get_settings", lambda: settings)
    draft_id = str(uuid4())
    response = signed_in_client.post(
        "/submit-all-requests",
        data={
            "csrf_token": "test-csrf",
            "draft_id": draft_id,
            "draft_owner_id": "1",
            "vendor_name_1": "Live Integration Vendor",
            "purchase_date_1": "2024-01-15",
            "currency_1": "CAD",
            "subtotal_amount_1": "100.00",
            "discount_amount_1": "0",
            "hst_gst_amount_1": "0",
            "shipping_amount_1": "0",
            "total_cad_amount_1": "100.00",
            "item_name_1_1": "USB Adapter",
            "item_usage_1_1": "Testing",
            "item_quantity_1_1": "1",
            "item_price_1_1": "100.00",
            "item_total_1_1": "100.00",
        },
        files={
            "invoice_file_1": (
                "integration_invoice.pdf",
                b"%PDF-1.4 integration test invoice",
                "application/pdf",
            ),
        },
    )

    assert response.status_code == 303
    assert response.headers["location"] == f"/success?submission_id={draft_id}"
    reference = response.headers["X-Reimbursement-Reference"]
    with site[1]() as db:
        assert db.get_one(Reimbursement, reference).status == "received"
    monkeypatch.setattr(delivery, "SessionLocal", site[1])
    monkeypatch.setattr(delivery, "get_settings", lambda: settings)
    work = delivery.claim()
    assert work and work.reference == reference
    with closing(Finance()) as client:
        delivery.deliver(work, client)
    with site[1]() as db:
        assert db.get_one(Reimbursement, reference).status == "delivered"
