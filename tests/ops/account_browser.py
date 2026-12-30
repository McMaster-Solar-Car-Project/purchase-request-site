"""Use only the ephemeral HTTPS and Mailpit ports provisioned by accounts.sh."""

import json
import os
import re
import time
from base64 import b64decode
from urllib.request import urlopen

import pytest

playwright = pytest.importorskip("playwright.sync_api")
ORIGIN = os.environ["TEST_ORIGIN"]
MAILPIT = os.environ["TEST_MAILPIT"]
assert re.fullmatch(r"https://localhost:\d+", ORIGIN)
assert re.fullmatch(r"http://127\.0\.0\.1:\d+", MAILPIT)
EMAIL = "member@example.org"
INITIAL = "first browser test passphrase"
CHANGED = "second browser test passphrase"
RECOVERED = "third browser test passphrase"


def inbox(path):
    with urlopen(f"{MAILPIT}/api/v1/{path}", timeout=3) as response:
        return json.load(response)


def message(contains):
    for _ in range(30):
        for item in inbox("messages")["messages"]:
            body = inbox("message/" + item["ID"])["Text"]
            if any(value in body for value in (INITIAL, CHANGED, RECOVERED)):
                pytest.fail("Found a password in the message")
            if contains in body:
                assert item["To"][0]["Address"] == EMAIL
                return body
        time.sleep(0.2)
    pytest.fail("Expected account email did not arrive")


def mailed_url(purpose):
    prefix = f"{ORIGIN}/confirm/{purpose}#"
    return next(
        line for line in message(prefix).splitlines() if line.startswith(prefix)
    )


@pytest.fixture
def browser():
    with playwright.sync_playwright() as driver:
        chrome = driver.chromium.launch(channel="chrome")
        yield chrome
        chrome.close()


def device(browser):
    context = browser.new_context(ignore_https_errors=True)
    context.route(
        "**/*",
        lambda route: (
            route.continue_()
            if route.request.url.startswith(ORIGIN + "/")
            else route.abort()
        ),
    )
    page = context.new_page()
    page.set_default_timeout(6000)
    return page


def sign_in(page, password):
    page.goto(ORIGIN + "/login")
    page.fill("#email", EMAIL)
    page.fill("#password", password)
    page.get_by_role("button", name="Sign in").click()
    page.wait_for_url(ORIGIN + "/home")


def set_password(page, password, button="#confirm-link"):
    page.fill("#password", password)
    page.fill("#confirmation", password)
    page.click(button)
    page.wait_for_url(ORIGIN + "/login?updated=true")


def test_lifecycle(browser):
    laptop, phone = device(browser), device(browser)
    invitation = mailed_url("invite")
    laptop.goto(invitation)
    laptop.wait_for_url(ORIGIN + "/confirm/invite")
    phone.goto(invitation)
    set_password(phone, INITIAL)
    sign_in(laptop, INITIAL)
    laptop.click('a[href="/edit-profile"]')
    for field, value in {
        "name": "Club Member",
        "email": "finance@example.org",
        "personal_email": "transfer@example.org",
        "address": "123 Main St",
    }.items():
        laptop.fill("#" + field, value)
    laptop.select_option("#team", "Firmware")
    laptop.set_input_files(
        "#signature",
        {
            "name": "signature.png",
            "mimeType": "image/png",
            "buffer": b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+yY6kAAAAASUVORK5CYII="
            ),
        },
    )
    laptop.set_input_files(
        "#void_cheque",
        {
            "name": "cheque.pdf",
            "mimeType": "application/pdf",
            "buffer": b"%PDF-synthetic",
        },
    )
    laptop.get_by_role("button", name="Update Information").click()
    laptop.wait_for_url(ORIGIN + "/home?updated=true")
    laptop.click('a[href="/dashboard"]')
    laptop.wait_for_selector("#editor:not([inert])")
    laptop.get_by_role("button", name="Add receipt").press("Enter")
    laptop.fill('[data-field="vendor_name"]', "Draft before logout")
    laptop.get_by_role("button", name="Logout").click()
    laptop.wait_for_url(ORIGIN + "/login")
    sign_in(laptop, INITIAL)
    laptop.goto(ORIGIN + "/dashboard")
    laptop.wait_for_selector("#editor:not([inert])")
    assert laptop.input_value('[data-field="vendor_name"]') == "Draft before logout"
    laptop.goto(ORIGIN + "/account")
    laptop.fill("#current-password", INITIAL)
    set_password(laptop, CHANGED, 'form[action="/account/password"] button')
    message("Your password changed")
    sign_in(laptop, CHANGED)
    phone.goto(ORIGIN + "/forgot-password")
    phone.fill("#email", EMAIL)
    phone.get_by_role("button", name="Send reset link").click()
    phone.get_by_text("Check your email", exact=True).wait_for()
    reset = mailed_url("reset")
    phone.goto(reset)
    set_password(phone, RECOVERED)
    message("Your password was reset")
    laptop.goto(ORIGIN + "/home")
    laptop.wait_for_url(ORIGIN + "/login")
    sign_in(phone, RECOVERED)
    assert "Club Member" in phone.inner_text("main")


def test_outage(browser):
    sign_in(device(browser), RECOVERED)
