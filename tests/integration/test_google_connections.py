"""Opt-in read probes use the same authenticated transport as delivery."""

import os
from contextlib import closing

import pytest

from src.core.settings import get_settings
from src.services.finance import FOLDER_MIME, Finance

pytestmark = pytest.mark.skipif(
    not all(
        os.getenv("GOOGLE_SETTINGS__" + field)
        for field in ("PROJECT_ID", "PRIVATE_KEY", "CLIENT_EMAIL")
    ),
    reason="Google service account not configured",
)


@pytest.mark.skipif(
    not os.getenv("GOOGLE_SHEET_ID"), reason="Test sheet not configured"
)
def test_google_sheets_connection_reads_metadata():
    settings = get_settings()
    assert settings.is_testing
    with closing(Finance()) as client:
        metadata = client.sheets.get(
            spreadsheetId=settings.google_sheet_id, fields="sheets(properties(title))"
        ).execute(num_retries=0)
    assert any(
        tab["properties"]["title"] == settings.sheet_tab_name
        for tab in metadata["sheets"]
    )


def test_google_drive_connection_reads_folder():
    settings = get_settings()
    folder = settings.google_test_drive_folder_id
    assert (
        settings.is_testing
        and folder
        and settings.google_drive_parent_folder_id == folder
    )
    with closing(Finance()) as client:
        result = client.files.get(
            fileId=folder, fields="id,mimeType", supportsAllDrives=True
        ).execute(num_retries=0)
    assert result["id"] == folder and result["mimeType"] == FOLDER_MIME
