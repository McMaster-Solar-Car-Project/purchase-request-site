"""Exercise the reviewed claim workflow with real local files and signed workbooks."""

from contextlib import closing
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from src import workbooks
from src.core.settings import Settings
from src.db.schema import Member
from src.services import claim_workflow as workflow
from tests.claim_client import BASE, headers, item, receipt, review_draft, submit_review


@dataclass
class Pipeline:
    client: TestClient
    settings: Settings
    purchase: Mock
    expense: Mock

    def submit(self, *receipts):
        review = review_draft(self.client, *receipts)
        assert review.status_code == 200, review.text
        response = submit_review(self.client, review.json())
        assert response.status_code == 200, response.text
        return response.json()["status"]

    @property
    def receipts(self):
        return self.purchase.call_args.args[1]

    def assert_rejected(self, *receipts, files=None):
        response = review_draft(self.client, *receipts, files=files)
        assert response.status_code == 422, response.text
        self.purchase.assert_not_called()
        assert not list(self.settings.sessions_root.glob("batch-*"))


@pytest.fixture
def pipeline(signed_in_client, monkeypatch):
    settings = workflow.get_settings()
    purchase = Mock(wraps=workbooks.create_purchase_request)
    expense = Mock(wraps=workbooks.create_expense_report)
    monkeypatch.setattr(workflow, "create_purchase_request", purchase)
    monkeypatch.setattr(workflow, "create_expense_report", expense)
    return Pipeline(signed_in_client, settings, purchase, expense)


def test_missing_profile_stops_submission_before_delivery(pipeline, site):
    _, sessions = site
    with sessions() as db:
        db.delete(db.get(Member, 1))
        db.commit()
    response = review_draft(pipeline.client, receipt())
    assert response.status_code == 401


def test_success_uses_signed_in_profile(pipeline):
    spoofed = {"receipts": [receipt()], "name": "Spoofed Name"}
    assert (
        pipeline.client.put(
            f"{BASE}/{uuid4()}", json=spoofed, headers=headers(0)
        ).status_code
        == 422
    )
    assert pipeline.submit(receipt()) == "received"
    user, receipts, folder = pipeline.purchase.call_args.args
    assert user.name == "User 1"
    assert user.contact_email == "user1@example.com"
    assert user.etransfer_email == "personal@example.com"
    assert user.team == "Software"
    assert user.address == "123 Main St"
    assert receipts[0].purchase_date == date(2024, 1, 15)
    assert receipts[0].subtotal_amount == receipts[0].total_cad_amount == Decimal("100")
    pipeline.expense.assert_called_once_with(
        user, receipts, folder, **pipeline.purchase.call_args.kwargs
    )
    assert Path(folder).is_dir()
    assert (Path(folder) / "1_Amazon.pdf").read_bytes() == b"%PDF-one"


@pytest.mark.parametrize("report", ["purchase", "expense"])
@pytest.mark.parametrize("failure", [OSError, ValueError])
def test_missing_output_keeps_draft_for_retry(pipeline, report, failure):
    review = review_draft(pipeline.client, receipt()).json()
    writer = getattr(pipeline, report)
    writer.side_effect = failure("Report generation failed")
    assert submit_review(pipeline.client, review).status_code == 500
    assert not list(pipeline.settings.sessions_root.glob("batch-*"))
    assert (
        pipeline.client.get(BASE + "/current").json()["attachments"]
        == review["attachments"]
    )
    writer.side_effect = None
    # A corrected template can reprocess the exact same review.
    assert submit_review(pipeline.client, review).json()["status"] == "received"


def test_two_receipt_claim_in_both_workbooks(pipeline):
    data = receipt(line_items=[item(quantity="2.0", price="120")])
    assert pipeline.submit(data, receipt()) == "received"
    folder = Path(pipeline.purchase.call_args.args[2])
    with closing(load_workbook(next(folder.glob("*-PurchaseRequest-*.xlsx")))) as book:
        assert [sheet["F62"].value for sheet in book.worksheets] == [240, 100]
    with closing(load_workbook(next(folder.glob("*-ExpenseReport-*.xlsx")))) as book:
        assert [book.active[cell].value for cell in ("G6", "G7")] == [240, 100]
    receipts = pipeline.receipts
    assert sum(entry.total_cad_amount for entry in receipts) == Decimal("340")


def test_long_vendor_is_preserved_in_report_and_shortened_for_files(pipeline):
    vendor = "A" * 250
    assert pipeline.submit(receipt(vendor_name=vendor)) == "received"
    assert pipeline.receipts[0].vendor_name == vendor
    folder = Path(pipeline.purchase.call_args.args[2])
    assert next(folder.glob("1_*.pdf")).read_bytes() == b"%PDF-one"


def test_recalculates_cad_from_items_and_fees(pipeline):
    data = receipt(
        total_cad_amount="9999",
        discount_amount="5",
        hst_gst_amount="13",
        shipping_amount="2",
    )
    assert pipeline.submit(data) == "received"
    assert pipeline.receipts[0].subtotal_amount == Decimal("100")
    assert pipeline.receipts[0].total_cad_amount == Decimal("110")


def test_decimal_quantity_and_exponent_discount_match_dashboard(pipeline):
    data = receipt(
        discount_amount="1e1", line_items=[item(quantity="2.0", price="1.200025e2")]
    )
    assert pipeline.submit(data) == "received"
    assert pipeline.receipts[0].subtotal_amount == Decimal("240.005")
    assert pipeline.receipts[0].total_cad_amount == Decimal("230.01")


def test_discount_applies_before_rounding_the_receipt(pipeline):
    data = receipt(discount_amount="0.00000001", line_items=[item(price="100.005")])
    assert pipeline.submit(data) == "received"
    assert pipeline.receipts[0].total_cad_amount == Decimal("100.00")


def test_recalculates_usd_subtotal_from_items(pipeline):
    data = receipt(
        currency="USD",
        line_items=[item(price="80.123")],
        us_additional_fees="20",
        total_cad_amount="135",
    )
    assert pipeline.submit(data) == "received"
    purchase = pipeline.receipts[0]
    assert purchase.subtotal_amount == Decimal("80.123")
    assert purchase.us_total == Decimal("100.123")
    assert purchase.total_cad_amount == Decimal("135")


@pytest.mark.parametrize(
    "receipts",
    [
        [],
        [receipt(vendor_name="  ")],
        [receipt(), receipt(vendor_name="")],
        [receipt(line_items=[item(usage="")])],
        [receipt(line_items=[item(), item(name="")])],
        [receipt(line_items=[item(price="")])],
        [receipt(purchase_date="")],
        [receipt(purchase_date=(date.today() + timedelta(days=1)).isoformat())],
        [receipt(line_items=[item() for _ in range(51)])],
        [receipt(line_items=[item(price="99.994")])],
        [receipt(total_cad_amount="1000", line_items=[item(price="1")])],
        [receipt(subtotal_amount="1000")],
        [receipt(us_subtotal="9999")],
    ],
)
def test_rejects_invalid_claims_before_delivery(pipeline, receipts):
    pipeline.assert_rejected(*receipts)


@pytest.mark.parametrize("files", [{}, {"receipt": b"not a pdf"}])
def test_requires_valid_receipt(pipeline, files):
    pipeline.assert_rejected(receipt(), files=files)


def test_usd_requires_proof(pipeline):
    pipeline.assert_rejected(
        receipt(currency="USD", total_cad_amount="135"), files={"receipt": b"%PDF-test"}
    )


@pytest.mark.parametrize(("paid", "price"), [("", "100"), ("125", "0")])
def test_invalid_usd_receipt_blocks_whole_claim(pipeline, paid, price):
    usd = receipt(currency="USD", total_cad_amount=paid, line_items=[item(price=price)])
    pipeline.assert_rejected(receipt(), usd)


def test_rejects_oversized_file(pipeline, monkeypatch):
    monkeypatch.setattr(pipeline.settings, "max_upload_file_bytes", 7)
    pipeline.assert_rejected(receipt())


def test_rejects_combined_uploads_over_limit(pipeline, monkeypatch):
    monkeypatch.setattr(pipeline.settings, "max_upload_file_bytes", 8)
    monkeypatch.setattr(pipeline.settings, "max_claim_upload_bytes", 15)
    pipeline.assert_rejected(receipt(), receipt())


def test_usd_documents_have_distinct_paths_and_accept_exact_limits(
    pipeline, monkeypatch
):
    monkeypatch.setattr(pipeline.settings, "max_upload_file_bytes", 8)
    monkeypatch.setattr(pipeline.settings, "max_claim_upload_bytes", 16)
    data = receipt(
        currency="USD", vendor_name="proof of payment", total_cad_amount="135"
    )
    assert pipeline.submit(data) == "received"
    folder = Path(pipeline.purchase.call_args.args[2])
    assert (folder / "1_proof_of_payment.pdf").read_bytes() == b"%PDF-one"
    assert (folder / "proof_of_payment_1.pdf").read_bytes() == b"%PDF-two"


@pytest.mark.parametrize("filename", ["signature.png", "void_cheque.pdf"])
def test_document_write_failure_keeps_review_for_retry(pipeline, monkeypatch, filename):
    review = review_draft(pipeline.client, receipt()).json()
    write_bytes = Path.write_bytes

    def fail_write(path, data):
        if path.name == filename:
            raise OSError("Cannot write document")
        return write_bytes(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_bytes", fail_write)
        assert submit_review(pipeline.client, review).status_code == 500
    pipeline.purchase.assert_not_called()
    assert not list(pipeline.settings.sessions_root.glob("batch-*"))
    assert submit_review(pipeline.client, review).json()["status"] == "received"


@pytest.mark.parametrize("count", [30, 50])
def test_accepts_many_items(pipeline, count):
    data = receipt(line_items=[item(row, price="10") for row in range(1, count + 1)])
    assert pipeline.submit(data) == "received"
    assert len(pipeline.receipts) == 1
    assert len(pipeline.receipts[0].line_items) == count
    assert pipeline.receipts[0].line_items[-1].name == f"Item {count}"


@pytest.mark.parametrize(("count", "price"), [(1, "99.995"), (2, "49.995")])
def test_minimum_uses_individually_rounded_receipts(pipeline, count, price):
    receipts = [receipt(line_items=[item(price=price)]) for _ in range(count)]
    assert pipeline.submit(*receipts) == "received"
    assert len(pipeline.receipts) == count
    assert sum(entry.total_cad_amount for entry in pipeline.receipts) == Decimal("100")


@pytest.mark.parametrize("page", ["dashboard", "edit-profile"])
def test_pages_ignore_query_email(pipeline, page, monkeypatch):
    monkeypatch.setattr(
        pipeline.settings, "minimum_total_cad_amount", Decimal("125.50")
    )
    response = pipeline.client.get(f"/{page}?user_email=user2@example.com")
    assert response.status_code == 200
    assert "user1@example.com" in response.text
    assert "user2@example.com" not in response.text
    assert 'href="/home"' in response.text
    if page == "dashboard":
        assert 'href="/edit-profile"' in response.text
        assert 'href="/claims"' in response.text
        assert "at least $125.50" in response.text
        assert 'id="progress" max="125.50"' in response.text
    else:
        assert 'href="/dashboard"' in response.text
        assert 'href="/edit-profile" aria-current="page"' in response.text


def test_dashboard_shows_configured_upload_limits(pipeline, monkeypatch):
    monkeypatch.setattr(pipeline.settings, "max_upload_file_bytes", 8192)
    monkeypatch.setattr(pipeline.settings, "max_claim_upload_bytes", 18432)
    html = pipeline.client.get("/dashboard").text
    assert "18 KiB in total per draft" in html
    assert 'data-max-file-bytes="8192"' in html
    assert html.count("Up to 8 KiB per file.") == 2
