"""Run with Chrome installed: uv run --with playwright pytest tests/browser."""

import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from src.core.assets import STATIC_ASSET_PREFIX, STATIC_DIRECTORY
from src.db.schema import User, get_db
from src.routers import profile
from src.routers.utils import Principal, current_member

playwright = pytest.importorskip("playwright.sync_api")


@pytest.fixture
def upload_page(monkeypatch):
    settings = profile.get_settings().model_copy(
        update={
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
    monkeypatch.setattr(profile, "get_settings", lambda: settings)
    monkeypatch.setattr(profile, "get_user_by_id", lambda *_: user)
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="browser-test")
    app.mount(STATIC_ASSET_PREFIX, StaticFiles(directory=STATIC_DIRECTORY))
    app.include_router(profile.router)
    app.dependency_overrides[current_member] = lambda: Principal(
        user.id, user.email, 1, True
    )
    app.dependency_overrides[get_db] = lambda: None
    client = TestClient(app)

    def serve_page(route):
        url = route.request.url
        if not url.startswith("http://dashboard.test/"):
            route.abort()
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
