"""Exercise the Gmail sender with an offline Google SDK transport."""

import json
from base64 import urlsafe_b64decode
from email import policy
from email.parser import BytesParser
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from urllib.parse import urlsplit

import httplib2
import pytest
from google.auth.credentials import AnonymousCredentials

from ops import authorize_google
from src.models.google_auth import DRIVE_FILE_SCOPE, GmailGrant
from src.services import reset_email

GRANT = GmailGrant(
    email="club@example.org",
    client_id="test",
    client_secret="secret",
    refresh_token="refresh",
)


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
    api = MagicMock()
    api.__enter__.return_value.userinfo.return_value.get.return_value.execute.return_value = {
        "verified_email": True,
        "email": selected,
    }
    monkeypatch.setattr(authorize_google, "build", Mock(return_value=api))
    args = (client, "club", GRANT.email, "gmail")
    if selected == GRANT.email:
        assert authorize_google.authorize(*args) == GRANT
    else:
        with pytest.raises(SystemExit, match="Wrong Google account"):
            authorize_google.authorize(*args)
    consent.granted_scopes.append(DRIVE_FILE_SCOPE)
    with pytest.raises(SystemExit, match="permissions"):
        authorize_google.authorize(*args)


def test_gmail_sends_only_to_intended_member(monkeypatch):
    http = reset_email.GoogleHttp(AnonymousCredentials())
    send = Mock(
        return_value=(
            httplib2.Response({"status": "200", "content-type": "application/json"}),
            b'{"id":"ok"}',
        )
    )
    monkeypatch.setattr(
        reset_email, "get_settings", lambda: SimpleNamespace(gmail_grant=GRANT)
    )
    monkeypatch.setattr(http.http, "_conn_request", send)
    monkeypatch.setattr(reset_email, "GoogleHttp", lambda _credentials: http)
    with reset_email.gmail_sender() as sender:
        sender("member@example.org", "McMaster Solar Car", "Test message")
    send.assert_called_once()
    _, url, method, body, *_ = send.call_args.args
    assert method == "POST" and urlsplit(url).path == "/gmail/v1/users/me/messages/send"
    msg = BytesParser(policy=policy.default).parsebytes(
        urlsafe_b64decode(json.loads(body)["raw"])
    )
    assert msg["To"] == "member@example.org"
    assert GRANT.email in msg["From"]
    assert "McMaster Solar Car" in msg["Subject"]
    assert msg.get_content().strip() == "Test message"
