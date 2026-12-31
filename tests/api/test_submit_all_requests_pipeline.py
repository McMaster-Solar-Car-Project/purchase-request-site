"""Exercise the reviewed claim workflow with real local files and signed workbooks."""

from contextlib import closing
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import DEFAULT, Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from src import data_processing
from src.core.settings import Settings
from src.db.schema import User
from src.services import submission_workflow as workflow
from tests.claim_client import BASE, headers, invoice, item, review_draft, submit_review


@dataclass
class Pipeline:
    client: TestClient
    settings: Settings
    purchase: Mock
    expense: Mock

    def submit(self, *invoices):
        review = review_draft(self.client, *invoices)
        assert review.status_code == 200, review.text
        response = submit_review(self.client, review.json())
        assert response.status_code == 200, response.text
        return response.json()["status"]

    @property
    def invoices(self):
        return self.purchase.call_args.args[1]

    def assert_rejected(self, *invoices, files=None):
        response = review_draft(self.client, *invoices, files=files)
        assert response.status_code == 422, response.text
        self.purchase.assert_not_called()
        assert not list(self.settings.sessions_root.glob("batch-*"))


@pytest.fixture
def pipeline(signed_in_client, monkeypatch):
    settings = workflow.get_settings()
    purchase = Mock(wraps=data_processing.create_purchase_request)
    expense = Mock(wraps=data_processing.create_expense_report)
    monkeypatch.setattr(workflow, "create_purchase_request", purchase)
    monkeypatch.setattr(workflow, "create_expense_report", expense)
    return Pipeline(signed_in_client, settings, purchase, expense)


def test_missing_profile_stops_submission_before_delivery(pipeline, site):
    _, sessions = site
    with sessions() as db:
        db.delete(db.get(User, 1))
        db.commit()
    response = review_draft(pipeline.client, invoice())
    assert response.status_code == 401


def test_success_uses_signed_in_profile(pipeline):
    spoofed = {"id": str(uuid4()), "invoices": [invoice()], "name": "Spoofed Name"}
    assert (
        pipeline.client.post(BASE, json=spoofed, headers=headers(0)).status_code == 422
    )
    assert pipeline.submit(invoice()) == "received"
    user, invoices, folder = pipeline.purchase.call_args.args
    assert user.name == "User 1"
    assert user.email == "user1@example.com"
    assert user.e_transfer_email == "personal@example.com"
    assert user.team == "Software"
    assert user.address == "123 Main St"
    assert invoices[0].purchase_date == date(2024, 1, 15)
    assert invoices[0].subtotal_amount == invoices[0].total_cad_amount == Decimal("100")
    pipeline.expense.assert_called_once_with(
        folder, user, invoices, **pipeline.purchase.call_args.kwargs
    )
    assert Path(folder).is_dir()


@pytest.mark.parametrize("report", ["purchase", "expense"])
@pytest.mark.parametrize("exception", [True, False])
def test_missing_output_keeps_draft_for_retry(pipeline, report, exception):
    review = review_draft(pipeline.client, invoice()).json()
    writer = getattr(pipeline, report)
    if exception:
        writer.side_effect = RuntimeError("Report generation failed")
    else:
        writer.return_value = False
    assert submit_review(pipeline.client, review).status_code == (
        500 if exception else 422
    )
    assert not list(pipeline.settings.sessions_root.glob("batch-*"))
    assert (
        pipeline.client.get(BASE + "/current").json()["attachments"]
        == review["attachments"]
    )
    writer.side_effect = None
    # A corrected template can reprocess the exact same review.
    writer.return_value = DEFAULT
    assert submit_review(pipeline.client, review).json()["status"] == "received"


def test_two_invoice_reimbursement_in_both_workbooks(pipeline):
    data = invoice(items=[item(quantity="2.0", price="120")])
    assert pipeline.submit(data, invoice()) == "received"
    folder = Path(pipeline.purchase.call_args.args[2])
    with closing(load_workbook(next(folder.glob("*-PurchaseRequest-*.xlsx")))) as book:
        assert [sheet["F62"].value for sheet in book.worksheets] == [240, 100]
    with closing(load_workbook(next(folder.glob("*-ExpenseReport-*.xlsx")))) as book:
        assert [book.active[cell].value for cell in ("G6", "G7")] == [240, 100]
    invoices = pipeline.invoices
    assert sum(entry.total_cad_amount for entry in invoices) == Decimal("340")


def test_acceptance_keeps_session_files(pipeline):
    assert pipeline.submit(invoice()) == "received"
    folder = Path(pipeline.purchase.call_args.args[2])
    assert (folder / "1_Amazon.pdf").read_bytes() == b"%PDF-one"


def test_long_vendor_is_preserved_in_report_and_shortened_for_files(pipeline):
    vendor = "A" * 250
    assert pipeline.submit(invoice(vendor_name=vendor)) == "received"
    assert pipeline.invoices[0].vendor_name == vendor
    folder = Path(pipeline.purchase.call_args.args[2])
    assert next(folder.glob("1_*.pdf")).read_bytes() == b"%PDF-one"


def test_recalculates_cad_from_items_and_fees(pipeline):
    data = invoice(
        total_cad_amount="9999",
        discount_amount="5",
        hst_gst_amount="13",
        shipping_amount="2",
    )
    assert pipeline.submit(data) == "received"
    assert pipeline.invoices[0].subtotal_amount == Decimal("100")
    assert pipeline.invoices[0].total_cad_amount == Decimal("110")


def test_decimal_quantity_and_exponent_discount_match_dashboard(pipeline):
    data = invoice(
        discount_amount="1e1", items=[item(quantity="2.0", price="1.200025e2")]
    )
    assert pipeline.submit(data) == "received"
    assert pipeline.invoices[0].subtotal_amount == Decimal("240.005")
    assert pipeline.invoices[0].total_cad_amount == Decimal("230.01")


def test_discount_applies_before_rounding_the_receipt(pipeline):
    data = invoice(discount_amount="0.00000001", items=[item(price="100.005")])
    assert pipeline.submit(data) == "received"
    assert pipeline.invoices[0].total_cad_amount == Decimal("100.00")


def test_recalculates_usd_subtotal_from_items(pipeline):
    data = invoice(
        currency="USD",
        items=[item(price="80.123")],
        us_additional_fees="20",
        total_cad_amount="135",
    )
    assert pipeline.submit(data) == "received"
    purchase = pipeline.invoices[0]
    assert purchase.subtotal_amount == Decimal("80.123")
    assert purchase.us_total == Decimal("100.123")
    assert purchase.total_cad_amount == Decimal("135")


@pytest.mark.parametrize(
    "invoices",
    [
        [],
        [invoice(vendor_name="  ")],
        [invoice(), invoice(vendor_name="")],
        [invoice(items=[item(usage="")])],
        [invoice(items=[item(), item(name="")])],
        [invoice(items=[item(price="")])],
        [invoice(purchase_date="")],
        [invoice(purchase_date=(date.today() + timedelta(days=1)).isoformat())],
        [invoice(items=[item() for _ in range(51)])],
        [invoice(items=[item(price="99.994")])],
        [invoice(total_cad_amount="1000", items=[item(price="1")])],
        [invoice(subtotal_amount="1000")],
        [invoice(us_subtotal="9999")],
    ],
)
def test_rejects_invalid_batches_before_delivery(pipeline, invoices):
    pipeline.assert_rejected(*invoices)


@pytest.mark.parametrize("files", [{}, {"receipt": b"not a pdf"}])
def test_requires_valid_receipt(pipeline, files):
    pipeline.assert_rejected(invoice(), files=files)


def test_usd_requires_proof(pipeline):
    pipeline.assert_rejected(
        invoice(currency="USD", total_cad_amount="135"), files={"receipt": b"%PDF-test"}
    )


@pytest.mark.parametrize(("paid", "price"), [("", "100"), ("125", "0")])
def test_invalid_usd_invoice_blocks_whole_batch(pipeline, paid, price):
    usd = invoice(currency="USD", total_cad_amount=paid, items=[item(price=price)])
    pipeline.assert_rejected(invoice(), usd)


def test_rejects_oversized_file(pipeline, monkeypatch):
    monkeypatch.setattr(pipeline.settings, "max_upload_file_bytes", 7)
    pipeline.assert_rejected(invoice())


def test_rejects_combined_uploads_over_limit(pipeline, monkeypatch):
    monkeypatch.setattr(pipeline.settings, "max_upload_file_bytes", 8)
    monkeypatch.setattr(pipeline.settings, "max_submission_upload_bytes", 15)
    pipeline.assert_rejected(invoice(), invoice())


def test_usd_documents_have_distinct_paths_and_accept_exact_limits(
    pipeline, monkeypatch
):
    monkeypatch.setattr(pipeline.settings, "max_upload_file_bytes", 8)
    monkeypatch.setattr(pipeline.settings, "max_submission_upload_bytes", 16)
    data = invoice(
        currency="USD", vendor_name="proof of payment", total_cad_amount="135"
    )
    assert pipeline.submit(data) == "received"
    folder = Path(pipeline.purchase.call_args.args[2])
    assert (folder / "1_proof_of_payment.pdf").read_bytes() == b"%PDF-one"
    assert (folder / "proof_of_payment_1.pdf").read_bytes() == b"%PDF-two"


@pytest.mark.parametrize(
    "save_document", ["save_signature_to_file", "save_void_cheque_to_file"]
)
def test_missing_profile_documents_block_delivery(pipeline, monkeypatch, save_document):
    monkeypatch.setattr(workflow, save_document, lambda *_: False)
    review = review_draft(pipeline.client, invoice()).json()
    assert submit_review(pipeline.client, review).status_code == 422
    pipeline.purchase.assert_not_called()
    assert not list(pipeline.settings.sessions_root.glob("batch-*"))


@pytest.mark.parametrize("count", [30, 50])
def test_accepts_many_items(pipeline, count):
    data = invoice(items=[item(row, price="10") for row in range(1, count + 1)])
    assert pipeline.submit(data) == "received"
    assert len(pipeline.invoices) == 1
    assert len(pipeline.invoices[0].items) == count
    assert pipeline.invoices[0].items[-1].name == f"Item {count}"


@pytest.mark.parametrize(("count", "price"), [(1, "99.995"), (2, "49.995")])
def test_minimum_uses_individually_rounded_invoices(pipeline, count, price):
    invoices = [invoice(items=[item(price=price)]) for _ in range(count)]
    assert pipeline.submit(*invoices) == "received"
    assert len(pipeline.invoices) == count
    assert sum(entry.total_cad_amount for entry in pipeline.invoices) == Decimal("100")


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
        assert 'href="/submissions"' in response.text
        assert "at least $125.50" in response.text
        assert 'id="progress" max="125.50"' in response.text
    else:
        assert 'href="/dashboard"' in response.text
        assert 'href="/edit-profile" aria-current="page"' in response.text


def test_dashboard_shows_configured_upload_limits(pipeline, monkeypatch):
    monkeypatch.setattr(pipeline.settings, "max_upload_file_bytes", 8192)
    monkeypatch.setattr(pipeline.settings, "max_submission_upload_bytes", 18432)
    html = pipeline.client.get("/dashboard").text
    assert "18 KiB in total per draft" in html
    assert 'data-max-file-bytes="8192"' in html
    assert html.count("Up to 8 KiB per file.") == 2
