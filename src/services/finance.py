"""Google Drive and Sheets operations for the delivery worker."""

import mimetypes
from dataclasses import dataclass
from io import BytesIO

import httplib2
from google.oauth2.service_account import Credentials
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload

from src.core.settings import get_settings
from src.db.models import Document

FOLDER_MIME = "application/vnd.google-apps.folder"
SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/spreadsheets",
]


def _escape_drive_query_literal(value: str) -> str:
    """Escape a value embedded in a Google Drive query string literal."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


class ReviewError(Exception):
    """Neither a safe first write nor a unique verified remote result."""


@dataclass(frozen=True)
class DriveEntry:
    parent: str
    name: str
    document: Document | None = None


@dataclass(frozen=True)
class SheetRow:
    sheet_id: str
    tab: str
    values: list[str]

    @property
    def cell_range(self) -> str:
        return f"'{self.tab}'!A:H"


type Target = DriveEntry | SheetRow


def _verify_entry(entry: DriveEntry, result: dict) -> str:
    if not result.get("id") or result.get("name") != entry.name:
        raise ReviewError("invalid Drive result")
    if entry.document is None:
        if result.get("mimeType") != FOLDER_MIME:
            raise ReviewError("expected a folder")
    elif result.get("sha256Checksum") != entry.document.sha256:
        raise ReviewError("Drive checksum mismatch")
    return result["id"]


class WriteConnection(httplib2.HTTPSConnectionWithTimeout):
    # Even with SDK retries off, httplib2 resends after a lost status line.
    # Only the worker may decide to retry, after checking Drive or Sheets.
    sent = False

    def request(self, *args, **kwargs):
        if self.sent:
            raise ConnectionError("Google write acknowledgement lost")
        self.sent = True
        return super().request(*args, **kwargs)


class GoogleHttp(AuthorizedHttp):
    write_connection = WriteConnection

    def __init__(self, credentials):
        transport = httplib2.Http(timeout=35, proxy_info=None)
        transport.follow_redirects = False
        super().__init__(credentials, http=transport, max_refresh_attempts=0)

    def request(self, uri, method="GET", *args, **kwargs):
        if method != "POST":
            return super().request(uri, method, *args, **kwargs)
        self.close()  # httplib2 caches connections by host, regardless of type.
        try:
            return super().request(
                uri, method, *args, connection_type=self.write_connection, **kwargs
            )
        finally:
            self.close()


class Finance:
    def __init__(self, http: GoogleHttp | None = None) -> None:
        self.http = http or GoogleHttp(
            Credentials.from_service_account_info(
                get_settings().google_service_account_info, scopes=SCOPES
            )
        )
        self.files = build("drive", "v3", http=self.http, static_discovery=True).files()
        self.sheets = build(
            "sheets", "v4", http=self.http, static_discovery=True
        ).spreadsheets()

    def close(self) -> None:
        self.http.close()

    def lookup(self, target: Target) -> str | None:
        if isinstance(target, SheetRow):
            result = (
                self.sheets.values()
                .get(
                    spreadsheetId=target.sheet_id,
                    range=target.cell_range,
                    valueRenderOption="UNFORMATTED_VALUE",
                )
                .execute(num_retries=0)
            )
            if not result.get("range"):
                raise ReviewError("missing Sheets range")
            matches = [
                (i, row)
                for i, row in enumerate(result.get("values", []), 1)
                if len(row) >= 8 and row[7] == target.values[7]
            ]
            if not matches:
                return None
            if len(matches) != 1 or matches[0][1][:8] != target.values:
                raise ReviewError("duplicate or changed Sheets row")
            row_number = matches[0][0]
            return f"'{target.tab}'!A{row_number}:H{row_number}"

        name = _escape_drive_query_literal(target.name)
        parent = _escape_drive_query_literal(target.parent)
        result = self.files.list(
            q=f"name='{name}' and '{parent}' in parents and trashed=false",
            fields="nextPageToken,incompleteSearch,files(id,name,mimeType,sha256Checksum)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute(num_retries=0)
        matches = result.get("files")
        if (
            not isinstance(matches, list)
            or result.get("nextPageToken")
            or result.get("incompleteSearch")
            or len(matches) > 1
        ):
            raise ReviewError("incomplete or ambiguous Drive lookup")
        return _verify_entry(target, matches[0]) if matches else None

    def write(self, target: Target, content: bytes | None) -> str:
        if isinstance(target, SheetRow):
            result = (
                self.sheets.values()
                .append(
                    spreadsheetId=target.sheet_id,
                    range=target.cell_range,
                    valueInputOption="RAW",
                    body={"values": [target.values]},
                )
                .execute(num_retries=0)
            )
            update = result.get("updates", {})
            if (
                update.get("updatedRows") != 1
                or update.get("updatedColumns") != 8
                or not update.get("updatedRange")
            ):
                raise ReviewError("unconfirmed Sheets append")
            return update["updatedRange"]

        metadata = {"name": target.name, "parents": [target.parent]}
        media = None
        if target.document is None:
            metadata["mimeType"] = FOLDER_MIME
        else:
            if content is None:
                raise ReviewError("missing file")
            mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            media = MediaIoBaseUpload(BytesIO(content), mimetype=mime)
        result = self.files.create(
            body=metadata,
            media_body=media,
            supportsAllDrives=True,
            fields="id,name,mimeType,sha256Checksum",
        ).execute(num_retries=0)
        return _verify_entry(target, result)
