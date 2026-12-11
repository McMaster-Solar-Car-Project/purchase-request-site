"""Append one summary row to Google Sheets for each submitted batch."""

import logging
from datetime import datetime
from typing import Any

from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build

from src.core.settings import get_settings
from src.models.submissions import Invoice
from src.models.user_info import SubmissionUserInfo

logger = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
SHEETS_WRITE_RETRIES = 5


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

    def _append_row_with_retries(self, range_name, body):
        service = self.service
        if service is None:
            raise RuntimeError("Google Sheets client is not authenticated")

        return (
            service.spreadsheets()
            .values()
            .append(
                spreadsheetId=self.sheet_id,
                range=range_name,
                valueInputOption="RAW",
                body=body,
            )
            .execute(num_retries=SHEETS_WRITE_RETRIES)
        )

    def log_purchase_request(
        self,
        user_info: SubmissionUserInfo,
        forms: list[Invoice],
        drive_folder_url: str = "",
    ) -> bool:
        try:
            if not self._authenticate():
                return False
            total = sum(form.total_cad_amount for form in forms)
            row = [
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                user_info.name,
                user_info.email,
                user_info.address,
                user_info.e_transfer_email,
                user_info.team,
                f"${total:.2f}",
                drive_folder_url,
            ]
            result = self._append_row_with_retries(
                f"{self.sheet_tab_name}!A:H", {"values": [row]}
            )
            updated_rows = result.get("updates", {}).get("updatedRows", 0)
            logger.info(
                "Logged %s row(s) to Google Sheets for $%.2f", updated_rows, total
            )
            return updated_rows == 1
        except Exception:
            logger.exception("Could not log purchase request to Google Sheets")
            return False

    def close(self):
        if self.service is not None:
            try:
                self.service.close()
            except Exception:
                logger.exception("Could not close the Google Sheets connection")
        self.service = None
