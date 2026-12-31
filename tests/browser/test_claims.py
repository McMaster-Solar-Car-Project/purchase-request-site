"""Run Chrome against only the disposable PostgreSQL Compose application."""

import os
import re
import secrets
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest
from openpyxl import load_workbook

playwright = pytest.importorskip("playwright.sync_api")
DRAFT_WRITE = re.compile(r"/api/drafts/[a-f0-9-]{36}$")
SEED = """
import os
from base64 import b64decode
from src.db.schema import SessionLocal, Member
from sqlalchemy import text
from src.services.accounts import hash_password

assert os.environ['DATABASE_URL']=='postgresql://postgres@postgres/postgres'
encoded = hash_password('LocalOnly123!')
with SessionLocal.begin() as db:
    db.add(Member(id=6, name="Disabled", contact_email="user6@example.org", etransfer_email="payments@example.org", login_email="user6@example.org", password_hash=encoded, team="Firmware", address="123 Test Street", enabled=False))
    db.add(Member(id=5, name="", contact_email="", etransfer_email="", login_email="user5@example.org", password_hash=encoded, team="", address="", enabled=True, role="admin"))
    db.add(Member(id=77, name="Original", contact_email="finance@example.org", etransfer_email="etransfer@example.org", login_email="user77@example.org", password_hash=None, address="123 Test Street", team="Test", enabled=True))
    for i in (1, 2, 3, 4, 7, 8):
        email = f'user{i}@example.org'
        db.add(Member(id=i, name=f'Member {i}', contact_email=email, etransfer_email='payments@example.org', login_email=email, password_hash=encoded, team='Firmware', address='123 Test Street', enabled=True,
            signature_data=b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+yY6kAAAAASUVORK5CYII='),
            void_cheque=b'%PDF-private'))
    db.flush()
    db.execute(text("ALTER SEQUENCE users_id_seq RESTART WITH 78"))
"""


@pytest.fixture(scope="module")
def sandbox():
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
        ):
            shutil.copy(name, root)
        for name in ("src", "migrations"):
            shutil.copytree(
                name, root / name, ignore=shutil.ignore_patterns("__pycache__", "logs")
            )
        shutil.copy(".env.example", root / ".env")
        # Replace only the Gmail transport in this temporary build. Mail stays
        # inside the disposable app container, never on an HTTP test endpoint.
        with (root / "src/services/reset_email.py").open("a") as service:
            service.write("""
from pathlib import Path
assert get_settings().is_testing and get_settings().database_url == "postgresql://postgres@postgres/postgres"
def mail_available():
    return True
def gmail_sender():
    from contextlib import nullcontext
    return nullcontext(capture)
def capture(address, subject, body):
    assert address.endswith("@example.org") and "/" not in address
    if "/set-password?" in body:
        Path("/tmp", address).write_text(body)
""")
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
            compose("up", "--wait", "-d", "postgres")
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

            def read_mail(address):
                body = compose(
                    "exec",
                    "-T",
                    "app",
                    "sh",
                    "-c",
                    'for i in $(seq 1 100); do if test -s "$1"; then cat "$1"; exit; fi; sleep 0.1; done; exit 1',
                    "mail",
                    "/tmp/" + address,
                )
                return re.findall(
                    r"https://localhost(/set-password[?]token=[\w-]+)", body
                )[0]

            yield "http://" + compose("port", "app", "8000").strip(), read_mail
        finally:
            compose("down", "--volumes", "--rmi", "local")
            subprocess.run(["docker", "image", "rm", image], env=env, check=False)


@pytest.fixture(scope="module")
def app_origin(sandbox):
    return sandbox[0]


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
        sign_in(page, app_origin, number, "wrong-password")
        alert = page.get_by_role("alert")
        alert.wait_for()
        assert alert.inner_text() == "Incorrect email or password."
        playwright.expect(alert).to_have_css("text-align", "center")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        email = page.get_by_label("Sign-in email")
        password = page.get_by_label("Password", exact=True)
        assert email.input_value() == f"user{number}@example.org"
        assert password.input_value() == ""
        email.fill("user1@example.org")
        password.fill("LocalOnly123!")
        password.press("Enter")
        page.wait_for_url("**/home")
    finally:
        page.context.close()


def test_local_auth_settings_and_admin_invite(browser, app_origin, sandbox):
    page = new_page(browser, app_origin, True)
    try:
        sign_in(page, app_origin, 6)
        page.get_by_text("Incorrect email or password.").wait_for()
        assert page.request.get(app_origin + "/api/drafts/current").status == 401

        sign_in(page, app_origin, 5)
        page.wait_for_url("**/home")
        page.get_by_text("Your profile is incomplete", exact=False).wait_for()
        page.get_by_role("link", name="Admin dashboard").click()
        page.wait_for_url("**/admin/members")
        initial_count = page.locator(".admin-member-row").count()
        addresses = ["invited@example.org"] + [
            f"invite{i}@example.org" for i in range(49)
        ]
        page.locator("#invite-emails").fill("\n".join(addresses))
        page.get_by_role("button", name="Send invitations").click()
        page.get_by_text("Queued 50 invitation emails.").wait_for()
        assert page.locator(".admin-member-row").count() == initial_count + len(
            addresses
        )
        assert "/set-password?token=" not in page.content()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        sandbox[1](addresses[-1])
        invite_link = sandbox[1](addresses[0])
        page.reload()
        assert page.get_by_text("Gmail accepted the email on").count() == 50

        page.get_by_role("link", name="Account settings").click()
        assert page.get_by_label("Sign-in email").input_value() == "user5@example.org"
        page.get_by_label("Current password").fill("wrong-password")
        page.get_by_label("New password").fill("NewLocalOnly123!")
        page.get_by_role("button", name="Change password").click()
        page.get_by_text("Incorrect current password.").wait_for()
        page.get_by_role("button", name="Sign out").click()
        page.wait_for_url("**/login")
        assert page.request.get(app_origin + "/api/drafts/current").status == 401

        # Activate the invited member via the one-time link.
        page.goto(app_origin + invite_link)
        new_pw = secrets.token_urlsafe(14)
        page.get_by_label("New password").fill(new_pw)
        page.get_by_label("Confirm password").fill(new_pw)
        page.get_by_role("button", name="Save password and sign in").click()
        page.wait_for_url("**/home")
        assert page.get_by_text("Signed in as invited@example.org").is_visible()
    finally:
        page.context.close()


def test_first_password_setup_and_change_revocation(browser, app_origin, sandbox):
    page = new_page(browser, app_origin, True)
    try:
        page.goto(app_origin + "/login")
        assert page.get_by_text(
            "First sign-in since the update?", exact=False
        ).is_visible()
        page.get_by_role("link", name="Set or reset password").click()
        page.wait_for_url("**/forgot-password")
        assert page.get_by_text("email the club has on file", exact=False).is_visible()
        page.get_by_label("Sign-in email").fill("user77@example.org")
        page.get_by_role("button", name="Email password link").click()
        page.get_by_text("Check your email").wait_for()
        page.goto(app_origin + sandbox[1]("user77@example.org"))
        secret = secrets.token_urlsafe(16)
        page.get_by_label("New password").fill(secret)
        page.get_by_label("Confirm password").fill(secret)
        page.get_by_role("button", name="Save password and sign in").click()
        page.wait_for_url("**/home")
        assert (
            page.request.get(app_origin + "/api/drafts/current").json()["owner"] == 77
        )
        page.get_by_role("link", name="Account settings").click()
        changed = secrets.token_urlsafe(16)
        page.get_by_label("Current password").fill(secret)
        page.get_by_label("New password").fill(changed)
        page.get_by_role("button", name="Change password").click()
        page.wait_for_url("**/login?notice=password_updated")
        assert (
            page.get_by_text("First sign-in since the update?", exact=False).count()
            == 0
        )
        sign_in(page, app_origin, 77, changed)
        page.wait_for_url("**/home")
        assert (
            page.request.get(app_origin + "/api/drafts/current").json()["owner"] == 77
        )
    finally:
        page.context.close()


def test_reset_on_second_device(browser, app_origin, sandbox):
    first = new_page(browser, app_origin)
    second = new_page(browser, app_origin, True)
    try:
        sign_in(first, app_origin, 5)
        first.wait_for_url("**/home")
        second.goto(app_origin + "/forgot-password")
        second.get_by_label("Sign-in email").fill("user5@example.org")
        second.get_by_role("button", name="Email password link").click()
        second.get_by_text("Check your email").wait_for()
        url = app_origin + sandbox[1]("user5@example.org")
        assert second.request.get(url).status == 200
        second.goto(url)
        password = secrets.token_urlsafe(18)
        second.get_by_label("New password").fill(password)
        second.get_by_label("Confirm password").fill(password)
        second.get_by_role("button", name="Save new password").click()
        second.wait_for_url("**/login?notice=password_updated")
        assert first.request.get(app_origin + "/api/drafts/current").status == 401
        assert second.request.get(url).status == 400
        sign_in(second, app_origin, 5, password)
        second.wait_for_url("**/home")
    finally:
        first.context.close()
        second.context.close()


def ready(page):
    page.wait_for_selector("#editor:not([inert])")


def saved(page):
    page.wait_for_function(
        "document.querySelector('#draft-status').textContent.startsWith('Saved to')"
    )
    ready(page)


def receipt(page, number):
    return page.locator(".receipt").nth(number - 1)


def add(page):
    page.locator("#add").click()
    page.locator(".receipt").last.locator("[data-field=vendor_name]").wait_for()
    saved(page)
    return page.locator(".receipt").last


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
    page.wait_for_url("**/success?draft_id=*")
    assert page.get_by_role("heading", name=amount).is_visible()
    assert page.get_by_text("Queued for delivery to Finance").is_visible()
    assert "reference" not in page.locator("main").inner_text().lower()
    return page.get_by_role("link", name="Download report").get_attribute("href")


@pytest.fixture(scope="module")
def other_member(browser, app_origin):
    page = device(browser, app_origin, 2)
    yield page
    page.context.close()


def test_stale_tab_review_and_previous_report(
    browser, app_origin, tmp_path, other_member
):
    phone = device(browser, app_origin, 1, True)
    assert phone.locator(".receipt").count() == 0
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
            url,
            headers={
                "If-Match": str(state["revision"]),
                "X-CSRF-Token": csrf,
                "Idempotency-Key": str(uuid4()),
            },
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
        phone.request.get(current).json()["receipts"][0]["line_items"][0]["usage"]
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
    report = submit(laptop)
    laptop.get_by_role("button", name="Sign out").click()
    laptop.wait_for_url("**/login")
    login(laptop, app_origin, 1)
    assert not laptop.locator(".receipt").count()
    card = add(laptop)
    details(card, "Later shop", "120")
    attach(card)
    other = submit(laptop)
    assert report and other and report != other
    laptop.get_by_role("link", name="Claim history").click()
    rows = laptop.locator(".history-row")
    assert rows.count() == 2
    assert "reference" not in laptop.locator("main").inner_text().lower()
    row = rows.filter(has_text="$180.26 CAD")
    assert row.locator("a").get_attribute("href") == report
    assert "reference" not in row.locator("a").get_attribute("aria-label").lower()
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
    outsider.goto(app_origin + "/claims")
    assert report not in outsider.content()
    assert outsider.request.get(app_origin + report).status == 404
    for page in (phone, laptop):
        page.context.close()


def test_committed_draft_writes_with_lost_responses(browser, app_origin):
    page = device(browser, app_origin, 7, mobile=True)
    current = app_origin + "/api/drafts/current"
    writes = []
    page.on(
        "request", lambda req: writes.append(req.url) if req.method != "GET" else None
    )

    def lose(route):
        assert route.fetch().ok
        route.abort()

    def confirm(pattern, action):
        page.route(pattern, lose, times=1)
        action()
        page.locator("#retry").wait_for()
        before = page.request.get(current).json()
        count = len(writes)
        page.locator("#retry").click()
        saved(page)
        assert len(writes) == count
        assert page.request.get(current).json() == before
        return before

    try:
        confirm(DRAFT_WRITE, page.locator("#add").click)
        card = receipt(page, 1)
        vendor = card.locator("[data-field=vendor_name]")
        draft = confirm(DRAFT_WRITE, lambda: vendor.fill("New vendor"))
        assert draft["receipts"][0]["vendor_name"] == "New vendor"
        draft = confirm("**/attachments/receipt", lambda: select_file(card))
        assert card.locator(".saved-file a").first.inner_text() == "photo.pdf"
        assert len(draft["attachments"]) == 1
        replacement = confirm(
            "**/attachments/receipt", lambda: select_file(card, data=b"%PDF-replaced")
        )
        assert replacement["attachments"][0]["id"] != draft["attachments"][0]["id"]
        page.once("dialog", lambda dialog: dialog.accept())
        confirm(
            "**/attachments/receipt",
            card.locator("[data-action=remove-file]").first.click,
        )
        assert not card.locator(".saved-file a").first.is_visible()
        confirm(DRAFT_WRITE, card.locator("[data-action=add-line]").click)
        assert card.locator(".line-item").count() == 2
        page.once("dialog", lambda dialog: dialog.accept())
        confirm(DRAFT_WRITE, card.locator("[data-action=remove-line]").last.click)
        assert card.locator(".line-item").count() == 1
        confirm(DRAFT_WRITE, page.locator("#add").click)
        page.once("dialog", lambda dialog: dialog.accept())
        confirm(DRAFT_WRITE, receipt(page, 2).locator("[data-action=remove]").click)
        assert page.locator(".receipt").count() == 1
        page.route(DRAFT_WRITE, lose, times=1)
        page.once("dialog", lambda dialog: dialog.accept())
        page.locator("#discard").click()
        page.locator("#retry").click()
        page.locator("#empty").wait_for()
        ready(page)
        assert page.request.get(current).json()["id"] is None
    finally:
        page.context.close()


def test_lost_response_keeps_new_typing_and_detects_a_real_conflict(
    browser, app_origin
):
    page = device(browser, app_origin, 8)
    try:
        card = add(page)
        vendor = card.locator("[data-field=vendor_name]")

        def lose(route):
            assert route.fetch().ok
            vendor.fill("Newer edit")
            route.abort()

        page.route(DRAFT_WRITE, lose, times=1)
        vendor.fill("First edit")
        page.locator("#retry").click()
        saved(page)
        current = app_origin + "/api/drafts/current"
        draft = page.request.get(current).json()
        assert draft["receipts"][0]["vendor_name"] == "Newer edit"
        assert draft["revision"] == 3
        page.route(DRAFT_WRITE, lambda route: route.abort(), times=1)
        vendor.fill("Unsaved here")
        page.locator("#retry").wait_for()
        other = device(browser, app_origin, 8)
        try:
            other.locator("summary").click()
            other.locator("[data-field=vendor_name]").fill("Other device")
            saved(other)
        finally:
            other.context.close()
        page.locator("#retry").click()
        page.locator("#latest").wait_for()
        assert vendor.input_value() == "Unsaved here"
        assert (
            page.request.get(current).json()["receipts"][0]["vendor_name"]
            == "Other device"
        )
    finally:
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
        DRAFT_WRITE,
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
    assert page.locator(".receipt").count() == 0
    card = add(page)
    card.locator("[data-action=add-line]").press("Enter")
    page.wait_for_function(
        "document.querySelectorAll('.line-item').length===2 && document.activeElement.dataset.field==='name'"
    )
    page.once("dialog", lambda dialog: dialog.accept())
    card.locator("[data-action=remove-line]").last.press("Enter")
    page.wait_for_function("document.querySelectorAll('.line-item').length===1")
    ready(page)
    page.route(DRAFT_WRITE, lambda route: route.fulfill(status=503), times=1)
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
    page.wait_for_url("**/success?draft_id=*")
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
        page.wait_for_url("**/claims")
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
