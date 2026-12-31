"""Exercise local Argon2id auth, DB sessions, password links and /admin routes."""

import re
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import select

from src import accounts as operator
from src.db.models import AuthToken, Claim, Member, MemberSession
from src.services import accounts, reset_email
from tests.conftest import TEST_PASSWORD


def csrf(client, path="/login"):
    response = client.get(path)
    assert response.status_code == 200
    return re.findall('name="csrf_token" value="([^"]+)"', response.text)[0]


def login(client, email="user1@example.com", password=TEST_PASSWORD):
    return client.post(
        "/login",
        data={
            "csrf_token": csrf(client),
            "email": email,
            "password": password,
        },
    )


def test_login_logout_rotation_and_stale_cookie(site, caplog):
    client, sessions = site
    anonymous = csrf(client)
    response = login(client)
    assert response.status_code == 303 and response.headers["location"] == "/home"
    first = csrf(client, "/home")
    assert first != anonymous
    assert client.get("/logout").status_code == 405
    assert client.post("/logout", data={"csrf_token": anonymous}).status_code == 403
    assert client.get("/home").status_code == 200
    stale = dict(client.cookies)
    assert (
        client.post("/logout", data={"csrf_token": first}).headers["location"]
        == "/login"
    )
    # Replaying a stale cookie must fail because the DB session row was deleted.
    client.cookies.update(stale)
    assert client.get("/home").headers["location"] == "/login"
    assert client.get("/api/drafts/current").status_code == 401
    assert TEST_PASSWORD not in caplog.text
    with sessions() as db:
        assert db.query(MemberSession).count() == 0


def test_invalid_credentials_clear_previous_session(site):
    client, _ = site
    assert login(client).status_code == 303
    assert client.get("/home").status_code == 200
    failed = client.post(
        "/login",
        data={
            "csrf_token": csrf(client, "/login"),
            "email": "user1@example.com",
            "password": "wrong-password",
        },
    )
    assert failed.status_code == 401
    assert "Incorrect email or password." in failed.text
    assert "wrong-password" not in failed.text
    assert client.get("/home").headers["location"] == "/login"


def test_disabled_or_uninitialized_account_cannot_sign_in(site):
    client, sessions = site
    with sessions.begin() as db:
        db.get(Member, 1).enabled = False
        db.get(Member, 2).password_hash = None
    assert login(client, "user1@example.com").status_code == 401
    assert login(client, "user2@example.com").status_code == 401
    assert login(client, "unknown@example.com").status_code == 401


@pytest.mark.parametrize(
    "path",
    [
        "/login",
        "/logout",
        "/account",
        "/password-reset",
        "/set-password",
        "/edit-profile",
        "/admin/members/invite",
    ],
)
def test_every_write_requires_csrf(signed_in_client, path):
    files = (
        {"receipt": ("receipt.pdf", b"%PDF-fixture", "application/pdf")}
        if path == "/edit-profile"
        else None
    )
    for data in ({}, {"csrf_token": "wrong"}):
        assert signed_in_client.post(path, data=data, files=files).status_code == 403


def test_change_password_revokes_all_sessions(site):
    client, sessions = site
    assert login(client).status_code == 303
    # Open a second session for the same account.
    with sessions.begin() as db:
        other_sid, session = accounts.create_session(db, 1)
        other_csrf = session.csrf_token
        assert accounts.load_session(db, other_sid, other_csrf) is not None

    bad = client.post(
        "/account",
        data={
            "csrf_token": csrf(client, "/account"),
            "current_password": "wrong",
            "new_password": "NewPassword123!",
        },
    )
    assert bad.status_code == 401
    assert "Incorrect current password." in bad.text

    short = client.post(
        "/account",
        data={
            "csrf_token": csrf(client, "/account"),
            "current_password": TEST_PASSWORD,
            "new_password": "short",
        },
    )
    assert short.status_code == 422

    ok = client.post(
        "/account",
        data={
            "csrf_token": csrf(client, "/account"),
            "current_password": TEST_PASSWORD,
            "new_password": "NewPassword123!",
        },
    )
    assert ok.status_code == 303
    assert ok.headers["location"] == "/login?notice=password_updated"
    assert client.get("/home").headers["location"] == "/login"
    with sessions() as db:
        assert db.query(MemberSession).count() == 0
        assert accounts.load_session(db, other_sid, other_csrf) is None
    assert login(client, password=TEST_PASSWORD).status_code == 401
    assert login(client, password="NewPassword123!").status_code == 303


def test_invite_and_reset_token_safe_on_get_and_single_use_on_post(site):
    client, sessions = site
    with sessions.begin() as db:
        user, token = accounts.invite_member(db, "NewMember@Example.org")
        member_id = user.id

    # Repeated GETs (e.g. Microsoft Safe Links scanners) must not burn the token.
    for _ in range(3):
        page = client.get(f"/set-password?token={token}")
        assert page.status_code == 200
        assert "newmember@example.org" in page.text

    mismatch = client.post(
        "/set-password",
        data={
            "csrf_token": csrf(client, f"/set-password?token={token}"),
            "token": token,
            "password": "BrandNewPassword1!",
            "confirm_password": "DifferentPassword1!",
        },
    )
    assert mismatch.status_code == 422
    assert "do not match" in mismatch.text

    redeem = client.post(
        "/set-password",
        data={
            "csrf_token": csrf(client, f"/set-password?token={token}"),
            "token": token,
            "password": "BrandNewPassword1!",
            "confirm_password": "BrandNewPassword1!",
        },
    )
    assert redeem.status_code == 303 and redeem.headers["location"] == "/home"
    assert client.get("/api/drafts/current").json()["owner"] == member_id

    # Second GET or POST with the same token fails.
    assert client.get(f"/set-password?token={token}").status_code == 400
    assert (
        client.post(
            "/set-password",
            data={
                "csrf_token": csrf(client, "/login"),
                "token": token,
                "password": "AnotherPassword1!",
                "confirm_password": "AnotherPassword1!",
            },
        ).status_code
        == 400
    )


def test_expired_token_rejected(site):
    client, sessions = site
    with sessions.begin() as db:
        token = accounts.create_auth_token(db, 1, "reset")
        row = db.scalars(select(AuthToken)).one()
        row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    assert client.get(f"/set-password?token={token}").status_code == 400


@pytest.fixture
def outbox(site, monkeypatch):
    _, sessions = site
    sent = Mock()
    monkeypatch.setattr(reset_email, "SessionLocal", sessions)
    monkeypatch.setattr(reset_email, "mail_available", lambda: True)
    monkeypatch.setattr(reset_email, "gmail_sender", lambda: nullcontext(sent))
    return sent


def test_password_reset_gmail_and_rate_limits(site, outbox, caplog):
    client, sessions = site
    sent = outbox
    # Disabled and unknown emails still return 202 without sending.
    with sessions.begin() as db:
        db.get(Member, 2).enabled = False
    for addr in ("unknown@example.com", "user2@example.com"):
        resp = client.post(
            "/password-reset",
            data={"csrf_token": csrf(client, "/forgot-password"), "email": addr},
        )
        assert resp.status_code == 202
    sent.assert_not_called()

    # Valid email triggers background send, up to 3/hour per address.
    for _ in range(3):
        resp = client.post(
            "/password-reset",
            data={
                "csrf_token": csrf(client, "/forgot-password"),
                "email": "USER1@example.com",
            },
        )
        assert resp.status_code == 202
    assert sent.call_count == 3
    assert "user1@example.com" not in caplog.text

    fourth = client.post(
        "/password-reset",
        data={
            "csrf_token": csrf(client, "/forgot-password"),
            "email": "user1@example.com",
        },
    )
    assert fourth.status_code == 429
    assert sent.call_count == 3


def test_password_reset_returns_503_without_mail(site):
    client, _ = site
    resp = client.post(
        "/password-reset",
        data={
            "csrf_token": csrf(client, "/forgot-password"),
            "email": "user1@example.com",
        },
    )
    assert resp.status_code == 503


def test_admin_requires_admin_role(site):
    client, sessions = site
    assert login(client, "user1@example.com").status_code == 303
    assert client.get("/admin/members").status_code == 403
    assert client.get("/admin/deliveries").status_code == 403

    with sessions.begin() as db:
        db.get(Member, 1).role = "admin"
    assert client.get("/admin/members").status_code == 200
    assert "Admin dashboard" in client.get("/home").text


def test_enabled_member_needs_no_invitation_to_request_first_password(site, outbox):
    client, sessions = site
    with sessions.begin() as db:
        db.get(Member, 1).role = "admin"
        db.get(Member, 2).password_hash = None
    assert login(client).status_code == 303
    directory = client.get("/admin/members?q=user2")
    assert "Needs password" in directory.text
    assert ">Send invitation</button>" in directory.text
    assert "Resend invitation" not in directory.text
    token = csrf(client, "/forgot-password")
    outbox.assert_not_called()
    response = client.post(
        "/password-reset",
        data={"csrf_token": token, "email": "user2@example.com"},
    )
    assert response.status_code == 202
    outbox.assert_called_once()
    assert outbox.call_args.args[0] == "user2@example.com"
    with sessions() as db:
        link = db.scalars(select(AuthToken).where(AuthToken.member_id == 2)).one()
        assert link.purpose == "invite"


def test_admin_member_lifecycle_and_last_admin_guard(site, outbox):
    client, sessions = site
    with sessions.begin() as db:
        db.get(Member, 1).role = "admin"
    assert login(client, "user1@example.com").status_code == 303

    # Mail is delivered to each recipient without disclosing the link to the officer.
    invite = client.post(
        "/admin/members/invite",
        data={
            "csrf_token": csrf(client, "/admin/members"),
            "emails": "alice@mcmaster.ca\nbob@gmail.com",
        },
    )
    assert invite.status_code == 303 and invite.headers["location"] == "/admin/members"
    page = client.get("/admin/members")
    assert "Queued 2 invitation emails." in page.text
    assert [c.args[0] for c in outbox.call_args_list] == [
        "alice@mcmaster.ca",
        "bob@gmail.com",
    ]
    assert "/set-password?token=" not in page.text
    assert page.text.count("Gmail accepted the email on") == 2

    # Cannot disable or demote the last enabled admin.
    client.post(
        "/admin/members/1/toggle-enabled",
        data={"csrf_token": csrf(client, "/admin/members"), "enabled": "false"},
    )
    assert "last active admin" in client.get("/admin/members").text
    client.post(
        "/admin/members/1/role",
        data={"csrf_token": csrf(client, "/admin/members"), "role": "member"},
    )
    assert "last active admin" in client.get("/admin/members").text

    # Disable member 2 and verify their session is immediately invalidated.
    with sessions.begin() as db:
        sid2, session = accounts.create_session(db, 2)
        other_csrf = session.csrf_token
        assert accounts.load_session(db, sid2, other_csrf) is not None
    client.post(
        "/admin/members/2/toggle-enabled",
        data={"csrf_token": csrf(client, "/admin/members"), "enabled": "false"},
    )
    with sessions() as db:
        assert not db.get(Member, 2).enabled
        assert accounts.load_session(db, sid2, other_csrf) is None

    # Re-enabling the member must not revive their old session.
    client.post(
        "/admin/members/2/toggle-enabled",
        data={"csrf_token": csrf(client, "/admin/members"), "enabled": "true"},
    )
    with sessions() as db:
        assert db.get(Member, 2).enabled
        assert accounts.load_session(db, sid2, other_csrf) is None
    client.post(
        "/admin/members/2/reset-link",
        data={"csrf_token": csrf(client, "/admin/members")},
    )
    assert "/set-password?token=" not in client.get("/admin/members").text
    assert outbox.call_args.args[0] == "user2@example.com"
    assert (
        client.post(
            "/admin/members/2/login-email",
            data={
                "csrf_token": csrf(client, "/admin/members"),
                "login_email": "other@example.org",
            },
        ).status_code
        == 404
    )
    with sessions() as db:
        assert db.get(Member, 2).login_email == "user2@example.com"


def test_admin_deliveries_view_and_resume(site, monkeypatch):
    from src import delivery_admin

    client, sessions = site
    ref = str(uuid4())
    now = datetime.now(UTC)
    with sessions.begin() as db:
        db.get(Member, 1).role = "admin"
        db.add(
            Claim(
                reference=ref,
                member_id=2,
                idempotency_key=str(uuid4()),
                request_hash="a" * 64,
                accepted_at=now,
                available_at=now,
                profile={"name": "User 2"},
                total_cad="125.00",
                drive_parent="root",
                sheet_id="sheet",
                sheet_tab="Test Responses",
                status="needs_review",
                attempts=6,
                last_error="TimeoutError",
            )
        )
    monkeypatch.setattr(delivery_admin, "SessionLocal", sessions)
    assert login(client, "user1@example.com").status_code == 303
    page = client.get("/admin/deliveries")
    assert page.status_code == 200
    assert ref in page.text and "TimeoutError" in page.text

    resumed = client.post(
        f"/admin/deliveries/{ref}/resume",
        data={
            "csrf_token": csrf(client, "/admin/deliveries"),
            "reason": "Google recovered",
        },
    )
    assert resumed.status_code == 303
    with sessions() as db:
        claim = db.get(Claim, ref)
        assert claim is not None and claim.status == "received"


def test_cli_make_admin_invite_and_disable(site, monkeypatch, capsys, outbox):
    _, sessions = site
    monkeypatch.setattr(operator, "SessionLocal", sessions)

    monkeypatch.setattr("sys.argv", ["accounts", "make-admin", "user1@example.com"])
    operator.main()
    with sessions() as db:
        assert db.get(Member, 1).role == "admin"

    monkeypatch.setattr("sys.argv", ["accounts", "invite-new", "cli@example.org"])
    operator.main()
    out = capsys.readouterr().out
    assert "/set-password?token=" not in out
    assert outbox.call_args.args[0] == "cli@example.org"

    monkeypatch.setattr("sys.argv", ["accounts", "disable", "2"])
    operator.main()
    with sessions() as db:
        assert not db.get(Member, 2).enabled


@pytest.mark.parametrize("event", ["password", "address", "disable", "promote"])
def test_account_changes_invalidate_links_and_sessions(site, event):
    client, sessions = site
    assert login(client).status_code == 303
    with sessions.begin() as db:
        token = accounts.create_auth_token(db, 1, "reset")
    with sessions.begin() as db:
        if event == "password":
            assert accounts.change_password(db, 1, TEST_PASSWORD, "NewPassphrase!")
        elif event == "address":
            accounts.update_member_login_email(db, 1, "new@example.org")
        elif event == "promote":
            accounts.set_member_role(db, 1, "admin")
        else:
            accounts.set_member_enabled(db, 1, False)
            accounts.set_member_enabled(db, 1, True)
    assert client.get(f"/set-password?token={token}").status_code == 400
    assert client.get("/api/drafts/current").status_code == 401
    if event == "address":
        assert login(client, "new@example.org").status_code == 401


def test_reset_uses_trusted_origin_and_requires_fresh_login(site, outbox):
    client, sessions = site
    assert login(client).status_code == 303
    stale = dict(client.cookies)
    with sessions.begin() as db:
        previous = accounts.create_auth_token(db, 1, "reset")
    response = client.post(
        "/password-reset",
        data={
            "email": "user1@example.com",
            "csrf_token": csrf(client, "/forgot-password"),
        },
        headers={"X-Forwarded-Host": "untrusted.example.org"},
    )
    assert response.status_code == 202
    address, _, body = outbox.call_args.args
    assert address == "user1@example.com"
    assert "20 minutes" in body and "untrusted" not in body
    token = re.findall(r"https://localhost/set-password\?token=([\w-]+)", body)[0]
    assert client.get("/set-password?token=" + previous).status_code == 400
    assert token not in response.text
    with sessions() as db:
        record = db.scalars(select(AuthToken)).one()
        assert record.token_hash == accounts.hash_token(token)
        assert record.expires_at - record.created_at == timedelta(minutes=20)
    changed = client.post(
        "/set-password",
        data={
            "csrf_token": csrf(client, "/set-password?token=" + token),
            "token": token,
            "password": "FreshPasscode123",
            "confirm_password": "FreshPasscode123",
        },
    )
    assert changed.headers["location"] == "/login?notice=password_updated"
    assert outbox.call_count == 2
    assert "FreshPasscode123" not in str(outbox.call_args)
    assert client.get("/home").headers["location"] == "/login"
    client.cookies.update(stale)
    assert client.get("/api/drafts/current").status_code == 401
    assert login(client, password="FreshPasscode123").status_code == 303


def test_mail_outage_does_not_expose_link_or_break_login(site, outbox, caplog):
    client, sessions = site
    with sessions.begin() as db:
        db.get(Member, 1).role = "admin"
    outbox.side_effect = OSError("Do not log provider payloads")
    assert login(client).status_code == 303
    client.post(
        "/admin/members/invite",
        data={
            "csrf_token": csrf(client, "/admin/members"),
            "emails": "new@example.org, invalid, NEW@example.org",
        },
    )
    page = client.get("/admin/members")
    assert "Invitation email unconfirmed" in page.text
    assert "invalid</strong> Invalid email address." in page.text
    assert "NEW@example.org</strong> Repeated in this list." in page.text
    assert "Skipped invitations" not in client.get("/admin/members").text
    assert "Do not log" not in caplog.text
    assert "/set-password?token=" not in caplog.text + page.text
    with sessions() as db:
        member = db.scalars(
            select(Member).where(Member.login_email == "new@example.org")
        ).one()
        assert member.password_hash is None
    assert login(client).status_code == 303


def test_returning_member_requires_approval_and_retains_ownership(site, outbox):
    client, sessions = site
    with sessions.begin() as db:
        db.get(Member, 1).role = "admin"
        returning = db.get(Member, 2)
        returning.enabled = False
        returning.login_email = "returning@example.org"
        returning.password_hash = None
        evidence = returning.signature_data, returning.void_cheque
    reset_email.deliver_reset("returning@example.org")
    outbox.assert_not_called()
    assert login(client).status_code == 303
    client.post(
        "/admin/members/2/toggle-enabled",
        data={"csrf_token": csrf(client, "/admin/members"), "enabled": "true"},
    )
    assert outbox.call_args.args[0] == "returning@example.org"
    token = re.findall(r"token=([\w-]+)", outbox.call_args.args[2])[0]
    with sessions.begin() as db:
        member = accounts.consume_auth_token_and_set_password(db, token, TEST_PASSWORD)
        assert member is not None and member.id == 2
        assert (member.signature_data, member.void_cheque) == evidence
    assert login(client, "returning@example.org").status_code == 303
    assert client.get("/api/drafts/current").json()["owner"] == 2
    reset_email.deliver_reset("user2@example.com")
    assert outbox.call_count == 1


def test_member_cannot_administer_accounts_or_deliveries(site, outbox):
    client, sessions = site
    assert login(client).status_code == 303
    token = csrf(client, "/home")
    for path, fields in (
        ("members/invite", {"emails": "unauthorized@example.org"}),
        ("members/2/reset-link", {}),
        ("members/1/role", {"role": "admin"}),
        ("members/2/toggle-enabled", {"enabled": "false"}),
        (f"deliveries/{uuid4()}/resume", {}),
    ):
        response = client.post(f"/admin/{path}", data={"csrf_token": token, **fields})
        assert response.status_code == 403
        assert "Admin access required" in response.text
    outbox.assert_not_called()
    with sessions() as db:
        assert db.get(Member, 1).role == "member"
        assert db.get(Member, 2).enabled
        assert db.query(Member).count() == 2


def test_cli_bootstrap_requires_mailbox_control(site, outbox, monkeypatch, capsys):
    client, sessions = site
    monkeypatch.setattr(operator, "SessionLocal", sessions)
    with sessions.begin() as db:
        officer = db.get(Member, 1)
        officer.enabled = False
        officer.password_hash = None

    monkeypatch.setattr("sys.argv", ["accounts", "make-admin", "user1@example.com"])
    operator.main()
    assert login(client).status_code == 401
    body = outbox.call_args.args[2]
    token = re.findall(r"token=([\w-]+)", body)[0]
    assert token not in capsys.readouterr().out
    with sessions.begin() as db:
        officer = accounts.consume_auth_token_and_set_password(db, token, TEST_PASSWORD)
        assert officer and officer.id == 1 and officer.role == "admin"
    assert login(client).status_code == 303
    assert client.get("/admin/members").status_code == 200


def test_no_mail_does_not_create_stranded_accounts(site):
    client, sessions = site
    with sessions.begin() as db:
        db.get(Member, 1).role = "admin"
    login(client)
    client.post(
        "/admin/members/invite",
        data={
            "csrf_token": csrf(client, "/admin/members"),
            "emails": "proposed@example.org",
        },
    )
    assert "No accounts created" in client.get("/admin/members").text
    with sessions() as db:
        assert db.query(Member).count() == 2


def test_large_skip_report_is_private_and_shown_once(site, outbox):
    client, sessions = site
    with sessions.begin() as db:
        db.get(Member, 1).role = "admin"
    login(client)
    entries = ["bad<address>", "user2@example.com"] + [
        f"{'x' * 56}{index}@example.org" for index in range(48)
    ]
    result = client.post(
        "/admin/members/invite",
        data={
            "csrf_token": csrf(client, "/admin/members"),
            "emails": "\n".join(entries),
        },
    )
    assert result.status_code == 303
    assert len(result.headers["set-cookie"]) < 1024
    assert outbox.call_count == 48
    first = client.get("/admin/members")
    assert "bad&lt;address&gt;" in first.text
    assert (
        "user2@example.com</strong> An account with that sign-in email already exists."
        in first.text
    )
    result = client.post(
        "/admin/members/invite",
        data={
            "csrf_token": csrf(client, "/admin/members"),
            "emails": "\n".join(entries),
        },
    )
    assert result.status_code == 303 and len(result.headers["set-cookie"]) < 1024
    assert outbox.call_count == 48
    page = client.get("/admin/members")
    assert "Skipped invitations (50)" in page.text
    assert page.text.count("An account with that sign-in email already exists.") == 49
    assert "Skipped invitations" not in client.get("/admin/members").text
    with sessions() as db:
        assert db.scalars(select(MemberSession)).one().skipped_invites is None


def test_invite_batch_reuses_gmail_and_continues_after_one_failure(
    site, monkeypatch, caplog
):
    from types import SimpleNamespace

    from src.models.google_auth import GmailGrant
    from tests.google_http import mock_send, reply

    client, sessions = site
    with sessions.begin() as db:
        db.get(Member, 1).role = "admin"
    grant = GmailGrant(
        email="club@example.org",
        client_id="client",
        client_secret="secret",
        refresh_token="test",
    )
    config = SimpleNamespace(gmail_grant=grant, public_origin="https://example.org")
    monkeypatch.setattr(reset_email, "get_settings", lambda: config)
    monkeypatch.setattr(reset_email, "SessionLocal", sessions)
    send = mock_send(monkeypatch)
    send.side_effect = [
        reply(
            {
                "access_token": "synthetic",
                "expires_in": 3600,
                "scope": " ".join(GmailGrant.scopes),
            }
        ),
        reply({"id": "one"}),
        OSError("private payload"),
        reply({"id": "three"}),
    ]
    login(client)
    client.post(
        "/admin/members/invite",
        data={
            "csrf_token": csrf(client, "/admin/members"),
            "emails": "one@example.org,two@example.org,three@example.org",
        },
    )
    token_url, *deliveries = [call.args[0].url for call in send.call_args_list]
    assert token_url == "https://oauth2.googleapis.com/token"
    assert (
        deliveries
        == ["https://gmail.googleapis.com/gmail/v1/users/me/messages/send"] * 3
    )
    assert "private payload" not in caplog.text
    with sessions() as db:
        assert db.execute(
            select(Member.login_email, AuthToken.sent_at.is_not(None))
            .join(AuthToken)
            .order_by(Member.id)
        ).all() == [
            ("one@example.org", True),
            ("two@example.org", False),
            ("three@example.org", True),
        ]
