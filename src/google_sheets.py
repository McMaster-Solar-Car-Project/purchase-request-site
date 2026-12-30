"""Read-only Sheets connection probe."""

import logging
from typing import Any

from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build

from src.core.settings import get_settings

logger = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]


class GoogleSheetsClient:
    def __init__(self):
        settings = get_settings()
        self.sheet_id = settings.google_sheet_id
        self.sheet_tab_name = settings.sheet_tab_name
        # google-api-python-client builds a dynamic Resource; stubs omit API methods like spreadsheets().
        self.service: Any | None = None

    def _authenticate(self):
        if self.service:
            return True
        try:
            credentials = Credentials.from_service_account_info(
                get_settings().google_service_account_info, scopes=SCOPES
            )
            self.service = build(
                "sheets", "v4", credentials=credentials, cache_discovery=False
            )
            return True
        except Exception:
            logger.exception("Failed to authenticate with Google Sheets API")
            return False

    def close(self):
        if self.service is not None:
            try:
                self.service.close()
            except Exception:
                logger.exception("Could not close the Google Sheets connection")
        self.service = None
