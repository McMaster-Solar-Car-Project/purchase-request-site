"""OAuth 2.0 operator consent and worker refresh without contacting Google."""

import json
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from urllib.parse import parse_qs, urlsplit

import httplib2
import pytest
from google.auth.credentials import AnonymousCredentials
from google.auth.exceptions import RefreshError

from ops import authorize_google
from src.models.google_auth import DRIVE_FILE_SCOPE, DriveGrant
from src.services import finance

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
    api = MagicMock()
    api.__enter__.return_value.about.return_value.get.return_value.execute.return_value = {
        "user": {"emailAddress": selected}
    }
    monkeypatch.setattr(authorize_google, "build", Mock(return_value=api))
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
        send = Mock()
        monkeypatch.setattr(remote.drive_http.http, "_conn_request", send)
        yield remote, send


def response(data, status=200):
    return httplib2.Response(
        {"status": str(status), "content-type": "application/json"}
    ), json.dumps(data).encode()


REFRESH = {
    "access_token": "synthetic-access",
    "expires_in": 3600,
    "scope": DRIVE_FILE_SCOPE,
}
ACCOUNT = {"user": {"emailAddress": EMAIL}}
TARGET = finance.DriveEntry("root", "March")


def test_autonomous_oauth_refresh_and_upload(worker):
    remote, send = worker
    send.side_effect = [
        response(REFRESH),
        response(ACCOUNT),
        response(ROOT),
        response({"files": []}),
        response({"id": "month", "name": "March", "mimeType": finance.FOLDER_MIME}),
    ]
    assert remote.lookup(TARGET) is None
    assert remote.write(TARGET, None) == "month"
    assert [(c.args[2], urlsplit(c.args[1]).path) for c in send.call_args_list] == [
        ("POST", "/token"),
        ("GET", "/drive/v3/about"),
        ("GET", "/drive/v3/files/root"),
        ("GET", "/drive/v3/files"),
        ("POST", "/drive/v3/files"),
    ]
    body = send.call_args_list[0].args[3]
    fields = parse_qs(body.decode() if isinstance(body, bytes) else body)
    assert fields["grant_type"] == ["refresh_token"]
    assert fields["scope"] == [DRIVE_FILE_SCOPE]


def test_revoked_grant_stops_before_any_drive_request(worker):
    remote, send = worker
    send.return_value = response({"error": "invalid_grant"}, 400)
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
    send.side_effect = [response(REFRESH), response(ACCOUNT), response({**ROOT, **bad})]
    with pytest.raises(finance.ReviewError):
        remote.write(TARGET, None)
    assert send.call_count == 3
