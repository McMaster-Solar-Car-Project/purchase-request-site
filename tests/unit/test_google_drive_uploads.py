"""Drive writes are single attempts, identified by parent, name and checksum."""

from unittest.mock import Mock

import pytest

from src.db.models import Document
from src.services.finance import DriveEntry, Finance, ReviewError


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
def test_ambiguous_or_changed_drive_results_stop(result, monkeypatch):
    client = object.__new__(Finance)
    request = Mock(return_value=result)
    monkeypatch.setattr(client, "_request", request)
    with pytest.raises(ReviewError):
        client.lookup(DriveEntry("parent", "receipt", Document(sha256="expected")))
    assert request.call_count == 1
    assert request.call_args.args[0] == "GET"


def test_matching_drive_file_is_reusable(monkeypatch):
    client = object.__new__(Finance)
    request = Mock(
        return_value={
            "files": [{"id": "saved", "name": "O'Brian", "sha256Checksum": "expected"}]
        }
    )
    monkeypatch.setattr(client, "_request", request)
    assert (
        client.lookup(DriveEntry("parent", "O'Brian", Document(sha256="expected")))
        == "saved"
    )
    assert (
        request.call_args.kwargs["params"]["q"]
        == "name='O\\'Brian' and 'parent' in parents and trashed=false"
    )
