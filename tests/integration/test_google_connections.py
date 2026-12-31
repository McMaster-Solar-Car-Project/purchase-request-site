"""Opt-in read probes use the same authenticated transport as delivery."""

import os
from contextlib import closing

import pytest

from src.core.settings import get_settings
from src.services.finance import FOLDER_MIME, Finance, values_url
from src.services.google_http import request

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
def test_google_sheets_connection_can_read_test_tab():
    settings = get_settings()
    assert settings.is_testing
    with closing(Finance()) as client:
        result = request(
            client.sheets_http,
            "GET",
            values_url(settings.google_sheet_id, f"'{settings.sheet_tab_name}'!A1"),
            params={"fields": "range"},
        ).json()
    assert settings.sheet_tab_name in result["range"]


def test_google_drive_connection_reads_folder():
    settings = get_settings()
    folder = settings.google_test_drive_folder_id
    assert (
        settings.is_testing
        and folder
        and settings.google_drive_parent_folder_id == folder
    )
    with closing(Finance()) as client:
        result = client.drive_file(folder, "id,mimeType")
    assert result["id"] == folder and result["mimeType"] == FOLDER_MIME
