"""Exercise the multipart endpoint with real local files and signed workbooks."""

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

from src import data_processing
from src.core.settings import Settings
from src.db.schema import User
from src.routers import dashboard
from src.services import submission_workflow as workflow


def invoice(number=1, **fields):
    values = {
        "vendor_name": "Amazon",
        "purchase_date": "2024-01-15",
        "currency": "CAD",
        "hst_gst_amount": "0",
        **fields,
    }
    return {f"{name}_{number}": value for name, value in values.items()} | item(number)


def item(number=1, row=1, *, quantity="1", price="100.00"):
    return {
        f"item_name_{number}_{row}": f"Item {row}",
        f"item_usage_{number}_{row}": "Power",
        f"item_quantity_{number}_{row}": quantity,
        f"item_price_{number}_{row}": price,
    }


def receipt(number=1, content=b"%PDF-one"):
    return {f"invoice_file_{number}": ("invoice.pdf", content, "application/pdf")}


def proof(number=1):
    return {f"proof_of_payment_{number}": ("proof.pdf", b"%PDF-two", "application/pdf")}


@dataclass
class Pipeline:
    client: TestClient
    settings: Settings
    purchase: Mock
    expense: Mock

    def submit(self, data, files):
        response = self.client.post(
            "/submit-all-requests",
            data={
                "csrf_token": "test-csrf",
                "draft_id": str(uuid4()),
                "draft_owner_id": "1",
                **data,
            },
            files=files,
        )
        if response.status_code == 303:
            assert response.headers["location"].startswith("/success?submission_id=")
            return "received"
        assert response.status_code in {422, 500}
        return response.json()["error"]

    @property
    def invoices(self):
        return self.purchase.call_args.args[1]

    def assert_rejected(self, data, files, error):
        assert self.submit(data, files) == error
        self.purchase.assert_not_called()
        assert not any(self.settings.sessions_root.iterdir())


@pytest.fixture
def pipeline(signed_in_client, monkeypatch, tmp_path):
    root = tmp_path / "sessions"
    root.mkdir()
    settings = workflow.get_settings().model_copy(update={"sessions_root": root})
    monkeypatch.setattr(workflow, "get_settings", lambda: settings)
    monkeypatch.setattr(dashboard, "get_settings", lambda: settings)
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
    response = pipeline.client.post(
        "/submit-all-requests",
        data={"csrf_token": "test-csrf", **invoice()},
        files=receipt(),
    )
    assert response.status_code == 303 and response.headers["location"] == "/login"


def test_success_uses_signed_in_profile(pipeline):
    data = {
        **invoice(),
        "name": "Spoofed Name",
        "email": "spoof@example.com",
        "e_transfer_email": "spoof-transfer@example.com",
        "address": "Spoofed Address",
        "team": "Spoofed Team",
    }
    assert pipeline.submit(data, receipt()) == "received"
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
def test_missing_output_blocks_acceptance(pipeline, report):
    getattr(pipeline, report).return_value = False
    assert pipeline.submit(invoice(), receipt()) == "processing_failed"
    assert not any(pipeline.settings.sessions_root.iterdir())


def test_two_invoice_reimbursement_in_both_workbooks(pipeline):
    data = invoice() | item(quantity="2.0", price="120") | invoice(2)
    assert pipeline.submit(data, receipt() | receipt(2)) == "received"

    folder = Path(pipeline.purchase.call_args.args[2])
    with closing(load_workbook(next(folder.glob("*-PurchaseRequest-*.xlsx")))) as book:
        assert [sheet["F62"].value for sheet in book.worksheets] == [240, 100]
    with closing(load_workbook(next(folder.glob("*-ExpenseReport-*.xlsx")))) as book:
        assert [book.active[cell].value for cell in ("G6", "G7")] == [240, 100]
    invoices = pipeline.invoices
    assert sum(entry.total_cad_amount for entry in invoices) == Decimal("340")


def test_acceptance_keeps_session_files(pipeline):
    assert pipeline.submit(invoice(), receipt()) == "received"
    folder = Path(pipeline.purchase.call_args.args[2])
    assert (folder / "1_Amazon.pdf").read_bytes() == b"%PDF-one"


def test_report_exception_removes_session_before_delivery(pipeline):
    pipeline.purchase.side_effect = RuntimeError("Report generation failed")
    assert pipeline.submit(invoice(), receipt()) == "processing_failed"
    assert not any(pipeline.settings.sessions_root.iterdir())


def test_long_vendor_is_preserved_in_report_and_shortened_for_files(pipeline):
    vendor = "A" * 250
    assert pipeline.submit(invoice(vendor_name=vendor), receipt()) == "received"
    assert pipeline.invoices[0].vendor_name == vendor
    folder = Path(pipeline.purchase.call_args.args[2])
    assert next(folder.glob("1_*.pdf")).read_bytes() == b"%PDF-one"


def test_recalculates_cad_from_items_and_fees(pipeline):
    data = invoice(
        subtotal_amount="1",
        total_cad_amount="9999",
        discount_amount="5",
        hst_gst_amount="13",
        shipping_amount="2",
    )
    assert pipeline.submit(data, receipt()) == "received"
    assert pipeline.invoices[0].subtotal_amount == Decimal("100")
    assert pipeline.invoices[0].total_cad_amount == Decimal("110")


def test_decimal_quantity_and_exponent_discount_match_dashboard(pipeline):
    data = invoice(discount_amount="1e1") | item(quantity="2.0", price="1.200025e2")
    assert pipeline.submit(data, receipt()) == "received"
    assert pipeline.invoices[0].subtotal_amount == Decimal("240.005")
    assert pipeline.invoices[0].total_cad_amount == Decimal("230.01")


def test_discount_applies_before_rounding_the_receipt(pipeline):
    data = invoice(discount_amount="0.00000001") | item(price="100.005")
    assert pipeline.submit(data, receipt()) == "received"
    assert pipeline.invoices[0].total_cad_amount == Decimal("100.00")


def test_recalculates_usd_subtotal_from_items(pipeline):
    data = invoice(
        currency="USD",
        us_subtotal="9999",
        us_additional_fees="20",
        total_cad_amount="135",
    ) | item(price="80.123")
    assert pipeline.submit(data, receipt() | proof()) == "received"
    purchase = pipeline.invoices[0]
    assert purchase.subtotal_amount == Decimal("80.123")
    assert purchase.us_total == Decimal("100.123")
    assert purchase.total_cad_amount == Decimal("135")


@pytest.mark.parametrize(
    ("data", "files", "error"),
    [
        ({}, {}, "no_forms"),
        ({"purchase_date_1": "2024-01-15"}, {}, "missing_vendor"),
        (invoice(), receipt() | receipt(2), "missing_vendor"),
        (invoice() | {"item_usage_1_1": ""}, receipt(), "invalid_items"),
        (invoice(purchase_date=""), receipt(), "invalid_submission"),
        (
            invoice(purchase_date=(date.today() + timedelta(days=1)).isoformat()),
            receipt(),
            "invalid_submission",
        ),
        (invoice() | item(row=51), receipt(), "too_many_items"),
        (invoice() | item(price="99.994"), receipt(), "below_minimum"),
        (
            invoice(subtotal_amount="1000", total_cad_amount="1000") | item(price="1"),
            receipt(),
            "below_minimum",
        ),
        (invoice(), receipt(content=b"not a pdf"), "invalid_file"),
        (invoice(), {}, "invalid_submission"),
        (
            invoice(currency="USD", total_cad_amount="135"),
            receipt(),
            "invalid_submission",
        ),
    ],
)
def test_rejects_invalid_batches_before_delivery(pipeline, data, files, error):
    pipeline.assert_rejected(data, files, error)


@pytest.mark.parametrize(
    ("paid", "price", "error"),
    [
        ("", "100", "missing_cad_amount"),
        ("125", "0", "zero_usd_total"),
    ],
)
def test_invalid_usd_invoice_blocks_whole_batch(pipeline, paid, price, error):
    usd = invoice(2, currency="USD", total_cad_amount=paid, us_subtotal="125") | item(
        2, price=price
    )
    pipeline.assert_rejected(invoice() | usd, receipt() | receipt(2) | proof(2), error)


def test_rejects_oversized_file(pipeline):
    pipeline.settings.max_upload_file_bytes = 7
    pipeline.assert_rejected(invoice(), receipt(), "file_too_large")


def test_rejects_combined_uploads_over_limit(pipeline):
    pipeline.settings.max_upload_file_bytes = 8
    pipeline.settings.max_submission_upload_bytes = 15
    pipeline.assert_rejected(
        invoice() | invoice(2), receipt() | receipt(2), "batch_too_large"
    )


def test_usd_documents_have_distinct_paths_and_accept_exact_limits(pipeline):
    pipeline.settings.max_upload_file_bytes = 8
    pipeline.settings.max_submission_upload_bytes = 16
    data = invoice(
        currency="USD", vendor_name="proof of payment", total_cad_amount="135"
    )
    assert pipeline.submit(data, receipt() | proof()) == "received"
    folder = Path(pipeline.purchase.call_args.args[2])
    assert (folder / "1_proof_of_payment.pdf").read_bytes() == b"%PDF-one"
    assert (folder / "proof_of_payment_1.pdf").read_bytes() == b"%PDF-two"


@pytest.mark.parametrize(
    "save_document", ["save_signature_to_file", "save_void_cheque_to_file"]
)
def test_missing_profile_documents_block_delivery(pipeline, monkeypatch, save_document):
    monkeypatch.setattr(workflow, save_document, lambda *_: False)
    pipeline.assert_rejected(invoice(), receipt(), "profile_documents_failed")


@pytest.mark.parametrize("count", [30, 50])
def test_accepts_many_items(pipeline, count):
    data = invoice()
    for row in range(1, count + 1):
        data.update(item(row=row, price="10"))
    assert pipeline.submit(data, receipt()) == "received"
    assert len(pipeline.invoices) == 1
    assert len(pipeline.invoices[0].items) == count
    assert pipeline.invoices[0].items[-1].name == f"Item {count}"


def test_accepts_form_25(pipeline):
    assert pipeline.submit(invoice(25), receipt(25)) == "received"
    assert len(pipeline.invoices) == 1
    assert pipeline.invoices[0].form_number == 1
    assert pipeline.invoices[0].vendor_name == "Amazon"


def test_default_item_quantities_leave_unused_rows_and_invoices_empty(pipeline):
    data = invoice() | {
        "item_quantity_1_2": "1",
        "item_quantity_2_1": "1",
        "total_cad_amount_2": "0",
    }
    assert pipeline.submit(data, receipt()) == "received"
    assert [len(entry.items) for entry in pipeline.invoices] == [1]


@pytest.mark.parametrize(("count", "price"), [(1, "99.995"), (2, "49.995")])
def test_minimum_uses_individually_rounded_invoices(pipeline, count, price):
    data, files = {}, {}
    for number in range(1, count + 1):
        data.update(invoice(number) | item(number, price=price))
        files.update(receipt(number))
    assert pipeline.submit(data, files) == "received"
    assert len(pipeline.invoices) == count
    assert sum(entry.total_cad_amount for entry in pipeline.invoices) == Decimal("100")


@pytest.mark.parametrize("page", ["dashboard", "edit-profile"])
def test_pages_ignore_query_email(pipeline, page):
    pipeline.settings.minimum_total_cad_amount = Decimal("125.50")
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


def test_dashboard_shows_configured_upload_limits(pipeline):
    pipeline.settings.max_upload_file_bytes = 8192
    pipeline.settings.max_submission_upload_bytes = 18432
    html = pipeline.client.get("/dashboard").text
    assert "18 KiB in total per draft" in html
    assert 'data-max-file-bytes="8192"' in html
    assert html.count("Up to 8 KiB per file.") == 2
