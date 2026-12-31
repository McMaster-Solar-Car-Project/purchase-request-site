"""Google Drive and Sheets operations for the delivery worker."""

import mimetypes
from dataclasses import dataclass
from typing import BinaryIO
from urllib.parse import quote, urlsplit

from google.auth.transport.requests import AuthorizedSession
from google.oauth2.service_account import Credentials
from requests import Response

from src.core.settings import get_settings
from src.db.models import Document
from src.services.google_http import (
    DRIVE,
    SHEETS,
    UPLOAD,
    drive_email,
    google_session,
    request,
)

FOLDER_MIME = "application/vnd.google-apps.folder"
ENTRY_FIELDS = "id,name,mimeType,sha256Checksum,appProperties"
CREATE_PARAMS = {"supportsAllDrives": "true", "fields": ENTRY_FIELDS}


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
    def url(self) -> str:
        return values_url(self.sheet_id, f"'{self.tab}'!A:H")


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


def values_url(sheet_id: str, cell_range: str) -> str:
    return f"{SHEETS}/{quote(sheet_id, safe='')}/values/{quote(cell_range, safe='')}"


class Finance:
    def __init__(self, http: AuthorizedSession | None = None) -> None:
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
            self.drive_http = google_session(drive)
            self.sheets_http = google_session(sheets)
        else:
            self.drive_http = self.sheets_http = http

    def close(self) -> None:
        self.drive_http.close()
        if self.sheets_http is not self.drive_http:
            self.sheets_http.close()

    def drive_file(self, file_id: str, fields: str) -> dict:
        return request(
            self.drive_http,
            "GET",
            f"{DRIVE}/files/{quote(file_id, safe='')}",
            params={"fields": fields, "supportsAllDrives": "true"},
        ).json()

    def check_drive(self) -> None:
        # Verify once per worker, before recording any write intent. Keep startup
        # and acceptance independent of Google's availability.
        if self._drive_check is None:
            return
        email, root = self._drive_check
        if drive_email(self.drive_http).casefold() != email.casefold():
            raise ReviewError("Wrong Drive account")
        folder = self.drive_file(
            root,
            "mimeType,trashed,ownedByMe,isAppAuthorized,capabilities(canAddChildren,canListChildren)",
        )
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
            result = request(
                self.sheets_http,
                "GET",
                target.url,
                params={"valueRenderOption": "UNFORMATTED_VALUE"},
            ).json()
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
        # a claim folder, even when the same member submits twice in one day.
        if target.reference:
            ref = _escape_drive_query_literal(target.reference)
            match = f"appProperties has {{ key='reimbursement' and value='{ref}' }}"
        else:
            match = f"name='{_escape_drive_query_literal(target.name)}'"
        parent = _escape_drive_query_literal(target.parent)
        result = request(
            self.drive_http,
            "GET",
            f"{DRIVE}/files",
            params={
                "q": f"{match} and '{parent}' in parents and trashed=false",
                "fields": f"nextPageToken,incompleteSearch,files({ENTRY_FIELDS})",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            },
        ).json()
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
            result = request(
                self.sheets_http,
                "POST",
                target.url + ":append",
                params={"valueInputOption": "RAW"},
                json={"values": [target.values]},
            ).json()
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
        if target.document is None:
            metadata["mimeType"] = FOLDER_MIME
            if target.reference:
                metadata["appProperties"] = {"reimbursement": target.reference}
            result = request(
                self.drive_http,
                "POST",
                f"{DRIVE}/files",
                params=CREATE_PARAMS,
                json=metadata,
            )
        else:
            if content is None:
                raise ReviewError("missing file")
            result = self._upload(metadata, content, target.document.size)
        return _verify_entry(target, result.json())

    def _upload(self, metadata: dict, content: BinaryIO, size: int) -> Response:
        """Open one Drive upload session and stream the verified file once."""
        mime = mimetypes.guess_type(metadata["name"])[0] or "application/octet-stream"
        start = request(
            self.drive_http,
            "POST",
            UPLOAD,
            params={**CREATE_PARAMS, "uploadType": "resumable"},
            json=metadata,
            headers={
                "X-Upload-Content-Type": mime,
                "X-Upload-Content-Length": str(size),
            },
        )
        location = start.headers.get("Location", "")
        destination = urlsplit(location)
        if (
            destination.scheme != "https"
            or destination.netloc != "www.googleapis.com"
            or not destination.path.startswith("/upload/")
        ):
            raise ReviewError("invalid Drive upload location")
        return request(
            self.drive_http,
            "PUT",
            location,
            data=content,
            headers={
                "Content-Type": mime,
                "Content-Length": str(size),
                "Content-Range": f"bytes 0-{size - 1}/{size}",
            },
        )
