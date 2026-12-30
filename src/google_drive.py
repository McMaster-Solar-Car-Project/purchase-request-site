"""Legacy session downloads and the read-only connection probe."""

import logging
from contextlib import closing
from typing import Any

from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from src.core.settings import get_settings

logger = logging.getLogger(__name__)

DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]
FOLDER_MIME = "application/vnd.google-apps.folder"


def _escape_drive_query_literal(value: str) -> str:
    """Escape a value embedded in a Google Drive query string literal."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


class GoogleDriveClient:
    """Client for interacting with Google Drive API."""

    def __init__(self) -> None:
        # google-api-python-client builds a dynamic Resource; stubs omit API methods.
        self.service: Any | None = None
        self.parent_folder_id: str | None = None

    def _authenticate(self) -> bool:
        if self.service:
            return True
        try:
            credentials = Credentials.from_service_account_info(
                get_settings().google_service_account_info, scopes=DRIVE_SCOPES
            )
            self.service = build("drive", "v3", credentials=credentials)
            return True
        except Exception:
            logger.exception("Failed to authenticate with Google Drive API")
        return False

    def _service(self) -> Any:
        """Return an authenticated Drive resource, raising on failure."""
        if not self._authenticate():
            raise RuntimeError("Failed to authenticate with Google Drive")
        return self.service

    def _ensure_parent_folder(self) -> str:
        """Verify and return the configured parent folder ID."""
        if self.parent_folder_id:
            return self.parent_folder_id

        service = self._service()
        parent_id = get_settings().google_drive_parent_folder_id
        service.files().get(fileId=parent_id, fields="id, name").execute()

        self.parent_folder_id = parent_id
        return parent_id

    def download_file(self, file_id: str, file_name: str) -> bytes:
        """Download a file by ID. Raises on failure."""
        service = self._service()
        try:
            content = service.files().get_media(fileId=file_id).execute()
            logger.info(
                f"✅ Downloaded {file_name} from Google Drive ({len(content)} bytes)"
            )
            return content
        except HttpError as e:
            logger.exception(f"HTTP error downloading {file_name} from Google Drive")
            raise Exception(f"Failed to download {file_name}: {e}") from e
        except Exception:
            logger.exception(f"Error downloading {file_name} from Google Drive")
            raise

    def find_file_in_folder(self, folder_id: str, file_name: str) -> str:
        """Return the ID of ``file_name`` inside ``folder_id``, or "" if not found."""
        escaped_file_name = _escape_drive_query_literal(file_name)
        escaped_folder_id = _escape_drive_query_literal(folder_id)
        query = (
            f"name='{escaped_file_name}' and '{escaped_folder_id}' in parents "
            "and trashed=false"
        )
        try:
            files = (
                self._service()
                .files()
                .list(q=query, fields="files(id, name)")
                .execute()
                .get("files", [])
            )
            if files:
                logger.info(
                    f"Found {file_name} in Google Drive folder: {files[0]['id']}"
                )
                return files[0]["id"]
            logger.warning(
                f"File {file_name} not found in Google Drive folder {folder_id}"
            )
            return ""
        except Exception:
            logger.exception(f"Error searching for {file_name}")
        return ""

    def close(self) -> None:
        """Release Drive resources."""
        self.parent_folder_id = None
        if self.service is not None:
            self.service.close()
        self.service = None


def download_file_from_drive(folder_id: str, file_name: str) -> bytes:
    """Download ``file_name`` from Drive folder ``folder_id``."""
    with closing(GoogleDriveClient()) as client:
        file_id = client.find_file_in_folder(folder_id, file_name)
        if not file_id:
            raise FileNotFoundError(
                f"File '{file_name}' not found in Google Drive folder"
            )
        return client.download_file(file_id, file_name)
