from unittest.mock import Mock, patch

import pytest
from requests import Request, Response
from requests.adapters import HTTPAdapter

from src.services.finance import DriveEntry, Finance, ReviewError, SheetRow

ROW = SheetRow(
    "id", "Test Responses", ["A", "B", "C", "D", "E", "F", "$123.00", "unique-url"]
)


@pytest.mark.parametrize("status", [307, 401, 429, 503])
@pytest.mark.parametrize("target", [ROW, DriveEntry("parent", "folder")])
def test_writes_never_replay_on_redirect_auth_or_rate_limit(
    monkeypatch, status, target
):
    with (
        patch("src.services.finance.Credentials.from_service_account_info"),
        patch("src.services.finance.get_settings"),
    ):
        client = Finance()
    adapter = client.http.get_adapter("https://")
    assert isinstance(adapter, HTTPAdapter)
    assert adapter.max_retries.total == 0
    response = Response()
    response.request = Request("POST", "https://example.org/").prepare()
    response.status_code = status
    response.headers["Location"] = "https://example.org/redirect"
    response._content = b""
    send = Mock(return_value=response)
    monkeypatch.setattr(adapter, "send", send)
    with pytest.raises(OSError):
        client.write(target, None)
    assert send.call_count == 1
    client.close()


def test_sheet_reconcile_matches_exact_row_by_h_and_leaves_finance_cells(monkeypatch):
    client = object.__new__(Finance)
    request = Mock(return_value={"range": "A:H", "values": [[], ROW.values + ["paid"]]})
    monkeypatch.setattr(client, "_request", request)
    assert client.lookup(ROW) == "'Test Responses'!A2:H2"
    assert request.call_args.args[0] == "GET"
    request.return_value = {"range": "A:H", "values": [ROW.values, ROW.values]}
    with pytest.raises(ReviewError):
        client.lookup(ROW)
    request.return_value = {"range": "A:H", "values": [["changed", *ROW.values[1:]]]}
    with pytest.raises(ReviewError):
        client.lookup(ROW)
    request.return_value = {
        "updates": {"updatedRows": 1, "updatedColumns": 8, "updatedRange": "A4:H4"}
    }
    assert client.write(ROW, None) == "A4:H4"
    assert request.call_args.kwargs == {
        "params": {"valueInputOption": "RAW"},
        "json": {"values": [ROW.values]},
    }
