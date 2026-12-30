"""Exercise the Google client offline, including its retry policy."""

import json
from io import BytesIO
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import httplib2
import pytest
from google.auth.credentials import AnonymousCredentials
from googleapiclient.errors import HttpError

from src.db.models import Document
from src.services.finance import DriveEntry, Finance, GoogleHttp, ReviewError, SheetRow

ROW = SheetRow(
    "id", "Test Responses", ["A", "B", "C", "D", "E", "F", "$123.00", "unique-url"]
)


@pytest.fixture
def remote(monkeypatch):
    http = GoogleHttp(AnonymousCredentials())
    send = Mock()
    monkeypatch.setattr(http.http, "_conn_request", send)
    yield Finance(http), send
    http.close()


def reply(data, status=200):
    return httplib2.Response(
        {
            "status": str(status),
            "content-type": "application/json",
            "location": "https://example.org/redirect",
        }
    ), json.dumps(data).encode()


@pytest.mark.parametrize("status", [307, 401, 429, 503])
@pytest.mark.parametrize("target", [ROW, DriveEntry("parent", "folder")])
def test_writes_never_replay_on_redirect_auth_or_rate_limit(remote, status, target):
    client, send = remote
    send.return_value = reply({}, status)
    with pytest.raises(HttpError):
        client.write(target, None)
    assert send.call_count == 1


@pytest.mark.parametrize("status", [200, 401, 503])
def test_drive_upload_streams_once_and_checks_result(remote, status):
    client, send = remote
    entry = DriveEntry("parent", "receipt.pdf", Document(sha256="expected"))
    content = BytesIO(b"file")
    send.side_effect = [
        reply({}),
        reply(
            {"id": "stored", "name": entry.name, "sha256Checksum": "expected"}, status
        ),
    ]
    if status == 200:
        assert client.write(entry, content) == "stored"
    else:
        with pytest.raises(HttpError):
            client.write(entry, content)
    assert [call.args[2] for call in send.call_args_list] == ["POST", "PUT"]
    assert send.call_args.args[3] is content


@pytest.mark.parametrize(
    "result",
    [
        {"files": [], "incompleteSearch": True},
        {"files": [], "nextPageToken": "more"},
        {"files": [{"id": "1"}, {"id": "2"}]},
        {"files": [{"id": "1", "name": "receipt", "sha256Checksum": "wrong"}]},
        {},
    ],
)
def test_ambiguous_or_changed_drive_results_stop(result, remote):
    client, send = remote
    send.return_value = reply(result)
    with pytest.raises(ReviewError):
        client.lookup(DriveEntry("parent", "receipt", Document(sha256="expected")))
    assert send.call_count == 1
    assert send.call_args.args[2] == "GET"


def test_matching_drive_file_is_reusable_and_query_escaped(remote):
    client, send = remote
    entry = DriveEntry(
        r"folder'id\archive", r"O'Brian\receipt.xlsx", Document(sha256="expected")
    )
    send.return_value = reply(
        {"files": [{"id": "saved", "name": entry.name, "sha256Checksum": "expected"}]}
    )
    assert client.lookup(entry) == "saved"
    assert parse_qs(urlsplit(send.call_args.args[1]).query)["q"] == [
        r"name='O\'Brian\\receipt.xlsx' and "
        r"'folder\'id\\archive' in parents and trashed=false"
    ]


def test_sheet_reconcile_matches_exact_row_by_h_and_leaves_finance_cells(remote):
    client, send = remote
    send.return_value = reply({"range": "A:H", "values": [[], ROW.values + ["paid"]]})
    assert client.lookup(ROW) == "'Test Responses'!A2:H2"
    assert send.call_args.args[2] == "GET"
    send.return_value = reply({"range": "A:H", "values": [ROW.values, ROW.values]})
    with pytest.raises(ReviewError):
        client.lookup(ROW)
    send.return_value = reply(
        {"range": "A:H", "values": [["changed", *ROW.values[1:]]]}
    )
    with pytest.raises(ReviewError):
        client.lookup(ROW)
    send.return_value = reply(
        {"updates": {"updatedRows": 1, "updatedColumns": 8, "updatedRange": "A4:H4"}}
    )
    assert client.write(ROW, None) == "A4:H4"
    _, url, method, body, _ = send.call_args.args
    assert method == "POST"
    assert parse_qs(urlsplit(url).query)["valueInputOption"] == ["RAW"]
    assert json.loads(body) == {"values": [ROW.values]}
