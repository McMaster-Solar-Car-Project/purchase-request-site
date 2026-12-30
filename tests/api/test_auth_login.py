"""Exercise the Firebase boundary with no remote requests."""

import re
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from firebase_admin import exceptions
from sqlalchemy import select

from src import accounts as operator
from src.db.models import User
from src.services import accounts
from tests.conftest import FakeFirebase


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


def test_login_logout_rotation_and_stale_cookie(site, firebase, caplog):
    client, _ = site
    anonymous = csrf(client)
    token = firebase.token()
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
    # Replaying a stale logout must not revoke a later sign-in.
    next_token = firebase.token()
    client.cookies.update(stale)
    assert client.post("/logout", data={"csrf_token": first}).status_code == 303
    assert next_token in firebase.tokens
    client.cookies.update(stale)
    assert client.get("/home").headers["location"] == "/login"
    assert login(client, token).status_code == 401
    assert token not in caplog.text


def test_no_local_password_routes_or_cookie_fallback(site, firebase):
    client, _ = site
    page = client.get("/login")
    assert "demo-purchase" in page.text and "private_key" not in page.text
    assert 'name="password"' not in page.text and "Sign up" not in page.text
    client.cookies.set("__session", firebase.token())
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
    "path",
    ["/login", "/logout", "/password-reset", "/edit-profile", "/submit-all-requests"],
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
        {"auth_time": 1},
        {"auth_time": int(time.time()) + 1000},
        {"auth_time": None},
        {"sub": None},
        {"sub": "missing"},
        {"firebase": {"sign_in_provider": "custom"}},
        {"firebase": {"sign_in_provider": "password", "tenant": "untrusted"}},
        {"email": "other@example.com"},
        {"email_verified": False},
    ],
)
def test_invalid_session_claims(site, firebase, changes):
    client, _ = site
    assert login(client, firebase.token(**changes)).status_code == 401
    assert client.get("/api/drafts/current").status_code == 401


def test_invalid_signature_and_non_session_tokens(site):
    client, _ = site
    for token in (FakeFirebase().token(), "bad.jwt", "ak_fixture", "oat_fixture"):
        assert login(client, token).status_code == 401


@pytest.mark.parametrize("approval", [None, True, "1", 0, -1, 9999])
def test_no_implicit_enrollment_even_with_matching_contacts(site, firebase, approval):
    client, sessions = site
    with sessions.begin() as db:
        member = db.get(User, 1)
        member.enabled = False
        member.firebase_uid = None
    user = firebase.users["purchase:1"]
    user.custom_claims = {"purchase_member": approval}
    assert login(client, firebase.token()).status_code == 403
    with sessions() as db:
        assert db.get(User, 1).firebase_uid is None
        assert db.query(User).count() == 2


def test_returning_member_binding_preserves_documents_and_cannot_move(site, firebase):
    client, sessions = site
    with sessions.begin() as db:
        member = db.get(User, 1)
        member.enabled = False
        member.firebase_uid = None
        docs = member.signature_data, member.void_cheque
    user = firebase.users["purchase:1"]
    user.custom_claims = {"purchase_member": 2}
    assert login(client, firebase.token()).status_code == 403
    user.custom_claims = {"purchase_member": 1}
    user.email_verified = False
    assert login(client, firebase.token()).status_code == 401
    user.email_verified = True
    assert login(client, firebase.token()).status_code == 204
    assert client.get("/api/drafts/current").json()["owner"] == 1
    fields = {
        "csrf_token": csrf(client, "/home"),
        "name": "Member",
        "email": "finance@example.org",
        "personal_email": "transfer@example.org",
        "team": "Power",
        "address": "Example",
        "login_email": "spoof@example.org",
        "firebase_uid": "user_2",
        "purchase_member": "2",
    }
    assert client.post("/edit-profile", data=fields).status_code == 303
    with sessions() as db:
        member = db.get(User, 1)
        assert (member.signature_data, member.void_cheque) == docs
        assert member.firebase_uid == "purchase:1"
        assert member.login_email == "user1@example.com"
        assert member.email == "finance@example.org"
    user.custom_claims = {"purchase_member": 2}
    assert login(client, firebase.token()).status_code == 403


def test_new_invitation_only_provisions_once(site, firebase):
    client, sessions = site
    assert login(client, firebase.token(5)).status_code == 204
    assert login(client, firebase.token(5)).status_code == 204
    with sessions() as db:
        member = db.scalars(select(User).where(User.firebase_uid == "new_5")).one()
        assert member.id not in (1, 2) and member.enabled
        assert not member.email and not member.personal_email and not member.void_cheque


@pytest.fixture
def console_user(firebase):
    user = firebase.users["new_5"]
    user.provider_data = [SimpleNamespace(provider_id="password")]
    user.custom_claims = None
    return user


def test_console_setup_creates_profile_only_on_verified_login(
    site, firebase, reset_sender, console_user, monkeypatch
):
    client, sessions = site
    firebase.get_user_by_email.return_value = console_user
    console_user.email_verified = False
    data = {"csrf_token": csrf(client), "email": console_user.email}
    assert client.post("/password-reset", data=data).status_code == 202
    assert reset_sender.call_args.args[1] == console_user.email
    assert login(client, firebase.token(5)).status_code == 401
    with sessions() as db:
        assert db.query(User).count() == 2

    console_user.email_verified = True
    assert login(client, firebase.token(5)).status_code == 204
    with sessions.begin() as db:
        member = db.scalars(select(User).filter_by(firebase_uid=console_user.uid)).one()
        assert member.login_email == console_user.email
        assert member.enabled and member.role == "member"
        assert member.name == member.email == member.personal_email == ""
        member.name = "Saved name"
        owner = member.id
    assert login(client, firebase.token(5)).status_code == 204
    # A bound session still checks Firebase revocation without another config read.
    monkeypatch.setattr(accounts, "admin_only_signup", Mock(side_effect=AssertionError))
    assert client.get("/api/drafts/current").json()["owner"] == owner
    assert 'value="Saved name"' in client.get("/edit-profile").text
    console_user.disabled = True
    assert client.get("/api/drafts/current").status_code == 401


@pytest.mark.parametrize(
    "reason",
    [
        "reserved",
        "interrupted",
        "provider",
        "claim",
        "duplicate",
        "unlinked",
        "disabled",
    ],
)
def test_console_onboarding_rejects_conflicts(
    site, firebase, reset_sender, console_user, reason
):
    client, sessions = site
    if reason == "reserved":
        console_user.uid = "purchase:3"
    elif reason == "interrupted":
        console_user.uid = "invite:unfinished"
    elif reason == "provider":
        console_user.provider_data.append(SimpleNamespace(provider_id="google.com"))
    elif reason == "claim":
        console_user.custom_claims = {"purchase_member": None}
    elif reason in ("duplicate", "unlinked"):
        console_user.email = "user1@example.com"
        if reason == "unlinked":
            with sessions.begin() as db:
                db.get(User, 1).firebase_uid = None
    else:
        with sessions.begin() as db:
            db.get(User, 1).firebase_uid = console_user.uid
            db.get(User, 1).enabled = False
    firebase.users[console_user.uid] = console_user
    firebase.get_user_by_email.return_value = console_user
    data = {"csrf_token": csrf(client), "email": console_user.email}
    assert client.post("/password-reset", data=data).status_code == 202
    reset_sender.assert_not_called()
    token = firebase.token(5, sub=console_user.uid, email=console_user.email)
    assert login(client, token).status_code == 403
    with sessions() as db:
        assert db.query(User).count() == 2


@pytest.mark.parametrize(
    ("disabled", "status"),
    [(True, 204), (False, 403), ("true", 403), ("missing", 503), (None, 503)],
)
def test_console_members_require_admin_only_project(
    site, firebase, reset_sender, console_user, monkeypatch, disabled, status
):
    client, sessions = site
    firebase.get_user_by_email.return_value = console_user
    settings = SimpleNamespace(is_testing=False, firebase_project_id="club")
    monkeypatch.setattr(accounts, "get_settings", lambda: settings)
    monkeypatch.setattr(accounts, "firebase_app", MagicMock())
    service = MagicMock()
    monkeypatch.setattr(accounts, "build", Mock(return_value=service))
    read = service.__enter__.return_value.projects.return_value.getConfig
    if disabled is None:
        read.return_value.execute.side_effect = TimeoutError
    elif disabled == "missing":
        read.return_value.execute.return_value = {}
    else:
        read.return_value.execute.return_value = {
            "client": {"permissions": {"disabledUserSignup": disabled}}
        }
    data = {"csrf_token": csrf(client), "email": console_user.email}
    assert client.post("/password-reset", data=data).status_code == 202
    assert reset_sender.called is (status == 204)
    assert login(client, firebase.token(5)).status_code == status
    assert read.call_args.kwargs["name"] == "projects/club/config"
    assert read.call_count == 2
    with sessions() as db:
        assert db.query(User).count() == (3 if status == 204 else 2)
    assert login(client, firebase.token(1)).status_code == 204
    assert read.call_count == 2


def test_unverified_primary_and_banned_users_denied(site, firebase):
    client, _ = site
    user = firebase.users["purchase:1"]
    user.email_verified = False
    assert login(client, firebase.token()).status_code == 401
    user.email_verified = True
    user.disabled = True
    assert login(client, firebase.token()).status_code == 401


@pytest.mark.parametrize(
    "state",
    ["revoked", "removed", "disabled", "unverified", "changed", "different_grant"],
)
def test_firebase_status_checked_on_every_request(site, firebase, state):
    client, _ = site
    assert login(client, firebase.token()).status_code == 204
    user = firebase.users["purchase:1"]
    if state == "revoked":
        user.tokens_valid_after_timestamp = int(time.time() + 1) * 1000
    elif state == "disabled":
        user.disabled = True
    elif state == "removed":
        del firebase.users[user.uid]
    elif state == "changed":
        user.email = "another@example.org"
    elif state == "different_grant":
        user.custom_claims = {"purchase_member": 2}
    else:
        user.email_verified = False
    assert client.get("/api/drafts/current").status_code == 401
    assert client.get("/home").headers["location"] == "/login"


def test_disable_preserves_profile_and_blocks_fresh_login(site, firebase, monkeypatch):
    client, sessions = site
    assert login(client, firebase.token()).status_code == 204
    monkeypatch.setattr(operator, "SessionLocal", sessions)
    old = dict(client.cookies)
    monkeypatch.setattr("sys.argv", ["accounts", "disable", "1"])
    operator.main()
    assert client.get("/edit-profile").headers["location"] == "/login"
    assert login(client, firebase.token()).status_code == 403
    with sessions() as db:
        assert db.get(User, 1).void_cheque == b"%PDF-test"
    monkeypatch.setattr("sys.argv", ["accounts", "enable", "1"])
    operator.main()
    client.cookies.update(old)
    assert client.get("/home").headers["location"] == "/login"
    assert login(client, firebase.token()).status_code == 204


@pytest.fixture
def invite(site, firebase, monkeypatch):
    _, sessions = site
    monkeypatch.setattr(operator, "SessionLocal", sessions)

    def create(uid, email, email_verified):
        assert uid not in firebase.users
        user = SimpleNamespace(
            uid=uid,
            email=email,
            email_verified=email_verified,
            disabled=False,
            provider_data=[],
            custom_claims={},
        )
        firebase.users[uid] = user
        return user

    def approve(uid, grant):
        firebase.users[uid].custom_claims = grant

    firebase.create_user = Mock(side_effect=create)
    firebase.set_custom_user_claims = Mock(side_effect=approve)
    monkeypatch.setattr("sys.argv", ["accounts", "invite-new", "New@example.org"])
    return firebase


def test_invite_new_scoped_to_blank_profiles(invite, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["accounts", "invite-new", "USER1@example.com"])
    with pytest.raises(SystemExit, match="existing member"):
        operator.main()
    assert not invite.create_user.called
    monkeypatch.setattr("sys.argv", ["accounts", "invite-new", "New@example.org"])
    operator.main()
    uid = invite.create_user.call_args.kwargs["uid"]
    assert uid.startswith("invite:")
    invite.create_user.assert_called_once_with(
        uid=uid, email="new@example.org", email_verified=False
    )
    with pytest.raises(SystemExit, match="Existing Firebase identity"):
        operator.main()
    invite.set_custom_user_claims.assert_called_once_with(
        uid, {"purchase_member": "new"}
    )
    assert uid not in capsys.readouterr().out


@pytest.mark.parametrize(
    "conflict", [None, "disabled", "email", "approved", "verified", "provider"]
)
def test_resume_only_original_pending_invitation(invite, conflict):
    approve = invite.set_custom_user_claims.side_effect
    invite.set_custom_user_claims.side_effect = exceptions.UnavailableError("offline")
    with pytest.raises(SystemExit, match="unconfirmed"):
        operator.main()
    uid = invite.create_user.call_args.kwargs["uid"]
    user = invite.get_user(uid)
    invite.set_custom_user_claims = Mock(side_effect=approve)
    if conflict is None:
        operator.main()
        assert user.custom_claims == {"purchase_member": "new"}
        assert invite.create_user.call_count == 1
        return
    if conflict == "disabled":
        user.disabled = True
    elif conflict == "email":
        user.email = "someone@example.org"
    elif conflict == "approved":
        user.custom_claims = {"purchase_member": 7}
    elif conflict == "verified":
        user.email_verified = True
    else:
        user.provider_data = [SimpleNamespace(provider_id="google.com")]
    with pytest.raises(SystemExit, match="Existing Firebase identity"):
        operator.main()
    invite.set_custom_user_claims.assert_not_called()


def test_invite_requires_approval_readback(invite):
    invite.set_custom_user_claims = Mock()
    with pytest.raises(SystemExit, match="unconfirmed"):
        operator.main()


def test_provider_outage_fails_closed_and_allows_retry(site, firebase, caplog):
    client, _ = site
    assert login(client, firebase.token()).status_code == 204
    old = dict(client.cookies)
    lookup = firebase.get_user
    firebase.get_user = Mock(
        side_effect=exceptions.UnavailableError("private provider details")
    )
    assert client.get("/api/drafts/current").status_code == 503
    assert client.get("/home").status_code == 503
    firebase.get_user = lookup
    assert client.get("/home").status_code == 200
    firebase.revoke_refresh_tokens = Mock(
        side_effect=exceptions.UnavailableError("private provider details")
    )
    result = client.post("/logout", data={"csrf_token": csrf(client, "/home")})
    assert result.status_code == 303
    assert "private provider details" not in result.text + caplog.text
    client.cookies.update(old)
    assert client.get("/home").headers["location"] == "/login"


def test_rejected_switch_clears_previous_session(site, firebase):
    client, _ = site
    assert login(client, firebase.token()).status_code == 204
    assert login(client, firebase.token(0)).status_code == 401
    assert client.get("/api/drafts/current").status_code == 401


def test_old_cookie_and_session_version_cannot_authorize(site, firebase):
    client, sessions = site
    assert login(client, firebase.token()).status_code == 204
    cookie = client.cookies.get("purchase-v4")
    client.cookies.clear()
    client.cookies.set("purchase-v3", cookie)
    assert client.get("/home").headers["location"] == "/login"
    client.cookies.set("purchase-v4", cookie)
    with sessions.begin() as db:
        db.get(User, 1).session_version += 1
    assert client.get("/home").headers["location"] == "/login"


def test_expired_form_not_reported_as_denied_membership(site):
    client, _ = site
    assert client.post("/login").json() == {"error": "form_expired"}


@pytest.fixture
def reset_sender(site, firebase, monkeypatch):
    from src.models.google_auth import GmailGrant
    from src.routers import auth as routes
    from src.services import reset_email

    client, sessions = site
    grant = GmailGrant(
        email="club@example.org",
        client_id="id",
        client_secret="secret",
        refresh_token="refresh",
    )
    monkeypatch.setattr(
        routes,
        "get_settings",
        lambda: SimpleNamespace(
            gmail_grant=grant,
            is_production=True,
            is_testing=False,
            gmail_oauth=True,
            firebase_project_id="demo-purchase",
            firebase_api_key="local-only",
        ),
    )
    monkeypatch.setattr(reset_email, "SessionLocal", sessions)
    firebase.get_user_by_email = Mock(return_value=firebase.users["purchase:1"])
    firebase.generate_password_reset_link = Mock(return_value="private-action-url")
    send = Mock()
    monkeypatch.setattr(reset_email, "send_message", send)
    assert "data-club-email" in client.get("/login").text
    return send


def test_club_reset_existing_and_first_login(site, firebase, reset_sender, caplog):
    client, sessions = site
    with sessions.begin() as db:
        member = db.get(User, 1)
        member.enabled = False
        member.firebase_uid = None
    firebase.users["purchase:1"].email_verified = False
    data = {"csrf_token": csrf(client), "email": "USER1@example.com"}
    result = client.post("/password-reset", data=data)
    assert result.status_code == 202 and not result.content
    firebase.generate_password_reset_link.assert_called_once_with("user1@example.com")
    assert reset_sender.call_args.args[1:] == (
        "user1@example.com",
        "private-action-url",
    )
    reset_sender.side_effect = RuntimeError("private-action-url")
    assert client.post("/password-reset", data=data).status_code == 202
    assert reset_sender.call_count == 2
    assert "private-action-url" not in caplog.text
    assert "user1@example.com" not in caplog.text
    assert login(client, firebase.token(2)).status_code == 204


@pytest.mark.parametrize(
    "reason", ["unknown", "disabled", "revoked", "mismatch", "contact"]
)
def test_club_reset_denied_without_disclosure(site, firebase, reset_sender, reason):
    from firebase_admin import auth

    client, sessions = site
    user = firebase.users["purchase:1"]
    if reason == "unknown":
        firebase.get_user_by_email.side_effect = auth.UserNotFoundError("unknown")
    elif reason == "disabled":
        user.disabled = True
    elif reason == "revoked":
        with sessions.begin() as db:
            db.get(User, 1).enabled = False
    elif reason == "mismatch":
        user.custom_claims["purchase_member"] = 2
    elif reason == "contact":
        user.email = "personal@example.com"
    result = client.post(
        "/password-reset",
        data={"csrf_token": csrf(client), "email": "user1@example.com"},
    )
    assert result.status_code == 202 and not result.content
    firebase.generate_password_reset_link.assert_not_called()
    reset_sender.assert_not_called()


def test_club_reset_limits(site, reset_sender):
    client, _ = site
    data = {"csrf_token": csrf(client), "email": "user1@example.com"}
    for _ in range(3):
        assert client.post("/password-reset", data=data).status_code == 202
    data["email"] = "User1@example.com"
    assert client.post("/password-reset", data=data).status_code == 429
    assert reset_sender.call_count == 3
    for i in range(6):
        data["email"] = f"unknown{i}@example.org"
        assert client.post("/password-reset", data=data).status_code == 202
    assert client.post("/password-reset", data=data).status_code == 429
