"""Run Chrome against only the disposable PostgreSQL Compose application."""

import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest
from openpyxl import load_workbook

playwright = pytest.importorskip("playwright.sync_api")
SEED = """
import os
from base64 import b64decode
from src.db.schema import SessionLocal,User
assert os.environ['DATABASE_URL']=='postgresql://postgres@postgres/postgres'
with SessionLocal.begin() as db:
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
            "tests/ops/clerk.yml",
            "tests/ops/clerk_stub.py",
            "tests/ops/fixture_app.py",
        ):
            shutil.copy(name, root)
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
                    "clerk.yml",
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
            yield "http://" + compose("port", "app", "8000").strip()
        finally:
            compose("down", "--volumes")
            subprocess.run(["docker", "image", "rm", image], env=env, check=False)


@pytest.fixture(scope="module")
def browser(app_origin):
    with playwright.sync_playwright() as driver:
        chrome = driver.chromium.launch(channel="chrome")
        yield chrome
        chrome.close()


# Only the browser widget and Clerk's remote API are simulated. FastAPI
# verifies each ephemeral RSA-signed token using Clerk's session verifier.
WIDGET = """
window.Clerk = {
    async load() {
        if (location.pathname === "/login" && !location.search) {
            sessionStorage.removeItem("fixture");
        }
        const member = new URLSearchParams(location.search).get("fixture");
        if (member !== null) {
            const { token } = await (await fetch("/fixture/token/" + member)).json();
            sessionStorage.setItem("fixture", token);
        }
        const token = sessionStorage.getItem("fixture");
        this.isSignedIn = Boolean(token);
        this.session = { getToken: async () => token,
                         id: token && JSON.parse(atob(token.split(".")[1].replaceAll("-", "+").replaceAll("_", "/"))).sid };
    },
    mountSignIn(element) { element.textContent = "Fixture sign in"; },
    mountUserProfile(element) { element.textContent = "Fixture profile"; },
    signOut() { sessionStorage.clear(); location.replace("/login"); }
};
"""


def login(page, origin, number):
    page.goto(f"{origin}/login?fixture={number}")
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
            if route.request.url.startswith(origin + "/")
            else route.abort()
        ),
    )
    context.route(
        "https://test.clerk.invalid/npm/**",
        lambda route: route.fulfill(
            body=WIDGET if "clerk.browser" in route.request.url else "",
            content_type="text/javascript",
            headers={"Access-Control-Allow-Origin": "*"},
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


def test_clerk_approval_and_settings(browser, app_origin):
    page = new_page(browser, app_origin, True)
    try:
        page.goto(app_origin + "/login")
        page.get_by_text("Fixture sign in").wait_for()
        assert not page.locator("input[type=password]").count()
        page.goto(app_origin + "/login?fixture=0")
        page.get_by_text("This account needs club approval", exact=False).wait_for()
        assert page.request.get(app_origin + "/api/drafts/current").status == 401
        page.get_by_role("button", name="Sign out of Clerk").click()
        page.get_by_text("Fixture sign in").wait_for()
        page.goto(app_origin + "/login?fixture=5")
        page.wait_for_url("**/home")
        page.get_by_text("Your profile is incomplete", exact=False).wait_for()
        page.get_by_role("link", name="Account settings").click()
        page.get_by_text("Fixture profile").wait_for()
        page.get_by_role("link", name="Back to home").click()
        page.get_by_role("button", name="Logout").click()
        page.wait_for_url("**/login")
        assert page.request.get(app_origin + "/api/drafts/current").status == 401
    finally:
        page.context.close()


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
    page.locator("#submit").click()
    page.wait_for_url("**/success?submission_id=*")
    return page.locator(".status-card strong").first.inner_text().split()[-1]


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
    laptop.get_by_role("button", name="Logout").click()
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
    field("total_cad_amount").fill("99.99999999")
    saved(page)
    assert "$0.00000001" in page.locator("#remaining").inner_text()
    assert page.locator("#review").is_disabled()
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
    page.get_by_role("button", name="Update Information").click()
    assert page.locator("#address").input_value() == "New address"
    assert upload.evaluate("el => document.activeElement === el")
    upload.set_input_files({"name": name, "mimeType": mime, "buffer": bytes(limit)})
    assert upload.evaluate("el => el.validity.valid")
