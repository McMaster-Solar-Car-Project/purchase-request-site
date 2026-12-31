"""Google Drive and Sheets operations for the delivery worker."""

import json
import mimetypes
from dataclasses import dataclass
from typing import BinaryIO

import httplib2
from google.oauth2.service_account import Credentials
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build, build_from_document
from googleapiclient.discovery_cache import get_static_doc
from googleapiclient.http import MediaIoBaseUpload

from src.core.settings import get_settings
from src.db.models import Document

FOLDER_MIME = "application/vnd.google-apps.folder"
ENTRY_FIELDS = "id,name,mimeType,sha256Checksum,appProperties"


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
    reference: str | None = None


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
    if (
        entry.reference
        and result.get("appProperties", {}).get("reimbursement") != entry.reference
    ):
        raise ReviewError("Drive reimbursement mismatch")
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
        if method not in {"POST", "PUT"}:
            return super().request(uri, method, *args, **kwargs)
        self.close()  # httplib2 caches connections by host, regardless of type.
        try:
            return super().request(
                uri, method, *args, connection_type=self.write_connection, **kwargs
            )
        finally:
            self.close()


def _sheet_values(http: GoogleHttp):
    # Building all spreadsheet methods expands huge nested schemas into Python
    # docstrings. Use the SDK's bundled values resource without those methods.
    spec = json.loads(get_static_doc("sheets", "v4"))
    del spec["resources"]["spreadsheets"]["methods"]
    return build_from_document(spec, http=http).spreadsheets().values()


class Finance:
    def __init__(self, http: GoogleHttp | None = None) -> None:
        self._drive_check: tuple[str, str] | None = None
        if http is None:
            settings = get_settings()
            grant = settings.drive_grant
            if grant:
                drive = grant.credentials()
                self._drive_check = (
                    grant.email,
                    settings.google_drive_parent_folder_id,
                )
            else:
                drive = Credentials.from_service_account_info(
                    settings.google_service_account_info,
                    scopes=["https://www.googleapis.com/auth/drive"],
                )
            sheets = Credentials.from_service_account_info(
                settings.google_service_account_info,
                scopes=["https://www.googleapis.com/auth/spreadsheets"],
            )
            self.drive_http = GoogleHttp(drive)
            self.sheets_http = GoogleHttp(sheets)
        else:
            self.drive_http = self.sheets_http = http
        self.drive = build("drive", "v3", http=self.drive_http, static_discovery=True)
        self.files = self.drive.files()
        self.sheet_values = _sheet_values(self.sheets_http)

    def close(self) -> None:
        self.drive_http.close()
        if self.sheets_http is not self.drive_http:
            self.sheets_http.close()

    def check_drive(self) -> None:
        # Verify once per worker, before recording any write intent. Keep startup
        # and acceptance independent of Google's availability.
        if self._drive_check is None:
            return
        email, root = self._drive_check
        info = (
            self.drive.about().get(fields="user(emailAddress)").execute(num_retries=0)
        )
        if info.get("user", {}).get("emailAddress", "").casefold() != email.casefold():
            raise ReviewError("Wrong Drive account")
        folder = self.files.get(
            fileId=root,
            fields="mimeType,trashed,ownedByMe,isAppAuthorized,capabilities(canAddChildren,canListChildren)",
        ).execute(num_retries=0)
        capabilities = folder.get("capabilities", {})
        if not (
            folder.get("mimeType") == FOLDER_MIME
            and folder.get("trashed") is False
            and folder.get("ownedByMe")
            and folder.get("isAppAuthorized")
            and capabilities.get("canAddChildren")
            and capabilities.get("canListChildren")
        ):
            raise ReviewError("Check Drive upload folder and permissions")
        self._drive_check = None

    def lookup(self, target: Target) -> str | None:
        if isinstance(target, SheetRow):
            result = self.sheet_values.get(
                spreadsheetId=target.sheet_id,
                range=target.cell_range,
                valueRenderOption="UNFORMATTED_VALUE",
            ).execute(num_retries=0)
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

        self.check_drive()
        # Drive allows identical names. Only a private claim reference identifies
        # a submission folder, even when the same member submits twice in one day.
        if target.reference:
            ref = _escape_drive_query_literal(target.reference)
            match = f"appProperties has {{ key='reimbursement' and value='{ref}' }}"
        else:
            match = f"name='{_escape_drive_query_literal(target.name)}'"
        parent = _escape_drive_query_literal(target.parent)
        result = self.files.list(
            q=f"{match} and '{parent}' in parents and trashed=false",
            fields=f"nextPageToken,incompleteSearch,files({ENTRY_FIELDS})",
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

    def write(self, target: Target, content: BinaryIO | None) -> str:
        if isinstance(target, SheetRow):
            result = self.sheet_values.append(
                spreadsheetId=target.sheet_id,
                range=target.cell_range,
                valueInputOption="RAW",
                body={"values": [target.values]},
            ).execute(num_retries=0)
            update = result.get("updates", {})
            if (
                update.get("updatedRows") != 1
                or update.get("updatedColumns") != 8
                or not update.get("updatedRange")
            ):
                raise ReviewError("unconfirmed Sheets append")
            return update["updatedRange"]

        self.check_drive()
        metadata = {"name": target.name, "parents": [target.parent]}
        media = None
        if target.document is None:
            metadata["mimeType"] = FOLDER_MIME
            if target.reference:
                metadata["appProperties"] = {"reimbursement": target.reference}
        else:
            if content is None:
                raise ReviewError("missing file")
            mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            # One streaming PUT per file avoids the SDK's in-memory multipart copies.
            media = MediaIoBaseUpload(
                content, mimetype=mime, resumable=True, chunksize=-1
            )
        result = self.files.create(
            body=metadata,
            media_body=media,
            supportsAllDrives=True,
            fields=ENTRY_FIELDS,
        ).execute(num_retries=0)
        return _verify_entry(target, result)
