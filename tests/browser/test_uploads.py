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
    monkeypatch.setattr(dashboard, "get_profile_summary", lambda *_: user)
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
        context = browser.new_context()
        context.route("**/*", serve_page)
        page = context.new_page()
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


def test_last_item_cannot_be_removed_when_stylesheet_fails(upload_page):
    page, _ = upload_page
    page.route("**/css/styles.css", lambda route: route.abort())
    page.goto("http://dashboard.test/dashboard")
    page.wait_for_selector("#draft-fields:not([inert])")
    page.get_by_role("button", name="Invoice 1", exact=True).click()
    remove = page.locator('#form-1 [data-action="remove-item"]')
    page.get_by_role("button", name="Add Item").click()
    remove.first.click()
    assert remove.count() == 1
    item = page.locator('[name="item_name_1_1"]')
    item.fill("Cable")
    remove.click()
    assert remove.count() == 1
    assert item.input_value() == "Cable"
    page.wait_for_function(
        "document.querySelector('#draft-status').textContent.startsWith('Saved')"
    )
    page.reload()
    page.wait_for_selector("#draft-fields:not([inert])")
    assert item.input_value() == "Cable"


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


@pytest.mark.parametrize("receipt_item_count", [0, 1])
def test_dashboard_restores_only_used_invoices_from_a_legacy_draft(
    upload_page, receipt_item_count
):
    page, _ = upload_page
    page.goto("http://dashboard.test/dashboard")
    page.wait_for_selector("#draft-fields:not([inert])")
    assert page.locator(".invoice-card").count() == 25
    assert page.locator(".invoice-content input").count() == 0
    page.locator("#submit-all-btn").click()
    assert page.locator("#vendor_name_1").evaluate(
        "el => el === document.activeElement"
    )

    page.evaluate(
        """async receiptItemCount => {
        const entry = document.querySelector('script[type="module"]').src;
        const {loadDraft, saveDraft} = await import(new URL("./dashboard/draft-storage.js", entry));
        const {draft} = await loadDraft("1");
        const forms = Array.from({length: 25}, (_, i) => ({
            number: i + 1, itemCount: 1,
            fields: {[`currency_${i+1}`]: "CAD", [`item_quantity_${i+1}_1`]: "1"},
        }));
        forms[7] = {number: 8, itemCount: receiptItemCount, fields: {currency_8: "CAD"}};
        forms[24].itemCount = 2;
        Object.assign(forms[24].fields, {item_price_25_1: "4.50", item_quantity_25_2: "2", item_price_25_2: "3"});
        const files = new Map([["invoice_file_8", new File(["%PDF-"], "receipt.pdf")]]);
        await saveDraft(draft, forms, files);
    }""",
        receipt_item_count,
    )
    page.reload()
    page.wait_for_selector("#draft-fields:not([inert])")
    assert page.locator(".invoice-content .reimbursement-form").count() == 2
    assert page.locator("#items-container-8 .item-row").count() == 1
    assert (
        page.locator("#invoice_file_8").evaluate("el => el.files[0].name")
        == "receipt.pdf"
    )
    assert page.locator("#total_cad_amount_25").input_value() == "10.5"

    invoice = page.locator("#form-25")
    invoice.get_by_role("button", name="Remove").first.click()
    assert invoice.locator('[name="item_price_25_1"]').input_value() == "3"
    assert page.locator("#total_cad_amount_25").input_value() == "6"
    invoice.get_by_role("button", name="Add Item").click()
    invoice.locator('[name="item_price_25_2"]').fill("2")
    assert page.locator("#total_cad_amount_25").input_value() == "8"

    page.once("dialog", lambda dialog: dialog.accept())
    page.locator('[data-action="clear-form"][data-form="8"]').click()
    page.wait_for_function(
        "document.querySelector('#draft-status').textContent.includes('Saved on this device')"
    )
    page.reload()
    page.wait_for_selector("#draft-fields:not([inert])")
    assert page.locator("#invoice_file_8").count() == 0
    assert page.locator("#total_cad_amount_25").input_value() == "8"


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


def test_other_tab_cannot_overwrite_a_saved_or_discarded_draft(upload_page):
    page, _ = upload_page
    second = page.context.new_page()
    for tab in (page, second):
        tab.goto("http://dashboard.test/dashboard")
        tab.wait_for_selector("#draft-fields:not([inert])")

    page.get_by_role("button", name="Invoice 1", exact=True).click()
    page.locator("#vendor_name_1").fill("First tab vendor")
    second.wait_for_selector("#draft-reload")
    assert second.locator("#submit-all-btn").is_disabled()

    second.locator("#draft-reload").click()
    second.wait_for_selector("#draft-fields:not([inert])")
    assert second.locator("#vendor_name_1").input_value() == "First tab vendor"
    second.once("dialog", lambda dialog: dialog.accept())
    second.locator("#discard-draft").click()
    page.wait_for_selector("#draft-reload")
    page.reload()
    page.wait_for_selector("#draft-fields:not([inert])")
    assert page.locator("#vendor_name_1").count() == 0


def test_currency_switch_preserves_precision_and_restores_manual_cad_amount(
    upload_page,
):
    page, _ = upload_page
    page.goto("http://dashboard.test/dashboard")
    page.wait_for_selector("#draft-fields:not([inert])")
    page.get_by_role("button", name="Invoice 1", exact=True).click()
    price = page.locator('[name="item_price_1_1"]')
    total = page.locator("#total_cad_amount_1")
    tax = page.locator("#hst_gst_amount_1")
    currency = page.locator("#currency_1")
    price.fill("0.00000001")
    assert total.input_value() == "0"
    assert tax.evaluate("el => el.required")
    price.fill("100.005")
    assert total.input_value() == "100.01"

    currency.select_option("USD")
    total.fill("145.25")
    price.fill("110")
    page.wait_for_function(
        "document.querySelector('#draft-status').textContent.startsWith('Saved')"
    )
    page.reload()
    page.wait_for_selector("#draft-fields:not([inert])")
    assert currency.input_value() == "USD"
    assert total.input_value() == "145.25"
    assert not tax.evaluate("el => el.required")
    currency.select_option("CAD")
    assert tax.evaluate("el => el.required")
    assert total.input_value() == "110"


def test_quantity_and_exponent_amounts_match_the_invoice_total(upload_page):
    page, _ = upload_page
    page.goto("http://dashboard.test/dashboard")
    page.wait_for_selector("#draft-fields:not([inert])")
    page.get_by_role("button", name="Invoice 1", exact=True).click()
    page.locator('[name="item_quantity_1_1"]').fill("2.0")
    page.locator('[name="item_price_1_1"]').fill("120")
    assert page.locator('[name="item_total_1_1"]').input_value() == "240"
    first = page.locator("#total_cad_amount_1")
    assert first.input_value() == "240"
    page.get_by_role("button", name="Invoice 2", exact=True).click()
    page.locator('[name="item_price_2_1"]').fill("100")
    second = page.locator("#total_cad_amount_2")
    assert int(first.input_value()) + int(second.input_value()) == 340

    page.locator("#discount_amount_1").fill("1e1")
    assert page.locator("#total_cad_amount_1").input_value() == "230"

    page.locator('[name="item_price_1_1"]').fill("1.200025e2")
    page.wait_for_function(
        "document.querySelector('#draft-status').textContent.startsWith('Saved')"
    )
    page.reload()
    page.wait_for_selector("#draft-fields:not([inert])")
    assert page.locator("#subtotal_amount_1").input_value() == "240.01"
    assert page.locator("#total_cad_amount_1").input_value() == "230.01"
