"""Real signed cookies, form tokens, password hashing and isolated mail."""

import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from src.core.identity import verify_password
from src.db.models import AccountLink, DraftSubmission, User
from src.routers import auth
from src.services import account_mail, accounts

ADDRESS = "user1@example.com"
PASSWORD = "test-password"
NEW = "my separate test passphrase"


def csrf(client, path="/login"):
    response = client.get(path)
    assert response.status_code == 200
    return re.findall('name="csrf_token" value="([^"]+)"', response.text)[0]


def submit(client, path, **data):
    return client.post(path, data={"csrf_token": csrf(client), **data})


def login(client, email=ADDRESS, password=PASSWORD):
    return submit(client, "/login", email=email, password=password)


@pytest.fixture
def mailbox(monkeypatch):
    messages = []

    def deliver(address, subject, body):
        messages.append((address, subject, body))
        return True

    monkeypatch.setattr(account_mail, "send_mail", deliver)
    return messages


def link(mailbox):
    return mailbox[-1][2].split("#")[1].split()[0]


def redeem(client, purpose, token, password=NEW):
    return submit(
        client,
        f"/confirm/{purpose}",
        token=token,
        password=password,
        confirmation=password,
    )


def test_login_logout_rotation_and_stale_cookie(site, monkeypatch):
    client, _ = site
    events = []
    monkeypatch.setattr(auth, "log_user_activity", lambda *args: events.append(args))
    monkeypatch.setattr(
        account_mail, "send_mail", lambda *_: pytest.fail("SMTP on login")
    )
    assert "Invalid email or password" in login(client, password="wrong").text
    anonymous = csrf(client)
    assert login(client, email=" USER1@EXAMPLE.COM ").headers["location"] == "/home"
    first = csrf(client, "/home")
    assert first != anonymous
    assert login(client).status_code == 303
    assert csrf(client, "/home") != first
    assert client.get("/logout").status_code == 405
    assert client.post("/logout", data={"csrf_token": first}).status_code == 403
    assert client.get("/home").status_code == 200
    stale = dict(client.cookies)
    assert submit(client, "/logout").headers["location"] == "/login"
    client.cookies.update(stale)
    assert client.get("/home").headers["location"] == "/login"
    assert events == [("Login succeeded", ADDRESS)] * 2


@pytest.mark.parametrize(
    "path",
    [
        "/login",
        "/logout",
        "/forgot-password",
        "/account/password",
        "/account/email",
        "/confirm/reset",
        "/confirm/invite",
        "/confirm/email",
        "/confirm/enroll",
        "/edit-profile",
        "/submit-all-requests",
    ],
)
def test_every_write_requires_csrf(signed_in_client, path):
    client = signed_in_client
    files = (
        {"receipt": ("receipt.pdf", b"%PDF-fixture", "application/pdf")}
        if path in {"/edit-profile", "/submit-all-requests"}
        else None
    )
    for data in ({}, {"csrf_token": "wrong"}):
        assert client.post(path, data=data, files=files).status_code == 403


def test_password_change_requires_old_password_and_revokes_everything(site, mailbox):
    client, sessions = site
    login(client)
    stale = dict(client.cookies)
    submit(client, "/forgot-password", email=ADDRESS)
    reset = link(mailbox)
    fields = {"password": NEW, "confirmation": NEW}
    assert (
        "Check your current password"
        in submit(client, "/account/password", current_password="wrong", **fields).text
    )
    assert (
        submit(client, "/account/password", current_password=PASSWORD, **fields)
        .headers["location"]
        .startswith("/login")
    )
    with sessions() as db:
        user = db.get(User, 1)
        assert user and verify_password(user.password_hash, NEW)
        assert not verify_password(user.password_hash, PASSWORD)
    assert mailbox[-1][0] == ADDRESS and "password changed" in mailbox[-1][2]
    client.cookies.update(stale)
    assert client.get("/download-excel").headers["location"] == "/login"
    assert "invalid or has expired" in redeem(client, "reset", reset).text
    assert login(client, password=NEW).status_code == 303


def test_generic_forgot_recovery_address_isolated_from_profile(site, mailbox):
    client, _ = site
    login(client)
    forged = "other@example.org"
    fields = {
        "name": "New Name",
        "email": "user2@example.com",
        "personal_email": forged,
        "login_email": forged,
        "email_verified": "true",
        "recovery_email": forged,
        "team": "Test",
        "address": "123",
    }
    assert submit(client, "/edit-profile", **fields).status_code == 303
    assert "New Name" in client.get("/home").text
    unknown = submit(client, "/forgot-password", email=forged)
    assert not mailbox
    known = submit(client, "/forgot-password", email=ADDRESS)
    assert unknown.text == known.text
    assert mailbox[0][0] == ADDRESS
    submit(client, "/forgot-password", email=ADDRESS)
    assert len(mailbox) == 1


def test_forgot_ip_limit_is_generic_even_across_addresses(site, mailbox):
    client, _ = site
    for _ in range(5):
        submit(client, "/forgot-password", email="unknown@example.org")
    assert auth.FORGOT_MESSAGE in submit(client, "/forgot-password", email=ADDRESS).text
    assert not mailbox


def test_reset_preview_purpose_expiry_and_replay(site, mailbox, caplog):
    client, sessions = site
    login(client)
    device = TestClient(client.app, follow_redirects=False)
    submit(client, "/forgot-password", email=ADDRESS)
    token = link(mailbox)
    assert f"https://localhost/confirm/reset#{token}" in mailbox[-1][2]
    digest = sha256(token.encode()).hexdigest()
    for _ in range(2):
        preview = device.get("/confirm/reset")
        assert (
            preview.status_code == 200
            and preview.headers["referrer-policy"] == "no-referrer"
        )
    assert "invalid or has expired" in redeem(device, "invite", token).text
    assert "15 to 256" in redeem(device, "reset", token, "short").text
    with sessions() as db:
        grant = db.get(AccountLink, digest)
        assert grant and grant.target == ADDRESS
        remaining = grant.expires_at.replace(tzinfo=UTC) - datetime.now(UTC)
        assert timedelta(minutes=19) < remaining <= timedelta(minutes=20)
        grant.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        db.commit()
    assert "invalid or has expired" in redeem(device, "reset", token).text
    submit(client, "/forgot-password", email=ADDRESS)
    fresh = link(mailbox)
    assert fresh != token
    assert redeem(device, "reset", fresh).headers["location"].startswith("/login")
    assert "invalid or has expired" in redeem(device, "reset", fresh).text
    assert device.get("/home").headers["location"] == "/login"
    assert client.get("/home").headers["location"] == "/login"
    assert "password was reset" in mailbox[-1][2]
    assert NEW not in str(mailbox) and PASSWORD not in str(mailbox)
    assert all(value not in caplog.text for value in (NEW, PASSWORD, token, fresh))
    assert login(device, password=NEW).headers["location"] == "/home"


def test_change_address_requires_verification_and_notifies_old_address(site, mailbox):
    client, sessions = site
    login(client)
    new_address = "personal@example.org"
    submit(client, "/account/email", email=new_address, current_password="wrong")
    submit(
        client, "/account/email", email="USER2@example.com", current_password=PASSWORD
    )
    submit(
        client,
        "/account/email",
        email="default_email@gmail.com",
        current_password=PASSWORD,
    )
    assert not mailbox
    submit(client, "/account/email", email=new_address, current_password=PASSWORD)
    token = link(mailbox)
    assert mailbox[-1][0] == new_address
    assert ADDRESS in client.get("/account").text
    submit(client, "/forgot-password", email=ADDRESS)
    reset = link(mailbox)
    assert mailbox[-1][0] == ADDRESS
    assert redeem(client, "email", token).status_code == 303
    assert mailbox[-2][0] == ADDRESS and "address changed" in mailbox[-2][2]
    assert "invalid or has expired" in redeem(client, "reset", reset).text
    assert login(client, email=new_address).status_code == 303
    with sessions() as db:
        user = db.get(User, 1)
        assert (
            user
            and user.email == ADDRESS
            and user.personal_email == "personal@example.com"
        )


def test_unverified_member_enrolls_before_access(site, mailbox):
    client, sessions = site
    with sessions.begin() as db:
        db.get_one(User, 1).email_verified = False
    submit(client, "/forgot-password", email=ADDRESS)
    assert not mailbox
    assert login(client).headers["location"] == "/enroll"
    assert client.get("/dashboard").headers["location"] == "/enroll"
    assert client.get("/edit-profile").headers["location"] == "/enroll"
    assert client.get(f"/draft-submissions/{uuid4()}").status_code == 401
    submit(
        client, "/account/email", current_password=PASSWORD, email="private@example.org"
    )
    assert redeem(client, "enroll", link(mailbox)).status_code == 303
    assert (
        login(client, email="private@example.org", password=NEW).headers["location"]
        == "/home"
    )
    assert "User 1" in client.get("/home").text


def test_invite_resend_disable_and_club_recovery_keep_claims(site, mailbox):
    client, sessions = site
    login(client)
    draft = str(uuid4())
    with sessions.begin() as db:
        now = datetime.now(UTC)
        db.add(
            DraftSubmission(
                user_id=1,
                draft_id=draft,
                status="processing",
                created_at=now,
                updated_at=now,
            )
        )
    submit(client, "/forgot-password", email=ADDRESS)
    reset = link(mailbox)
    with sessions() as db:
        accounts.disable(db, 1)
        assert db.get(DraftSubmission, (1, draft)) is not None
        assert db.scalar(select(AccountLink)) is None
    stale = dict(client.cookies)
    for page in (
        "/home",
        "/account",
        "/edit-profile",
        "/dashboard",
        "/download-excel",
        "/success",
    ):
        client.cookies.update(stale)
        assert client.get(page).headers["location"] == "/login"
    assert "invalid or has expired" in redeem(client, "reset", reset).text
    assert login(client).status_code == 200
    with sessions() as db:
        assert accounts.invite(db, "recovered@example.org", 1) == (1, True)
        original = link(mailbox)
        assert accounts.resend(db, 1)
        replacement = link(mailbox)
    assert "invalid or has expired" in redeem(client, "invite", original).text
    assert redeem(client, "invite", replacement).status_code == 303
    assert (
        login(client, email="recovered@example.org", password=NEW).headers["location"]
        == "/home"
    )
    assert client.get(f"/draft-submissions/{draft}").json()["user_id"] == 1
    with sessions() as db:
        assert db.get_one(User, 1).void_cheque == b"%PDF-test"
        with pytest.raises(ValueError, match="unavailable"):
            accounts.invite(db, "RECOVERED@example.org")
        user_id, sent = accounts.invite(db, "invitee@example.org")
        assert sent
        invited = db.get_one(User, user_id)
        assert not invited.enabled and not invited.password_hash
        assert invited.email == invited.personal_email == ""
        token = link(mailbox)
        accounts.disable(db, user_id)
        with pytest.raises(ValueError, match="No pending"):
            accounts.resend(db, user_id)
    assert "invalid or has expired" in redeem(client, "invite", token).text
