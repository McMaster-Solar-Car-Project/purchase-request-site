"""Exercise the Gmail sender with an offline HTTP transport."""

import json
from base64 import urlsafe_b64decode
from email import policy
from email.parser import BytesParser
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from requests import HTTPError

from ops import authorize_google
from src.models.google_auth import DRIVE_FILE_SCOPE, GmailGrant
from src.services import reset_email
from tests.google_http import mock_send, reply

GRANT = GmailGrant(
    email="club@example.org",
    client_id="test",
    client_secret="secret",
    refresh_token="refresh",
)


REFRESH = {
    "access_token": "synthetic",
    "expires_in": 3600,
    "scope": " ".join(GmailGrant.scopes),
}


@pytest.mark.parametrize("selected", ["club@example.org", "wrong@example.org"])
def test_gmail_consent_checks_identity_and_permissions(tmp_path, monkeypatch, selected):
    client = tmp_path / "client.json"
    client.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "test",
                    "client_secret": "secret",
                    "project_id": "club",
                }
            }
        )
    )
    consent = SimpleNamespace(
        refresh_token="refresh", granted_scopes=list(GmailGrant.scopes)
    )
    monkeypatch.setattr(
        authorize_google.InstalledAppFlow,
        "run_local_server",
        Mock(return_value=consent),
    )
    send = mock_send(monkeypatch)
    send.side_effect = [
        reply(REFRESH),
        reply({"verified_email": True, "email": selected}),
    ]
    args = (client, "club", GRANT.email, "gmail")
    if selected == GRANT.email:
        assert authorize_google.authorize(*args) == GRANT
    else:
        with pytest.raises(SystemExit, match="Wrong Google account"):
            authorize_google.authorize(*args)
    assert send.call_args.args[0].url == "https://www.googleapis.com/oauth2/v2/userinfo"
    consent.granted_scopes.append(DRIVE_FILE_SCOPE)
    with pytest.raises(SystemExit, match="permissions"):
        authorize_google.authorize(*args)


def test_gmail_sends_only_to_intended_member(monkeypatch):
    send = mock_send(monkeypatch)
    send.side_effect = [reply(REFRESH), reply({"id": "ok"})]
    monkeypatch.setattr(
        reset_email, "get_settings", lambda: SimpleNamespace(gmail_grant=GRANT)
    )
    with reset_email.gmail_sender() as sender:
        sender("member@example.org", "McMaster Solar Car", "Test message")
    assert send.call_count == 2
    message = send.call_args.args[0]
    assert message.method == "POST"
    assert message.url == "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
    msg = BytesParser(policy=policy.default).parsebytes(
        urlsafe_b64decode(json.loads(message.body)["raw"])
    )
    assert msg["To"] == "member@example.org"
    assert GRANT.email in msg["From"]
    assert "McMaster Solar Car" in msg["Subject"]
    assert msg.get_content().strip() == "Test message"


@pytest.mark.parametrize("status", [307, 401, 429, 503])
def test_gmail_does_not_replay_unconfirmed_messages(monkeypatch, status):
    send = mock_send(monkeypatch)
    send.side_effect = [
        reply(REFRESH),
        reply({}, status, location="https://example.org/redirect"),
    ]
    monkeypatch.setattr(
        reset_email, "get_settings", lambda: SimpleNamespace(gmail_grant=GRANT)
    )
    with reset_email.gmail_sender() as sender, pytest.raises(HTTPError):
        sender("member@example.org", "Test", "Test message")
    assert send.call_count == 2
