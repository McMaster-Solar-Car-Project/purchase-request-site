"""Run with Chrome installed: uv run --with playwright pytest tests/browser."""

import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient

from src.core.assets import STATIC_ASSET_PREFIX, STATIC_DIRECTORY
from src.db.schema import User, get_db
from src.routers import dashboard, profile
from src.routers.utils import get_authenticated_user_email

playwright = pytest.importorskip("playwright.sync_api")


@pytest.fixture
def upload_page(monkeypatch):
    settings = dashboard.get_settings().model_copy(
        update={
            "max_upload_file_bytes": 10,
            "max_submission_upload_bytes": 16,
            "max_signature_upload_bytes": 3,
            "max_void_cheque_upload_bytes": 5,
        }
    )
    user = User(
        id=1,
        name="Test User",
        email="user@example.com",
        team="Firmware",
        address="123 Main St",
        personal_email="transfer@example.com",
        signature_data=b"\x89PNG\r\n\x1a\n",
        void_cheque=b"%PDF-test",
    )
    monkeypatch.setattr(dashboard, "get_settings", lambda: settings)
    monkeypatch.setattr(dashboard, "get_user_by_email", lambda *_: user)
    monkeypatch.setattr(profile, "get_settings", lambda: settings)
    monkeypatch.setattr(profile, "get_user_by_email", lambda *_: user)
    app = FastAPI()
    app.mount(STATIC_ASSET_PREFIX, StaticFiles(directory=STATIC_DIRECTORY))
    app.include_router(dashboard.router)
    app.include_router(profile.router)
    app.dependency_overrides[get_authenticated_user_email] = lambda: user.email
    app.dependency_overrides[get_db] = lambda: None
    client = TestClient(app)

    def serve_page(route):
        url = route.request.url
        if not url.startswith("http://dashboard.test/"):
            route.abort()
        elif "/draft-submissions/" in url:
            route.fulfill(json={"status": "not_submitted", "user_id": user.id})
        else:
            response = client.get(url)
            route.fulfill(
                status=response.status_code,
                content_type=response.headers["content-type"],
                body=response.content,
            )

    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(channel="chrome")
        page = browser.new_page()
        page.route("**/*", serve_page)
        yield page, settings
        browser.close()


def test_picker_drop_and_draft_restore_respect_configured_limits(upload_page):
    page, settings = upload_page
    page.goto("http://dashboard.test/dashboard")
    page.wait_for_selector("#draft-fields:not([inert])")
    page.get_by_role("button", name="Invoice 1", exact=True).press("Enter")
    receipt = page.locator("#invoice_file_1")
    receipt_error = page.locator("#invoice_file_1-error")
    proof = page.locator("#proof_of_payment_1")

    def choose(input_field, name, size):
        input_field.set_input_files(
            {"name": name, "mimeType": "application/pdf", "buffer": bytes(size)}
        )

    def drop(input_field, *sizes):
        input_field.evaluate(
            """(input, sizes) => {
            const transfer = new DataTransfer();
            for (const size of sizes) transfer.items.add(new File([new Uint8Array(size)], "dropped.pdf"));
            input.dispatchEvent(new DragEvent("drop", {bubbles: true, cancelable: true, dataTransfer: transfer}));
        }""",
            list(sizes),
        )

    choose(receipt, "receipt.pdf", 10)
    choose(receipt, "large.pdf", 11)
    assert (
        "large.pdf exceeds the limit of 10 bytes per file" in receipt_error.inner_text()
    )
    assert receipt.evaluate("el => el.files[0].name") == "receipt.pdf"
    drop(receipt, 11)
    assert "dropped.pdf exceeds" in receipt_error.inner_text()
    drop(receipt, 1, 1)
    assert "Choose one file" in receipt_error.inner_text()

    page.locator("#currency_1").select_option("USD")
    drop(proof, 7)
    assert (
        "put this batch over 16 bytes"
        in page.locator("#proof_of_payment_1-error").inner_text()
    )
    assert proof.evaluate("el => el.files.length") == 0
    drop(proof, 6)
    choose(receipt, "replacement.pdf", 10)
    assert receipt_error.inner_text() == ""
    page.wait_for_function(
        "document.querySelector('#draft-status').textContent.includes('Saved on this device')"
    )
    settings.max_upload_file_bytes = 8
    settings.max_submission_upload_bytes = 11
    page.reload()
    page.wait_for_selector("#draft-fields:not([inert])")
    assert receipt.evaluate("el => el.files[0].name") == "replacement.pdf"
    assert proof.evaluate("el => el.files[0].size") == 6
    assert receipt.evaluate("el => el.validity.customError")
    assert "8 bytes" in receipt_error.inner_text()
    choose(receipt, "smaller.pdf", 8)
    assert receipt.evaluate("el => el.files[0].name") == "smaller.pdf"
    assert "batch limit of 11 bytes" in receipt_error.inner_text()
    page.locator("#currency_1").select_option("CAD")
    assert proof.evaluate("el => el.files.length") == 0
    assert receipt.evaluate("el => el.validity.valid")
    assert receipt_error.inner_text() == ""


def test_zero_usd_invoice_requires_a_price_or_fee(upload_page):
    page, _ = upload_page
    page.goto("http://dashboard.test/dashboard")
    page.wait_for_selector("#draft-fields:not([inert])")
    page.get_by_role("button", name="Invoice 1", exact=True).click()
    page.locator("#vendor_name_1").fill("Supplier")
    page.locator("#purchase_date_1").fill("2024-01-15")
    page.locator("#currency_1").select_option("USD")
    page.locator("#total_cad_amount_1").fill("125")
    for field in ("invoice_file_1", "proof_of_payment_1"):
        page.locator(f"#{field}").set_input_files(
            {"name": "receipt.pdf", "mimeType": "application/pdf", "buffer": b"%PDF-x"}
        )
    page.locator('[name="item_name_1_1"]').fill("Cable")
    page.locator('[name="item_usage_1_1"]').fill("Power")
    price = page.locator('[name="item_price_1_1"]')
    price.fill("0")
    submit = page.locator("#submit-all-btn")
    submit.click()
    assert price.evaluate("el => el === document.activeElement")

    page.locator("#us_additional_fees_1").fill("5")
    page.route("**/submit-all-requests", lambda route: route.fulfill(status=204))
    with page.expect_request("**/submit-all-requests") as submitted:
        submit.click()
    assert submitted.value.method == "POST"


@pytest.mark.parametrize(
    ("field", "name", "mime", "limit"),
    [
        ("signature", "signature.png", "image/png", 3),
        ("void_cheque", "cheque.pdf", "application/pdf", 5),
    ],
)
def test_profile_rejects_large_replacement_without_losing_edits(
    upload_page, field, name, mime, limit
):
    page, _ = upload_page
    page.goto("http://dashboard.test/edit-profile")
    page.locator("#address").fill("New address")
    upload = page.locator(f"#{field}")
    upload.set_input_files({"name": name, "mimeType": mime, "buffer": bytes(limit + 1)})
    assert f"{limit} bytes" in upload.evaluate("el => el.validationMessage")
    page.get_by_role("button", name="Update Information").click()
    assert page.locator("#address").input_value() == "New address"
    assert upload.evaluate("el => document.activeElement === el")
    upload.set_input_files({"name": name, "mimeType": mime, "buffer": bytes(limit)})
    assert upload.evaluate("el => el.validity.valid")
