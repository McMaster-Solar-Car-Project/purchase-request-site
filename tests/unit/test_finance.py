"""Exercise the Google client offline, including its retry policy."""

import json
from io import BytesIO
from urllib.parse import parse_qs, urlsplit

import pytest
from google.auth.credentials import AnonymousCredentials
from requests import HTTPError

from src.db.models import Document
from src.services.finance import (
    FOLDER_MIME,
    DriveEntry,
    Finance,
    ReviewError,
    SheetRow,
)
from src.services.google_http import google_session
from tests.google_http import mock_send, reply

ROW = SheetRow(
    "id", "Test Responses", ["A", "B", "C", "D", "E", "F", "$123.00", "unique-url"]
)


@pytest.fixture
def remote(monkeypatch):
    with google_session(AnonymousCredentials()) as http:
        yield Finance(http), mock_send(monkeypatch)


@pytest.mark.parametrize("status", [307, 401, 429, 503])
@pytest.mark.parametrize("target", [ROW, DriveEntry("parent", "folder")])
def test_writes_never_replay_on_redirect_auth_or_rate_limit(remote, status, target):
    client, send = remote
    send.return_value = reply({}, status, location="https://example.org/redirect")
    with pytest.raises(HTTPError):
        client.write(target, None)
    assert send.call_count == 1
    assert send.call_args.kwargs["timeout"] == (5, 35)


@pytest.mark.parametrize("status", [200, 201, 307, 308, 401, 503])
def test_drive_upload_streams_once_and_checks_result(remote, status):
    client, send = remote
    entry = DriveEntry("parent", "receipt.pdf", Document(sha256="expected", size=4))
    content = BytesIO(b"file")
    send.side_effect = [
        reply(
            {},
            location="https://www.googleapis.com/upload/drive/v3/files?upload_id=one",
        ),
        reply(
            {"id": "stored", "name": entry.name, "sha256Checksum": "expected"}, status
        ),
    ]
    if status in (200, 201):
        assert client.write(entry, content) == "stored"
    else:
        with pytest.raises(HTTPError):
            client.write(entry, content)
    start, upload = [call.args[0] for call in send.call_args_list]
    assert start.method == "POST"
    assert urlsplit(start.url).path == "/upload/drive/v3/files"
    assert parse_qs(urlsplit(start.url).query)["uploadType"] == ["resumable"]
    assert start.headers["X-Upload-Content-Length"] == "4"
    assert start.headers["X-Upload-Content-Type"] == "application/pdf"
    assert upload.method == "PUT"
    assert (
        upload.url == "https://www.googleapis.com/upload/drive/v3/files?upload_id=one"
    )
    assert upload.headers["Content-Range"] == "bytes 0-3/4"
    assert upload.body is content


@pytest.mark.parametrize(
    "location",
    [
        None,
        "http://www.googleapis.com/upload",
        "https://other.example.org/",
        "https://www.googleapis.com/drive/v3/files",
    ],
)
def test_never_send_file_or_credentials_to_an_untrusted_location(remote, location):
    client, send = remote
    send.return_value = reply({}, location=location)
    entry = DriveEntry("parent", "receipt.pdf", Document(size=4, sha256="expected"))
    with pytest.raises(ReviewError, match="upload location"):
        client.write(entry, BytesIO(b"file"))
    assert send.call_count == 1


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
    assert send.call_args.args[0].method == "GET"


def test_matching_drive_file_is_reusable_and_query_escaped(remote):
    client, send = remote
    entry = DriveEntry(
        r"folder'id\archive", r"O'Brian\receipt.xlsx", Document(sha256="expected")
    )
    send.return_value = reply(
        {"files": [{"id": "saved", "name": entry.name, "sha256Checksum": "expected"}]}
    )
    assert client.lookup(entry) == "saved"
    assert parse_qs(urlsplit(send.call_args.args[0].url).query)["q"] == [
        r"name='O\'Brian\\receipt.xlsx' and "
        r"'folder\'id\\archive' in parents and trashed=false"
    ]


def test_claim_folder_is_created_and_recovered_by_private_reference(remote):
    client, send = remote
    folder = DriveEntry("month", "Renée O'Neil - 2026-12-30", reference="claim-1")
    metadata = {
        "name": folder.name,
        "parents": ["month"],
        "mimeType": FOLDER_MIME,
        "appProperties": {"reimbursement": "claim-1"},
    }
    saved = {**metadata, "id": "saved"}
    send.return_value = reply(saved)
    assert client.write(folder, None) == "saved"
    assert json.loads(send.call_args.args[0].body) == metadata
    assert (
        "appProperties"
        in parse_qs(urlsplit(send.call_args.args[0].url).query)["fields"][0]
    )

    send.return_value = reply({"files": [saved]})
    assert client.lookup(folder) == "saved"
    query = parse_qs(urlsplit(send.call_args.args[0].url).query)
    assert query["q"] == [
        "appProperties has { key='reimbursement' and value='claim-1' } "
        "and 'month' in parents and trashed=false"
    ]
    assert "appProperties" in query["fields"][0]

    # A same-day namesake must never receive another claim's documents.
    other = DriveEntry("month", folder.name, reference="claim-2")
    with pytest.raises(ReviewError, match="reimbursement mismatch"):
        client.lookup(other)
    send.return_value = reply({k: v for k, v in saved.items() if k != "appProperties"})
    with pytest.raises(ReviewError, match="reimbursement mismatch"):
        client.write(folder, None)


def test_sheet_reconcile_matches_exact_row_by_h_and_leaves_finance_cells(remote):
    client, send = remote
    send.return_value = reply({"range": "A:H", "values": [[], ROW.values + ["paid"]]})
    assert client.lookup(ROW) == "'Test Responses'!A2:H2"
    assert send.call_args.args[0].method == "GET"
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
    prepared = send.call_args.args[0]
    assert prepared.method == "POST"
    assert (
        urlsplit(prepared.url).path
        == "/v4/spreadsheets/id/values/%27Test%20Responses%27%21A%3AH:append"
    )
    assert parse_qs(urlsplit(prepared.url).query)["valueInputOption"] == ["RAW"]
    assert json.loads(prepared.body) == {"values": [ROW.values]}
