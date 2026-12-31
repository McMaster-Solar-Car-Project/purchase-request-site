"""OAuth 2.0 operator consent and worker refresh without contacting Google."""

import json
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from google.auth.credentials import AnonymousCredentials
from google.auth.exceptions import RefreshError
from requests import Session

from ops import authorize_google
from src.models.google_auth import DRIVE_FILE_SCOPE, DriveGrant
from src.services import finance
from src.services.google_http import GoogleSession, drive_email
from tests.google_http import mock_send, reply

EMAIL = "club@example.org"
CLIENT = {"client_id": "synthetic", "client_secret": "synthetic-secret"}
GRANT = DriveGrant(email=EMAIL, refresh_token="synthetic-refresh", **CLIENT)
ROOT = {
    "mimeType": finance.FOLDER_MIME,
    "trashed": False,
    "ownedByMe": True,
    "isAppAuthorized": True,
    "capabilities": {"canAddChildren": True, "canListChildren": True},
}


@pytest.mark.parametrize("selected", [EMAIL, "personal@example.org"])
@pytest.mark.parametrize("pick", [True, False])
def test_local_consent_pins_account(tmp_path, monkeypatch, selected, capsys, pick):
    client = tmp_path / "client.json"
    client.write_text(json.dumps({"installed": {**CLIENT, "project_id": "club"}}))
    consent = Mock(
        return_value=SimpleNamespace(
            refresh_token=GRANT.refresh_token, granted_scopes=[DRIVE_FILE_SCOPE]
        )
    )
    monkeypatch.setattr(authorize_google.InstalledAppFlow, "run_local_server", consent)
    send = mock_send(monkeypatch)
    send.side_effect = [reply(REFRESH), reply({"user": {"emailAddress": selected}})]
    with pytest.raises(SystemExit, match="different Google project"):
        authorize_google.authorize(client, "other", EMAIL)
    with pytest.raises(SystemExit, match="only available for Drive"):
        authorize_google.authorize(client, "club", EMAIL, "gmail", pick_folders=True)
    consent.assert_not_called()
    if selected == EMAIL:
        assert (
            authorize_google.authorize(client, "club", EMAIL, pick_folders=pick)
            == GRANT
        )
    else:
        with pytest.raises(SystemExit, match="Wrong Google account"):
            authorize_google.authorize(client, "club", EMAIL, pick_folders=pick)
    if pick:
        assert consent.call_args.kwargs["trigger_onepick"] == "true"
        assert consent.call_args.kwargs["allow_folder_selection"] == "true"
        assert consent.call_args.kwargs["allow_multiple"] == "true"
        assert consent.call_args.kwargs["mimetypes"] == finance.FOLDER_MIME
    else:
        assert "trigger_onepick" not in consent.call_args.kwargs
    assert consent.call_args.kwargs["login_hint"] == EMAIL
    assert consent.call_args.kwargs["access_type"] == "offline"
    assert consent.call_args.kwargs["host"] == "127.0.0.1"
    assert not capsys.readouterr().out


@pytest.fixture
def worker(monkeypatch):
    settings = SimpleNamespace(
        drive_grant=GRANT,
        google_drive_parent_folder_id="root",
        google_service_account_info={},
    )
    monkeypatch.setattr(finance, "get_settings", lambda: settings)
    service = Mock(return_value=AnonymousCredentials())
    monkeypatch.setattr(finance.Credentials, "from_service_account_info", service)
    with closing(finance.Finance()) as remote:
        service.assert_called_once_with(
            {}, scopes=["https://www.googleapis.com/auth/spreadsheets"]
        )
        yield remote, mock_send(monkeypatch)


REFRESH = {
    "access_token": "synthetic-access",
    "expires_in": 3600,
    "scope": DRIVE_FILE_SCOPE,
}
ACCOUNT = {"user": {"emailAddress": EMAIL}}
TARGET = finance.DriveEntry("root", "March")


def test_refresh_and_drive_ignore_environment_and_close_sessions(monkeypatch, tmp_path):
    netrc = tmp_path / "netrc"
    netrc.write_text("default login unintended password synthetic\n")
    monkeypatch.setenv("NETRC", str(netrc))
    monkeypatch.setenv("https_proxy", "http://proxy.invalid:1234")
    monkeypatch.setenv("no_proxy", "")
    monkeypatch.setenv("NO_PROXY", "")
    send = mock_send(monkeypatch)
    send.side_effect = [reply(REFRESH), reply(ACCOUNT)]

    with patch.object(
        Session, "close", autospec=True, side_effect=Session.close
    ) as close:
        with GoogleSession(GRANT.credentials()) as http:
            assert drive_email(http) == EMAIL
        closed = {call.args[0] for call in close.call_args_list}
        assert http in closed and len(closed) == 2

    refresh, api = send.call_args_list
    assert not refresh.kwargs["proxies"] and not api.kwargs["proxies"]
    assert "Authorization" not in refresh.args[0].headers
    assert api.args[0].headers["Authorization"] == "Bearer synthetic-access"


def test_autonomous_oauth_refresh_and_upload(worker):
    remote, send = worker
    send.side_effect = [
        reply(REFRESH),
        reply(ACCOUNT),
        reply(ROOT),
        reply({"files": []}),
        reply({"id": "month", "name": "March", "mimeType": finance.FOLDER_MIME}),
    ]
    assert remote.lookup(TARGET) is None
    assert remote.write(TARGET, None) == "month"
    assert [
        (c.args[0].method, urlsplit(c.args[0].url).path) for c in send.call_args_list
    ] == [
        ("POST", "/token"),
        ("GET", "/drive/v3/about"),
        ("GET", "/drive/v3/files/root"),
        ("GET", "/drive/v3/files"),
        ("POST", "/drive/v3/files"),
    ]
    body = send.call_args_list[0].args[0].body
    assert send.call_args.args[0].headers["Authorization"] == "Bearer synthetic-access"
    fields = parse_qs(body.decode() if isinstance(body, bytes) else body)
    assert fields["grant_type"] == ["refresh_token"]
    assert fields["scope"] == [DRIVE_FILE_SCOPE]


def test_revoked_grant_stops_before_any_drive_request(worker):
    remote, send = worker
    send.return_value = reply({"error": "invalid_grant"}, 400)
    with pytest.raises(RefreshError):
        remote.lookup(TARGET)
    assert send.call_count == 1


@pytest.mark.parametrize(
    "bad",
    [
        {"ownedByMe": False},
        {"trashed": True},
        {"isAppAuthorized": False},
        {"capabilities": {}},
    ],
)
def test_unusable_destination_prevents_write(worker, bad):
    remote, send = worker
    send.side_effect = [reply(REFRESH), reply(ACCOUNT), reply({**ROOT, **bad})]
    with pytest.raises(finance.ReviewError):
        remote.write(TARGET, None)
    assert send.call_count == 3
