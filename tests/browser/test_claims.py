"""Run Chrome against only the disposable PostgreSQL Compose application."""

import os
import secrets
import shutil
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest
from openpyxl import load_workbook

from tests.conftest import TINY_PNG_BYTES

playwright = pytest.importorskip("playwright.sync_api")
SEED = """
import os
from base64 import b64decode
from src.db.schema import SessionLocal,User
from src.services.accounts import firebase
assert os.environ['DATABASE_URL']=='postgresql://postgres@postgres/postgres'
api=firebase()
assert api.emulated and os.environ["FIREBASE_PROJECT_ID"] == "demo-purchase"
api.create_user(uid="disabled",email="user6@example.org",password="LocalOnly123!",disabled=True)
# Ordinary Console-style account with a generated UID and no custom claims.
api.create_user(email="user7@example.org",password="LocalOnly123!",email_verified=False)
for i in range(6):
    uid=f'purchase:{i}' if i in range(1,5) else f'other_{i}'
    if i==0:
        uid="invite:unfinished"
    api.create_user(uid=uid,email=f'user{i}@example.org',password='LocalOnly123!',email_verified=True)
    if i:
        api.set_custom_user_claims(uid, {'purchase_member':i if i!=5 else 'new'})
# An imported member who hasn't set a password or linked their original profile yet.
api.create_user(uid="purchase:77", email="user77@example.org", email_verified=False)
api.set_custom_user_claims("purchase:77", {"purchase_member": 77})
with SessionLocal.begin() as db:
    db.add(User(id=77,name="Original", email="finance@example.org",personal_email="etransfer@example.org",address="123 Test Street",team="Test",enabled=False))
    for i in range(1,5):
        email=f'user{i}@example.org'
        db.add(User(name=f'Member {i}',email=email,personal_email='payments@example.org',login_email=email,team='Firmware',address='123 Test Street',enabled=False,
            signature_data=b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+yY6kAAAAASUVORK5CYII='),
            void_cheque=b'%PDF-private'))
"""


@pytest.fixture(scope="module")
def app_origin():
    project = "claims-" + uuid4().hex[:12]
    image = project + ":test"
    with TemporaryDirectory() as lab:
        root = Path(lab)
        for name in (
            "Dockerfile",
            ".dockerignore",
            "pyproject.toml",
            "uv.lock",
            "alembic.ini",
            "docker-compose.yml",
            "tests/ops/postgres.yml",
            "tests/ops/firebase.yml",
        ):
            shutil.copy(name, root)
        (root / "tests/ops").mkdir(parents=True)
        shutil.copy("tests/ops/Dockerfile.auth", root / "tests/ops")
        for name in ("src", "migrations"):
            shutil.copytree(
                name, root / name, ignore=shutil.ignore_patterns("__pycache__", "logs")
            )
        shutil.copy(".env.example", root / ".env")
        env = {
            k: v
            for k, v in os.environ.items()
            if k
            in (
                "HOME",
                "PATH",
                "DOCKER_HOST",
                "DOCKER_CONTEXT",
                "DOCKER_CONFIG",
                "TMPDIR",
            )
        }
        env.update(
            APP_IMAGE=image,
            FIREBASE_LOCAL_PORT="0",
            APP_BIND="127.0.0.1:0",
            DATABASE_URL="postgresql://postgres@postgres/postgres",
            ENVIRONMENT="testing",
        )

        def compose(*args, stdin=None):
            return subprocess.run(
                [
                    "docker",
                    "compose",
                    "--env-file",
                    ".env",
                    "-p",
                    project,
                    "-f",
                    "docker-compose.yml",
                    "-f",
                    "postgres.yml",
                    "-f",
                    "firebase.yml",
                    *args,
                ],
                env=env,
                cwd=lab,
                check=True,
                text=True,
                input=stdin,
                stdout=subprocess.PIPE,
            ).stdout

        try:
            compose("up", "--wait", "-d", "postgres", "firebase")
            env["FIREBASE_BROWSER_EMULATOR"] = (
                "http://" + compose("port", "firebase", "9099").strip()
            )
            compose("build", "app")
            compose(
                "run", "--rm", "--no-deps", "-T", "app", "alembic", "upgrade", "head"
            )
            compose(
                "up",
                "-d",
                "--no-build",
                "--pull",
                "never",
                "--wait",
                "--wait-timeout",
                "90",
                "app",
            )
            compose("exec", "-T", "app", "python", "-", stdin=SEED)
            yield "http://" + compose("port", "app", "8000").strip()
        finally:
            compose("down", "--volumes", "--rmi", "local")
            subprocess.run(["docker", "image", "rm", image], env=env, check=False)


@pytest.fixture(scope="module")
def browser(app_origin):
    with playwright.sync_playwright() as driver:
        chrome = driver.chromium.launch(channel="chrome")
        yield chrome
        chrome.close()


def sign_in(page, origin, number, password="LocalOnly123!"):
    page.goto(f"{origin}/login")
    page.get_by_label("Sign-in email").fill(f"user{number}@example.org")
    page.get_by_label("Password", exact=True).fill(password)
    page.get_by_role("button", name="Sign in", exact=True).click()


def login(page, origin, number):
    sign_in(page, origin, number)
    page.wait_for_url("**/home", timeout=8000)
    page.locator('a[href="/dashboard"]').click()
    ready(page)


def new_page(browser, origin, mobile=False):
    context = browser.new_context(
        viewport={"width": 390 if mobile else 1366, "height": 844 if mobile else 960},
        is_mobile=mobile,
        has_touch=mobile,
    )
    context.route(
        "**/*",
        lambda route: (
            route.continue_()
            if route.request.url.startswith((origin + "/", "http://127.0.0.1:"))
            else route.abort()
        ),
    )
    page = context.new_page()
    page.set_default_timeout(7000)
    page.on("pageerror", lambda exc: print("Browser error", exc))
    return page


def device(browser, origin, number, mobile=False):
    page = new_page(browser, origin, mobile)
    login(page, origin, number)
    return page


@pytest.mark.parametrize(("mobile", "number"), [(False, 1), (True, 99)])
def test_sign_in_feedback_and_retry(browser, app_origin, mobile, number):
    page = new_page(browser, app_origin, mobile)
    try:
        # Pause only the emulator request so the pending state is observable.
        pending = []
        endpoint = "**/accounts:signInWithPassword?*"
        page.route(endpoint, lambda route: pending.append(route), times=1)
        with page.expect_request(endpoint):
            sign_in(page, app_origin, number, "wrong-password")
        button = page.get_by_role("button", name="Signing in…")
        button.wait_for()
        assert button.is_disabled()
        assert button.evaluate("""el => {
            const text = document.createRange();
            text.selectNodeContents(el);
            const rect = text.getBoundingClientRect();
            return Math.abs(rect.left + rect.width / 2 - innerWidth / 2) < 1;
        }""")
        pending[0].continue_()
        alert = page.get_by_role("alert")
        alert.wait_for()
        assert alert.inner_text() == "Incorrect email or password."
        assert alert.evaluate("el => getComputedStyle(el).textAlign === 'center'")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        email = page.get_by_label("Sign-in email")
        password = page.get_by_label("Password", exact=True)
        assert email.input_value() == f"user{number}@example.org"
        assert password.input_value() == ""
        assert password.evaluate("el => el === document.activeElement")
        email.fill("user1@example.org")
        password.fill("LocalOnly123!")
        assert alert.is_hidden()
        password.press("Enter")
        page.wait_for_url("**/home")
    finally:
        page.context.close()


def test_firebase_approval_and_settings(browser, app_origin):
    page = new_page(browser, app_origin, True)
    try:
        sign_in(page, app_origin, 6)
        page.get_by_text("Sign-in is disabled. Contact the club for help.").wait_for()
        sign_in(page, app_origin, 0)
        page.get_by_text("This account needs club approval", exact=False).wait_for()
        assert page.request.get(app_origin + "/api/drafts/current").status == 401
        sign_in(page, app_origin, 5)
        page.wait_for_url("**/home")
        page.get_by_text("Your profile is incomplete", exact=False).wait_for()
        page.get_by_role("link", name="Complete profile").click()
        assert page.locator("#signature").evaluate("el => el.required")
        assert page.locator("#void_cheque").evaluate("el => el.required")
        page.get_by_role("link", name="Home").click()
        page.get_by_role("link", name="Account settings").click()
        assert page.get_by_label("Sign-in email").input_value() == "user5@example.org"
        page.get_by_label("Current password").fill("wrong-password")
        page.get_by_label("New password").fill("NewLocalOnly123!")
        page.get_by_role("button", name="Change password").click()
        page.get_by_text("Incorrect current password.").wait_for()
        page.get_by_role("link", name="Back to home").click()
        page.get_by_role("button", name="Sign out").click()
        page.wait_for_url("**/login")
        assert page.request.get(app_origin + "/api/drafts/current").status == 401
    finally:
        page.context.close()


def check_reset_confirmation(page, address, back):
    heading = page.get_by_role("heading", name="Check your email")
    heading.wait_for()
    assert heading.evaluate("el => el === document.activeElement")
    assert page.locator("#authentication").is_hidden()
    assert page.get_by_text(address, exact=True).is_visible()
    assert page.get_by_text("a few minutes to arrive", exact=False).is_visible()
    link = page.get_by_role("link", name="McMaster quarantine")
    assert link.get_attribute("href") == "https://security.microsoft.com/quarantine"
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.get_by_role("button", name=back).click()
    assert heading.is_hidden()
    assert page.get_by_label("Sign-in email").input_value() == address


def test_club_reset_sends_only_email_and_csrf(browser, app_origin):
    from urllib.parse import parse_qs

    page = new_page(browser, app_origin)
    try:
        page.goto(f"{app_origin}/login")
        page.locator("#reset").evaluate("el => el.setAttribute('data-club-email', '')")
        requests = []

        def record(route):
            requests.append(parse_qs(route.request.post_data))
            route.fulfill(status=429 if len(requests) == 1 else 202)

        page.route("**/password-reset", record)
        address = "member@example.org"
        page.get_by_label("Sign-in email").fill(address)
        page.get_by_label("Password", exact=True).fill("never posted")
        reset = page.get_by_role("button", name="Set or reset password")
        reset.click()
        page.get_by_text("Too many requests.", exact=False).wait_for()
        reset.click()
        check_reset_confirmation(page, address, "Back to sign in")
        token = page.locator('[name="csrf_token"]').input_value()
        assert requests == [{"email": [address], "csrf_token": [token]}] * 2
    finally:
        page.context.close()


def test_reset_error_and_unregistered_email(browser, app_origin):
    page = new_page(browser, app_origin, True)
    try:
        page.goto(f"{app_origin}/login")
        address = "unknown@example.org"
        page.get_by_label("Sign-in email").fill(address)
        page.get_by_label("Password", exact=True).fill("discard this")
        reset = page.get_by_role("button", name="Set or reset password")
        page.route("**/accounts:sendOobCode?*", lambda route: route.abort(), times=1)
        reset.click()
        page.get_by_text("Connection lost. Please try again.").wait_for()
        assert reset.is_enabled()
        reset.press("Enter")
        check_reset_confirmation(page, address, "Back to sign in")
        assert page.get_by_label("Password", exact=True).input_value() == ""
        assert page.locator("#auth-status").is_hidden()
    finally:
        page.context.close()


def reset_in_emulator(page, app_origin, address):
    page.goto(f"{app_origin}/login")
    endpoint = page.locator(".auth-card").get_attribute("data-emulator")
    assert endpoint.startswith("http://127.0.0.1:")
    index = endpoint + "/emulator/v1/projects/demo-purchase/oobCodes"
    page.get_by_label("Sign-in email").fill(address)
    page.get_by_role("button", name="Set or reset password").click()
    check_reset_confirmation(page, address, "Back to sign in")
    codes = page.request.get(index).json()["oobCodes"]
    code = next(c for c in reversed(codes) if c["email"] == address)
    assert code["requestType"] == "PASSWORD_RESET"
    # Only the local emulator's outbox is readable. No reset link leaves this test.
    url = (
        endpoint
        + "/identitytoolkit.googleapis.com/v1/accounts:resetPassword?key=local-only"
    )
    secret = secrets.token_urlsafe(18)
    body = {"oobCode": code["oobCode"], "newPassword": secret}
    assert page.request.post(url, data=body).status == 200
    assert page.request.post(url, data=body).status == 400
    return secret


def test_console_member_setup_and_return(browser, app_origin):
    page = new_page(browser, app_origin, True)
    try:
        sign_in(page, app_origin, 7)
        page.get_by_text("Verify your email", exact=False).wait_for()
        assert page.request.get(app_origin + "/api/drafts/current").status == 401
        password = reset_in_emulator(page, app_origin, "user7@example.org")
        sign_in(page, app_origin, 7, password)
        page.wait_for_url("**/home")
        page.get_by_role("link", name="Complete profile").click()
        assert page.locator("#name").input_value() == ""
        page.locator("#name").fill("Console member")
        page.get_by_label("McMaster Email").fill("finance@example.org")
        page.locator("#personal_email").fill("payments@example.org")
        page.locator("#address").fill("123 Test Street")
        page.locator("#team").select_option("Firmware")
        page.locator("#signature").set_input_files(
            {"name": "signature.png", "mimeType": "image/png", "buffer": TINY_PNG_BYTES}
        )
        page.locator("#void_cheque").set_input_files(
            {"name": "test.pdf", "mimeType": "application/pdf", "buffer": b"%PDF-test"}
        )
        page.get_by_role("button", name="Save profile").click()
        page.wait_for_url("**/home?updated=true")
        owner = page.request.get(app_origin + "/api/drafts/current").json()["owner"]
        assert owner not in (1, 2, 3, 4, 77)
        page.get_by_role("button", name="Sign out").click()
        page.wait_for_url("**/login")
        sign_in(page, app_origin, 7, password)
        page.wait_for_url("**/home")
        assert page.get_by_text("Console member", exact=True).is_visible()
        assert page.get_by_text("Signed in as user7@example.org").is_visible()
        assert (
            page.request.get(app_origin + "/api/drafts/current").json()["owner"]
            == owner
        )
    finally:
        page.context.close()


def test_first_password_reset_and_revocation(browser, app_origin):
    page = new_page(browser, app_origin, True)
    second = new_page(browser, app_origin)

    try:
        secret = reset_in_emulator(second, app_origin, "user77@example.org")
        sign_in(page, app_origin, 77, secret)
        page.wait_for_url("**/home")
        assert (
            page.request.get(app_origin + "/api/drafts/current").json()["owner"] == 77
        )
        page.get_by_role("link", name="Account settings").click()
        assert page.get_by_label("Sign-in email").input_value() == "user77@example.org"
        page.get_by_role("button", name="Email a reset link").click()
        check_reset_confirmation(page, "user77@example.org", "Back to account settings")
        changed = secrets.token_urlsafe(18)
        page.get_by_label("Current password").fill(secret)
        page.get_by_label("New password").fill(changed)
        page.get_by_role("button", name="Change password").click()
        page.wait_for_url("**/login")
        sign_in(page, app_origin, 77, changed)
        page.wait_for_url("**/home")
        # Firebase's token revocation timestamps have one-second resolution.
        time.sleep(1.05)
        replacement = reset_in_emulator(second, app_origin, "user77@example.org")
        assert page.request.get(app_origin + "/api/drafts/current").status == 401
        sign_in(second, app_origin, 77, replacement)
        second.wait_for_url("**/home")
        assert (
            second.request.get(app_origin + "/api/drafts/current").json()["owner"] == 77
        )
    finally:
        page.context.close()
        second.context.close()


def ready(page):
    page.wait_for_selector("#editor:not([inert])")


def saved(page):
    page.wait_for_function(
        "document.querySelector('#draft-status').textContent.startsWith('Saved to')"
    )
    ready(page)


def receipt(page, number):
    return page.locator(".purchase").nth(number - 1)


def add(page):
    page.locator("#add").click()
    page.locator(".purchase").last.locator("[data-field=vendor_name]").wait_for()
    saved(page)
    return page.locator(".purchase").last


def select_file(card, kind="receipt", data=b"%PDF-test", name="photo.pdf"):
    card.locator(f'[data-kind="{kind}"] input').set_input_files(
        {"name": name, "mimeType": "application/pdf", "buffer": data}
    )


def attach(card, kind="receipt", name="photo.pdf"):
    select_file(card, kind, name=name)
    card.locator(f'[data-kind="{kind}"] .saved-file a').wait_for()


def details(card, vendor, price, usd=False):
    for key, value in {
        "vendor_name": vendor,
        "purchase_date": "2024-03-10",
        "name": "Cable",
        "usage": "Display",
        "price": price,
    }.items():
        card.locator(f"[data-field={key}]").fill(value)
    if usd:
        card.locator("[data-field=currency]").select_option("USD")
        card.locator("[data-field=us_additional_fees]").fill("1.00000001")
        card.locator("[data-field=total_cad_amount]").fill("145.25")


def submit(page):
    page.locator("#review").click()
    page.locator("#review-profile").get_by_text("Member 1", exact=False).wait_for()
    assert (
        "McMaster Email · user1@example.org"
        in page.locator("#review-profile").inner_text()
    )
    amount = page.locator("#review-total").inner_text()
    page.locator("#submit").click()
    page.wait_for_url("**/success?submission_id=*")
    assert page.get_by_role("heading", name=amount).is_visible()
    assert page.get_by_text("Queued for delivery to Finance").is_visible()
    return page.locator(".reference span").inner_text()


@pytest.fixture(scope="module")
def other_member(browser, app_origin):
    page = device(browser, app_origin, 2)
    yield page
    page.context.close()


def test_stale_tab_review_and_previous_report(
    browser, app_origin, tmp_path, other_member
):
    phone = device(browser, app_origin, 1, True)
    assert phone.locator(".purchase").count() == 0
    assert phone.evaluate("document.documentElement.scrollWidth<=innerWidth")
    phone.locator("#add").focus()
    phone.keyboard.press("Enter")
    mobile = receipt(phone, 1)
    mobile.locator("[data-field=vendor_name]").wait_for()
    saved(phone)
    phone.wait_for_function("document.activeElement.dataset.field==='vendor_name'")
    mobile.locator("[data-action=done]").click()
    phone.wait_for_function("document.activeElement.dataset.field==='vendor_name'")
    assert (
        mobile.locator("[data-field=vendor_name]").get_attribute("aria-invalid")
        == "true"
    )
    details(mobile, "Local", "35.005")
    mobile.locator('[data-kind="receipt"] input').set_input_files(
        {
            "name": "phone.jpg",
            "mimeType": "image/jpeg",
            "buffer": b"\xff\xd8\xffsynthetic",
        }
    )
    mobile.locator(".saved-file a").first.wait_for()
    saved(phone)
    assert phone.locator("#remaining").inner_text().startswith("$64.99")
    assert phone.locator("#review").is_disabled()
    assert phone.evaluate("document.documentElement.scrollWidth<=innerWidth")
    # Cross-account requests carry the other member's real session and CSRF.
    current = app_origin + "/api/drafts/current"
    state = phone.request.get(current).json()
    csrf = other_member.request.get(current).json()["csrf"]
    url = f"{app_origin}/api/drafts/{state['id']}"
    assert (
        other_member.request.get(url + "/files/" + state["attachments"][0]["id"]).status
        == 404
    )
    assert (
        other_member.request.delete(
            url, headers={"If-Match": str(state["revision"]), "X-CSRF-Token": csrf}
        ).status
        == 404
    )
    laptop = device(browser, app_origin, 1)
    first = receipt(laptop, 1)
    first.locator("summary").press("Enter")
    assert first.locator(".saved-file a").first.inner_text() == "phone.jpg"
    assert first.locator("[data-field=vendor_name]").input_value() == "Local"
    mobile.locator("[data-field=vendor_name]").fill("Phone store")
    saved(phone)
    first.locator("[data-field=usage]").fill("Laptop purpose")
    laptop.locator("#latest").wait_for()
    edited = first.locator("[data-field=usage]")
    assert edited.input_value() == "Laptop purpose" and not edited.is_editable()
    assert (
        phone.request.get(current).json()["invoices"][0]["items"][0]["usage"]
        == "Display"
    )
    laptop.once("dialog", lambda dialog: dialog.dismiss())
    laptop.locator("#latest").click()
    assert edited.input_value() == "Laptop purpose"
    laptop.once("dialog", lambda dialog: dialog.accept())
    with laptop.expect_navigation():
        laptop.locator("#latest").click()
    ready(laptop)
    first.locator("summary").press("Enter")
    assert first.locator("[data-field=vendor_name]").input_value() == "Phone store"
    assert edited.input_value() == "Display"
    second = add(laptop)
    details(second, "USD vendor", "99.12345678", True)
    attach(second)
    assert "proof of payment" in second.locator(".completion").inner_text()
    assert laptop.locator("#review").is_disabled()
    attach(second, "proof", "charge.pdf")
    saved(laptop)
    assert laptop.locator("#total").inner_text() == "180.26"
    ref = submit(laptop)
    laptop.get_by_role("button", name="Sign out").click()
    laptop.wait_for_url("**/login")
    login(laptop, app_origin, 1)
    assert not laptop.locator(".purchase").count()
    card = add(laptop)
    details(card, "Later shop", "120")
    attach(card)
    other = submit(laptop)
    assert ref != other
    laptop.get_by_role("link", name="Claim history").click()
    rows = laptop.locator(".history-row")
    assert rows.count() == 2
    row = rows.filter(has_text=ref)
    assert "180.26" in row.inner_text() and "Queued" in row.inner_text()
    with laptop.expect_download() as download:
        row.locator("a").click()
    path = tmp_path / "first.xlsx"
    download.value.save_as(path)
    workbook = load_workbook(path)
    assert workbook.sheetnames == ["Receipt1", "Receipt2"]
    assert [s["B7"].value for s in workbook] == ["Phone store", "USD vendor"]
    assert workbook["Receipt2"]["F62"].value == 145.25
    workbook.close()
    outsider = other_member
    outsider.goto(app_origin + "/submissions")
    assert ref not in outsider.content()
    assert outsider.request.get(f"{app_origin}/submissions/{ref}/report").status == 404
    for page in (phone, laptop):
        page.context.close()


def test_lost_responses_and_upload_recovery(browser, app_origin):
    page = device(browser, app_origin, 3)

    def lose_response(route):
        assert route.fetch().ok
        route.abort()

    card = add(page)
    attach(card, name="local.pdf")
    saved(page)
    select_file(card, data=b"bad header")
    page.locator("#retry").click()
    ready(page)
    assert card.locator(".saved-file a").first.inner_text() == "local.pdf"
    page.route("**/attachments/receipt", lambda route: route.abort(), times=1)
    select_file(card, data=b"%PDF-second", name="replacement.pdf")
    page.locator("#retry").wait_for()
    assert card.locator(".saved-file a").first.inner_text() == "local.pdf"
    page.locator("#retry").click()
    page.get_by_text("replacement.pdf").wait_for()
    saved(page)
    page.once("dialog", lambda dialog: dialog.accept())
    card.locator("[data-action=remove-file]").first.click()
    page.locator(".saved-file a").first.wait_for(state="hidden")
    ready(page)
    page.route(
        "**/invoices/*",
        lambda route: route.fulfill(status=401, json={"detail": "login_required"}),
        times=1,
    )
    card.locator("[data-field=usage]").fill("Still here")
    page.locator("#sign-in").wait_for()
    assert card.locator("[data-field=usage]").input_value() == "Still here"
    page.locator("#retry").click()
    saved(page)
    page.reload()
    ready(page)
    card.locator("summary").click()
    assert card.locator("[data-field=usage]").input_value() == "Still here"
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator("#discard").click()
    page.locator("#empty").wait_for()
    page.reload()
    ready(page)
    assert page.locator(".purchase").count() == 0
    card = add(page)
    card.locator("[data-action=add-line]").press("Enter")
    page.wait_for_function(
        "document.querySelectorAll('.purchase-line').length===2 && document.activeElement.dataset.field==='name'"
    )
    page.once("dialog", lambda dialog: dialog.accept())
    card.locator("[data-action=remove-line]").last.press("Enter")
    page.wait_for_function("document.querySelectorAll('.purchase-line').length===1")
    ready(page)
    page.route("**/invoices/*", lambda route: route.fulfill(status=503), times=1)
    details(card, "Final shop", "124")
    page.locator("#retry").click()
    saved(page)
    assert card.locator("[data-field=price]").input_value() == "124"
    card.locator('[data-kind="receipt"]').evaluate("""el => {
        const transfer = new DataTransfer();
        transfer.items.add(new File(["%PDF-file"], "drop.pdf", {type:"application/pdf"}));
        el.dispatchEvent(new DragEvent("drop",{bubbles:true,dataTransfer:transfer}));
    }""")
    page.get_by_text("drop.pdf").wait_for()
    saved(page)
    page.route("**/submit", lose_response, times=1)
    page.locator("#review").click()
    page.locator("#submit").click()
    page.locator("#retry").click()
    page.wait_for_url("**/success?submission_id=*")
    page.get_by_role("link", name="Claim history").click()
    assert page.locator(".history-row").count() == 1
    page.context.close()


def test_receipt_shortcuts_and_navigation_save(browser, app_origin):
    page = device(browser, app_origin, 4, True)
    try:
        page.set_viewport_size({"width": 320, "height": 700})
        first = add(page)
        details(first, "A long vendor " + "X" * 55, "109")
        attach(first, name="X" * 65 + ".pdf")
        saved(page)
        second = add(page)
        assert first.evaluate("el => el.open")
        second.locator("summary").press("Space")
        finish = page.get_by_role("button", name="Finish receipt 2")
        assert finish.evaluate("el => el.getBoundingClientRect().bottom <= innerHeight")
        finish.press("Enter")
        vendor = second.locator('[data-field="vendor_name"]')
        page.wait_for_function("document.activeElement.dataset.field === 'vendor_name'")
        assert vendor.get_attribute("aria-invalid") == "true"
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        details(second, "Parts", "42")
        attach(second)
        saved(page)
        page.get_by_role("button", name="Review claim").click()
        page.get_by_role("button", name="Edit receipt 2").click()
        assert vendor.evaluate("el => el === document.activeElement")
        vendor.fill("Updated parts")
        page.get_by_role("link", name="Claim history").click()
        page.wait_for_url("**/submissions")
        page.get_by_role("link", name="Current draft").click()
        ready(page)
        second.locator("summary").press("Enter")
        assert vendor.input_value() == "Updated parts"
    finally:
        page.context.close()


def test_currency_precision_and_upload_rejection(other_member, app_origin):
    page = other_member
    page.goto(app_origin + "/dashboard")
    ready(page)
    card = add(page)
    details(card, "Precision", "0", usd=True)

    def field(key):
        return card.locator(f"[data-field={key}]")

    field("us_additional_fees").fill("0")
    attach(card)
    attach(card, "proof", "payment.pdf")
    saved(page)
    assert "more than zero" in card.locator(".completion").inner_text()
    assert page.locator("#review").is_disabled()
    field("price").fill("1.200025e2")
    field("quantity").fill("2.0")
    field("total_cad_amount").fill("99.99499999")
    saved(page)
    assert "$0.01" in page.locator("#remaining").inner_text()
    assert page.locator("#review").is_disabled()
    field("total_cad_amount").fill("99.995")
    saved(page)
    assert page.locator("#total").inner_text() == "100.00"
    assert page.locator("#review").is_enabled()
    field("total_cad_amount").fill("99.99999999")
    saved(page)
    assert page.locator("#total").inner_text() == "100.00"
    field("currency").select_option("CAD")
    field("discount_amount").fill("1e1")
    saved(page)
    assert page.locator("#total").inner_text() == "230.01"
    assert card.locator(".unused-proof").is_visible()
    field("currency").select_option("USD")
    saved(page)
    assert field("total_cad_amount").input_value() == "99.99999999"
    card.locator("[data-kind=receipt]").evaluate("""area=>{
        const transfer = new DataTransfer();
        const size = Number(document.querySelector('#claims').dataset.maxFileBytes)+1;
        transfer.items.add(new File([new Uint8Array(size)], "too-big.pdf", {type:"application/pdf"}));
        area.dispatchEvent(new DragEvent("drop",{bubbles:true,dataTransfer:transfer}));
    }""")
    page.get_by_text("Choose a nonempty file", exact=False).wait_for()
    page.locator("#retry").click()
    ready(page)
    page.reload()
    ready(page)
    card.locator("summary").press("Space")
    assert field("total_cad_amount").input_value() == "99.99999999"
    assert card.locator(".saved-file a").first.inner_text() == "photo.pdf"
    page.once("dialog", lambda dialog: dialog.accept())
    card.locator("[data-action=remove]").press("Enter")
    page.locator("#empty").wait_for()
    ready(page)


@pytest.mark.parametrize(
    ("field", "name", "mime"),
    [
        ("signature", "signature.png", "image/png"),
        ("void_cheque", "cheque.pdf", "application/pdf"),
    ],
)
def test_profile_rejects_large_replacement_without_losing_edits(
    other_member, app_origin, field, name, mime
):
    page = other_member
    page.goto(app_origin + "/edit-profile")
    page.locator("#address").fill("New address")
    upload = page.locator(f"#{field}")
    limit = int(upload.get_attribute("data-max-bytes"))
    upload.set_input_files({"name": name, "mimeType": mime, "buffer": bytes(limit + 1)})
    assert upload.get_attribute("data-limit") in upload.evaluate(
        "el => el.validationMessage"
    )
    page.get_by_role("button", name="Save profile").click()
    assert page.locator("#address").input_value() == "New address"
    assert upload.evaluate("el => document.activeElement === el")
    upload.set_input_files({"name": name, "mimeType": mime, "buffer": bytes(limit)})
    assert upload.evaluate("el => el.validity.valid")
