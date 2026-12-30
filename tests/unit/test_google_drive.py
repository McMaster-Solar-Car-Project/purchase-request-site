from unittest.mock import Mock

from src.services.finance import DriveEntry, Finance


def test_find_file_escapes_apostrophes_and_backslashes_in_query(monkeypatch):
    client = object.__new__(Finance)
    query = Mock(return_value={"files": []})
    monkeypatch.setattr(client, "_request", query)
    assert (
        client.lookup(DriveEntry(r"folder'id\archive", r"O'Brian\receipt.xlsx")) is None
    )
    assert query.call_args.kwargs["params"]["q"] == (
        r"name='O\'Brian\\receipt.xlsx' and "
        r"'folder\'id\\archive' in parents and trashed=false"
    )
