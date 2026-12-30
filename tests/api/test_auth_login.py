"""Clerk login, club approval and session boundaries, with no live network."""

import re
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from sqlalchemy import select

from src import accounts as operator
from src.db.models import User
from tests.ops.clerk_stub import FakeClerk


def csrf(client, path="/login"):
    response = client.get(path)
    assert response.status_code == 200
    return re.findall('name="csrf_token" value="([^"]+)"', response.text)[0]


def login(client, token):
    return client.post(
        "/login",
        data={"csrf_token": csrf(client)},
        headers={"Authorization": "Bearer " + token},
    )


def test_login_logout_rotation_and_stale_cookie(site, clerk, caplog):
    client, _ = site
    anonymous = csrf(client)
    token = clerk.token()
    assert login(client, token).status_code == 204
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
    client.cookies.update(stale)
    assert client.get("/home").headers["location"] == "/login"
    assert login(client, token).status_code == 401
    assert token not in caplog.text


def test_no_local_password_routes_or_cookie_fallback(site, clerk):
    client, _ = site
    page = client.get("/login")
    assert "test.clerk.invalid" in page.text and "sk_test_" not in page.text
    assert "password" not in page.text
    client.cookies.set("__session", clerk.token())
    assert (
        client.post(
            "/login",
            data={
                "email": "user1@example.com",
                "password": "guess",
                "csrf_token": csrf(client),
            },
        ).status_code
        == 401
    )
    assert client.get("/home").headers["location"] == "/login"
    for path in (
        "/forgot-password",
        "/enroll",
        "/confirm/reset",
        "/account/password",
        "/account/email",
        "/sign-up",
        "/fixture/token/1",
    ):
        assert client.get(path).status_code == 404
        assert client.post(path, data={"csrf_token": csrf(client)}).status_code == 404


@pytest.mark.parametrize(
    "path", ["/login", "/logout", "/edit-profile", "/submit-all-requests"]
)
def test_every_write_requires_csrf(signed_in_client, path):
    files = (
        {"receipt": ("receipt.pdf", b"%PDF-fixture", "application/pdf")}
        if path in {"/edit-profile", "/submit-all-requests"}
        else None
    )
    for data in ({}, {"csrf_token": "wrong"}):
        assert signed_in_client.post(path, data=data, files=files).status_code == 403


@pytest.mark.parametrize(
    "changes",
    [
        {"iss": "https://other.clerk.invalid"},
        {"azp": "https://malicious.invalid"},
        {"azp": None},
        {"exp": 1},
        {"sid": None},
        {"sid": "sess_2_other"},
        {"act": {"sub": "user_admin"}},
    ],
)
def test_invalid_session_claims(site, clerk, changes):
    client, _ = site
    assert login(client, clerk.token(**changes)).status_code == 401
    assert client.get("/api/drafts/current").status_code == 401


def test_invalid_signature_and_non_session_tokens(site):
    client, _ = site
    for token in (FakeClerk().token(), "bad.jwt", "ak_fixture", "oat_fixture"):
        assert login(client, token).status_code == 401


@pytest.mark.parametrize("approval", [None, True, "1", 0, -1, 9999])
def test_no_implicit_enrollment_even_with_matching_contacts(site, clerk, approval):
    client, sessions = site
    with sessions.begin() as db:
        member = db.get(User, 1)
        member.enabled = False
        member.clerk_user_id = None
    user = clerk.user("user_1")
    user.private_metadata = {"purchase_member": approval}
    user.public_metadata = {"purchase_member": 1}
    user.unsafe_metadata = {"purchase_member": 1}
    clerk.users.get = Mock(return_value=user)
    assert login(client, clerk.token()).status_code == 403
    with sessions() as db:
        assert db.get(User, 1).clerk_user_id is None
        assert db.query(User).count() == 2


def test_returning_member_binding_preserves_documents_and_cannot_move(site, clerk):
    client, sessions = site
    with sessions.begin() as db:
        member = db.get(User, 1)
        member.enabled = False
        member.clerk_user_id = None
        docs = member.signature_data, member.void_cheque
    user = clerk.user("user_3")
    user.private_metadata = {"purchase_member": 1}
    clerk.users.get = Mock(return_value=user)
    user.external_id = "purchase:2"
    assert login(client, clerk.token(3)).status_code == 403
    user.external_id = "purchase:1"
    user.email_addresses[0].verification.status = "unverified"
    assert login(client, clerk.token(3)).status_code == 401
    user.email_addresses[0].verification.status = "verified"
    assert login(client, clerk.token(3)).status_code == 204
    assert client.get("/api/drafts/current").json()["owner"] == 1
    fields = {
        "csrf_token": csrf(client, "/home"),
        "name": "Member",
        "email": "finance@example.org",
        "personal_email": "transfer@example.org",
        "team": "Power",
        "address": "Example",
        "login_email": "spoof@example.org",
        "clerk_user_id": "user_2",
        "purchase_member": "2",
    }
    assert client.post("/edit-profile", data=fields).status_code == 303
    with sessions() as db:
        member = db.get(User, 1)
        assert (member.signature_data, member.void_cheque) == docs
        assert member.clerk_user_id == "user_3"
        assert member.login_email == "user3@example.com"
        assert member.email == "finance@example.org"
    user.private_metadata = {"purchase_member": 2}
    assert login(client, clerk.token(3)).status_code == 403
    clerk.users.get = clerk.user
    assert login(client, clerk.token(1)).status_code == 403


def test_new_invitation_only_provisions_once(site, clerk):
    client, sessions = site
    assert login(client, clerk.token(5)).status_code == 204
    assert login(client, clerk.token(5)).status_code == 204
    with sessions() as db:
        member = db.scalars(select(User).where(User.clerk_user_id == "user_5")).one()
        assert member.id not in (1, 2) and member.enabled
        assert not member.email and not member.personal_email and not member.void_cheque


def test_unverified_primary_and_banned_users_denied(site, clerk):
    client, _ = site
    user = clerk.user("user_1")
    clerk.users.get = Mock(return_value=user)
    user.email_addresses[0].verification.status = "unverified"
    assert login(client, clerk.token()).status_code == 401
    user.email_addresses[0].verification.status = "verified"
    user.banned = True
    assert login(client, clerk.token()).status_code == 401


@pytest.mark.parametrize(
    "state", ["revoked", "pending", "expired", "subject_changed", "impersonating"]
)
def test_clerk_status_checked_on_every_request(site, clerk, state):
    client, _ = site
    assert login(client, clerk.token(sid="sess_1_first")).status_code == 204
    session = clerk.session("sess_1_first")
    if state == "expired":
        session.expire_at = 1
    elif state == "subject_changed":
        session.user_id = "user_2"
    elif state == "impersonating":
        session.actor = {"sub": "user_2"}
    else:
        session.status = state
    clerk.sessions.get = Mock(return_value=session)
    assert client.get("/api/drafts/current").status_code == 401
    assert client.get("/home").headers["location"] == "/login"


def test_disable_preserves_profile_and_blocks_fresh_login(site, clerk, monkeypatch):
    client, sessions = site
    assert login(client, clerk.token()).status_code == 204
    monkeypatch.setattr(operator, "SessionLocal", sessions)
    old = dict(client.cookies)
    monkeypatch.setattr("sys.argv", ["accounts", "disable", "1"])
    operator.main()
    assert client.get("/edit-profile").headers["location"] == "/login"
    assert login(client, clerk.token()).status_code == 403
    with sessions() as db:
        assert db.get(User, 1).void_cheque == b"%PDF-test"
    monkeypatch.setattr("sys.argv", ["accounts", "enable", "1"])
    operator.main()
    client.cookies.update(old)
    assert client.get("/home").headers["location"] == "/login"
    assert login(client, clerk.token()).status_code == 204


def test_invite_new_scoped_to_blank_profiles(site, clerk, monkeypatch, capsys):
    _, sessions = site
    monkeypatch.setattr(operator, "SessionLocal", sessions)
    clerk.invitations = SimpleNamespace(create=Mock(return_value="secret link"))
    monkeypatch.setattr("sys.argv", ["accounts", "invite-new", "USER1@example.com"])
    with pytest.raises(SystemExit, match="existing member"):
        operator.main()
    assert not clerk.invitations.create.called
    monkeypatch.setattr("sys.argv", ["accounts", "invite-new", "New@example.org"])
    operator.main()
    clerk.invitations.create.assert_called_once_with(
        request={
            "email_address": "new@example.org",
            "public_metadata": {"purchase_member": "new"},
        },
        retries=None,
    )
    assert "secret link" not in capsys.readouterr().out


def test_provider_outage_fails_closed_and_allows_retry(site, clerk, caplog):
    client, _ = site
    assert login(client, clerk.token()).status_code == 204
    old = dict(client.cookies)
    clerk.sessions.get = Mock(
        side_effect=httpx.ConnectTimeout("private provider details")
    )
    assert client.get("/api/drafts/current").status_code == 503
    assert client.get("/home").status_code == 503
    clerk.sessions.get = clerk.session
    assert client.get("/home").status_code == 200
    clerk.sessions.revoke = Mock(
        side_effect=httpx.ReadTimeout("private provider details")
    )
    result = client.post("/logout", data={"csrf_token": csrf(client, "/home")})
    assert "Sign-out incomplete" in result.text
    assert "private provider details" not in result.text + caplog.text
    client.cookies.update(old)
    assert client.get("/home").headers["location"] == "/login"


def test_rejected_switch_clears_previous_session(site, clerk):
    client, _ = site
    assert login(client, clerk.token()).status_code == 204
    assert login(client, clerk.token(0)).status_code == 403
    assert client.get("/api/drafts/current").status_code == 401


def test_old_cookie_and_session_version_cannot_authorize(site, clerk):
    client, sessions = site
    assert login(client, clerk.token()).status_code == 204
    cookie = client.cookies.get("purchase-v3")
    client.cookies.clear()
    client.cookies.set("purchase-v2", cookie)
    assert client.get("/home").headers["location"] == "/login"
    client.cookies.set("purchase-v3", cookie)
    with sessions.begin() as db:
        db.get(User, 1).session_version += 1
    assert client.get("/home").headers["location"] == "/login"


def test_expired_form_not_reported_as_denied_membership(site):
    client, _ = site
    assert client.post("/login").json() == {"error": "form_expired"}
